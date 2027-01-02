#!/usr/bin/env python3
"""
ICON-D2 & ICON-D2-EPS Engine für Deutschland (Hauptlauf & 20 Ensemble-Mitglieder).

Lädt CCSDS-komprimierte GRIB2-Felder direkt von opendata.dwd.de/weather/nwp/v1/m/,
dekodiert sie mit ecCodes, regriddet sie per gecachtem cKDTree auf ein einheitliches
Deutschland-Raster (~2,5 km), erzeugt eine schlichte Höhenkarte (Hillshade) sowie
transparente Wetter-Overlays (PNG) und probabilistische Punkt-Abfragen.

Enthält:
  - HTTP Keep-Alive via urllib3 (mit urllib.request-Fallback)
  - Striktes 5-GB-Cache-Limit (älteste Läufe werden automatisch bereinigt)
  - Schneller float16 + zstd EPS-Cache (mit automatischem .npz-Fallback)
  - Nicht-blockierenden Hintergrund-Preloader (alle Hauptläufe / alle + EPS 6h / komplett 3h)
  - Anpassbare Farbskalen (Min, Max, Ausblend-Schwelle, Farbschema)

Benötigt /opt/miniconda3/bin/python3 (eccodes, numpy, scipy, Pillow, optional urllib3, zstandard).
"""

from __future__ import annotations

from collections import OrderedDict
import concurrent.futures
import datetime as dt
import io
import json
import math
import os
import pathlib
import re
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import eccodes
import grib_mp_worker
import matplotlib.patheffects as pe
import numpy as np
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from PIL import Image
from scipy.ndimage import gaussian_filter
from scipy.spatial import cKDTree

try:
    import urllib3

    _HAS_URLLIB3 = True
except ImportError:
    urllib3 = None  # type: ignore[assignment]
    _HAS_URLLIB3 = False

try:
    import zstandard as zstd

    _HAS_ZSTD = True
except ImportError:
    zstd = None  # type: ignore[assignment]
    _HAS_ZSTD = False

try:
    import netCDF4

    _HAS_NETCDF4 = True
except ImportError:
    netCDF4 = None  # type: ignore[assignment]
    _HAS_NETCDF4 = False

try:
    from pyproj import Transformer

    _HAS_PYPROJ = True
except ImportError:
    Transformer = None  # type: ignore[assignment]
    _HAS_PYPROJ = False

try:
    from zoneinfo import ZoneInfo

    LOCAL_TZ: dt.tzinfo = ZoneInfo("Europe/Berlin")
except Exception:
    LOCAL_TZ = dt.timezone(dt.timedelta(hours=1), name="MEZ")

import random
import weakref

DWD_NWP_BASE = "https://opendata.dwd.de/weather/nwp/v1/m"
DWD_CLASSIC_NWP_BASE = "https://opendata.dwd.de/weather/nwp"
DWD_RADAR_HYMECNG_URL = "https://opendata.dwd.de/weather/radar/composite/hymecng/composite_HymecNG_LATEST_000-hd5"
RADAR_CACHE_TTL_S = 300.0
USER_AGENT = "Wetter-Portal-ICON-D2/1.0 (DWD Open Data Client)"
_DWD_CLASSIC_INDEX_LOCK = threading.Lock()
_DWD_CLASSIC_INDEX_CACHE: Dict[Tuple[str, str, str], Tuple[float, Dict[int, str]]] = {}
_DWD_CLASSIC_KEY_LOCKS: Dict[Tuple[str, str, str], threading.Lock] = {}
_DWD_CLASSIC_WARNED: set = set()
_DWD_HTTP_SEM = threading.Semaphore(28)

# Modulweite Locks & Caches (gemeinsam für IconD2Engine & IconRucEngine -> verhindert netCDF4-Segfaults)
_SHARED_GRID_FILE_LOCK = threading.Lock()
_SHARED_RELIEF_LOCK = threading.Lock()
_SHARED_RADAR_LOCK = threading.Lock()
_SHARED_RADAR_CACHE: Optional[Dict[str, Any]] = None
_SHARED_RADAR_ETAG: str = ""
_SHARED_RADAR_LAST_MOD: str = ""
_SHARED_RADAR_D2_LUT: Optional[Tuple[np.ndarray, np.ndarray, np.ndarray, str, int, int, float, float]] = None
_SHARED_RADAR_FULL_LUT: Optional[Tuple[int, int, np.ndarray, np.ndarray, np.ndarray, str, int, int, float, float]] = None
_SHARED_RADAR_PNG_CACHE: "OrderedDict[Tuple[Any, ...], bytes]" = OrderedDict()
_PYPROJ_TRANSFORMER_CACHE: Dict[str, Any] = {}
_HYMECNG_LUT_RGBA: Optional[np.ndarray] = None
_SOLAR_STATIC_CACHE: Dict[int, Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]] = {}
_SOLAR_HOUR_CACHE: "OrderedDict[Tuple[str, str, int], Tuple[np.ndarray, np.ndarray, float]]" = OrderedDict()
_SOLAR_CACHE_LOCK = threading.Lock()

# Schutz-Registry gegen Cross-Model-Pruning aktiver/gerade geladener Läufe
_PROTECTED_RUNS_LOCK = threading.Lock()
_ACTIVE_PROTECTED_RUNS: Dict[Tuple[str, str], int] = {}
_LAST_VIEWED_RUNS: Dict[str, str] = {}

# Cache für cache_config.json (mtime_ns-gesichert) + Prune-Throttle
_CACHE_CONFIG_CACHE: Optional[Tuple[str, int, int, Dict[str, Any]]] = None
_LAST_PRUNE_AT: Dict[str, float] = {}
_PRUNE_THROTTLE_S = 30.0
_STALE_TMP_AGE_S = 600.0

# 12-GB-Cache-Limit am Mac
MAX_CACHE_BYTES = 12000 * 1024 * 1024
SOFT_CACHE_BYTES = 11400 * 1024 * 1024
MAX_CACHE_MB = 12000
MAX_AVAILABLE_RUNS = 6
SHARED_CACHE_LOCK = threading.RLock()
DEFAULT_AUTO_PRUNE_ENABLED = True
DEFAULT_AUTO_PRUNE_MAX_RUNS = 6
_CACHE_CONFIG_LOCK = threading.Lock()
_RUN_SLUG_RE = re.compile(r"^\d{8}T\d{4}$")
DEFAULT_DOWNLOAD_WORKERS = 16
EPS_GUST_DOWNLOAD_WORKERS = 10
PROTECTED_CACHE_FILES = {"base_relief.png", "radar_hymecng_latest.h5"}
_TEMP_CACHE_SUFFIXES = (".tmp.npy", ".tmp.npz", ".tmp.png", ".tmp.h5", ".tmp.f16.zst", ".tmp.zst", ".tmp.json", ".tmp.part")
_CACHE_SIZE_LOCK = threading.Lock()
_CACHE_SIZE_CACHE: Dict[str, Tuple[float, int]] = {}
_CACHE_SIZE_TTL_S = 15.0

# HTTP/1.1 Keep-Alive Pool (vermeidet TLS-Reconnects über alle 6 Modell-Engines)
_HTTP_POOL = (
    urllib3.PoolManager(
        num_pools=8,
        maxsize=48,
        retries=False,
        headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"},
    )
    if _HAS_URLLIB3 and urllib3 is not None
    else None
)


def register_protected_run(model_subdir: str, run_slug: str) -> None:
    if not model_subdir or not run_slug:
        return
    key = (model_subdir, run_slug)
    with _PROTECTED_RUNS_LOCK:
        _ACTIVE_PROTECTED_RUNS[key] = _ACTIVE_PROTECTED_RUNS.get(key, 0) + 1


def unregister_protected_run(model_subdir: str, run_slug: str) -> None:
    if not model_subdir or not run_slug:
        return
    key = (model_subdir, run_slug)
    with _PROTECTED_RUNS_LOCK:
        cnt = _ACTIVE_PROTECTED_RUNS.get(key, 0)
        if cnt <= 1:
            _ACTIVE_PROTECTED_RUNS.pop(key, None)
        else:
            _ACTIVE_PROTECTED_RUNS[key] = cnt - 1


def mark_last_viewed_run(model_subdir: str, run_slug: str) -> None:
    if not model_subdir or not run_slug:
        return
    with _PROTECTED_RUNS_LOCK:
        _LAST_VIEWED_RUNS[model_subdir] = run_slug


def _is_run_protected(model_subdir: str, run_slug: str) -> bool:
    with _PROTECTED_RUNS_LOCK:
        if _ACTIVE_PROTECTED_RUNS.get((model_subdir, run_slug), 0) > 0:
            return True
        return _LAST_VIEWED_RUNS.get(model_subdir) == run_slug

# Einheitliches Deutschland-Raster (Zeile 0 = Nord / LAT_MAX)
LAT_MIN = 47.1
LAT_MAX = 55.2
LON_MIN = 5.5
LON_MAX = 15.3
RES = 0.025

LATS = np.round(np.arange(LAT_MAX, LAT_MIN - RES * 0.5, -RES), 4)
LONS = np.round(np.arange(LON_MIN, LON_MAX + RES * 0.5, RES), 4)
NY = len(LATS)  # 325
NX = len(LONS)  # 393
REF_LAT = 51.15
ASPECT_RATIO = ((LON_MAX - LON_MIN) * math.cos(math.radians(REF_LAT))) / (LAT_MAX - LAT_MIN)

HOURS_3H = list(range(0, 49, 3))  # 0, 3, ..., 48 (17 Schritte)
HOURS_1H = list(range(0, 49))  # 0, 1, ..., 48 (49 Schritte)
HOURS_ALL = HOURS_3H
HOURS_EPS_PRELOAD = list(range(0, 49, 6))  # 0, 6, ..., 48 (9 Schritte)
PARAMS_24H = ("tmax24h", "tmin24h", "sun24h")
PREC_INTERVAL_WINDOWS: Dict[str, int] = {
    "prec1h": 1,
    "prec3h": 3,
    "prec6h": 6,
    "prec12h": 12,
    "prec24h": 24,
    "prec48h": 48,
}
SNOW_INTERVAL_WINDOWS: Dict[str, int] = {
    "snow3h": 3,
    "snow6h": 6,
    "snow12h": 12,
    "snow24h": 24,
    "snow48h": 48,
}
ACCUM_INTERVAL_WINDOWS: Dict[str, int] = {**PREC_INTERVAL_WINDOWS, **SNOW_INTERVAL_WINDOWS}
PREC_CONTOUR_LEVELS_BY_PARAM: Dict[str, List[int]] = {
    "tot_prec": [5, 10, 15, 20, 30, 50, 80, 100, 150],
    "prec1h": [1, 2, 5, 10, 15, 25, 40],
    "prec3h": [2, 5, 10, 15, 25, 40],
    "prec6h": [2, 5, 10, 20, 35, 50],
    "prec12h": [5, 10, 20, 35, 50, 75],
    "prec24h": [5, 10, 20, 35, 50, 80, 100],
    "prec48h": [5, 10, 20, 35, 50, 80, 120],
}
RAW_PARAMS_ORDERED = ["H_SNOW", "TOT_PREC", "T_2M", "TMAX_2M_24H", "TMIN_2M_24H", "SNOWLMT", "HZEROCL", "SNOW_TOT", "FRZ_RAIN", "VMAX_10M_6H", "CLCT", "SUN_6H", "SUN_12H"]
EPS_RAW_PARAMS_ORDERED = ["H_SNOW", "TOT_PREC", "T_2M", "TMAX_2M_24H", "TMIN_2M_24H", "SNOW_TOT", "VMAX_10M_6H", "CLCT"]

PREC_CONTOUR_LEVELS = [5, 10, 15, 20, 30, 50, 80, 100, 150]
TEMP_CONTOUR_LEVELS = list(range(-30, 45, 5))
HEIGHT_CONTOUR_LEVELS = [200, 400, 600, 800, 1000, 1200, 1500, 2000, 2500, 3000, 3500, 4000]
GUST_CONTOUR_LEVELS = [50, 65, 75, 90, 105, 120, 140]
SUN1H_CONTOUR_LEVELS = [0.2, 0.5, 0.8]
SUN6H_CONTOUR_LEVELS = [1, 2, 3, 4, 5]
SUN12H_CONTOUR_LEVELS = [2, 4, 6, 8, 10]
SUN24H_CONTOUR_LEVELS = [2, 4, 6, 8, 10, 12, 14]

SNOWLMT_GROUND_RGBA: Tuple[int, int, int, int] = (232, 242, 255, 228)

# Offizielle DWD HymecNG ODIM_H5-Klassen (per h5dump aus /dataset1/data1/legend verifiziert)
HYMECNG_CLASSES: Dict[int, Dict[str, Any]] = {
    0: {"key": "NO_PRECIPITATION", "label": "Kein Niederschlag", "rgba": (0, 0, 0, 0)},
    1: {"key": "NOT_CLASSIFIED", "label": "Nicht klassifiziert", "rgba": (148, 163, 184, 150)},
    2: {"key": "DRIZZLE", "label": "Sprühregen", "rgba": (94, 212, 175, 195)},
    3: {"key": "RAIN", "label": "Regen", "rgba": (37, 132, 240, 208)},
    4: {"key": "FREEZING_DRIZZLE", "label": "Gefr. Sprühregen", "rgba": (244, 114, 182, 225)},
    5: {"key": "FREEZING_RAIN", "label": "Gefr. Regen", "rgba": (219, 39, 119, 238)},
    6: {"key": "SNOW_RAIN", "label": "Schneeregen", "rgba": (245, 158, 11, 230)},
    7: {"key": "SNOW", "label": "Schnee", "rgba": (139, 92, 246, 232)},
    8: {"key": "GRAUPEL", "label": "Graupel", "rgba": (234, 88, 12, 235)},
    9: {"key": "HAIL", "label": "Hagel", "rgba": (220, 38, 38, 242)},
    10: {"key": "LARGE_HAIL", "label": "Großer Hagel", "rgba": (127, 29, 29, 246)},
}

_EMPTY_PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\x0bIDATx\x9cc`\x00\x02"
    b"\x00\x00\x05\x00\x01z^\xab?\x00\x00\x00\x00IEND\xaeB`\x82"
)

# Wichtige Städte und markante Berggipfel für das Karten-Overlay
GERMAN_CITIES: List[Dict[str, Any]] = [
    {"name": "Berlin", "lat": 52.5200, "lon": 13.4050, "tier": 1},
    {"name": "Hamburg", "lat": 53.5511, "lon": 9.9937, "tier": 1},
    {"name": "München", "lat": 48.1351, "lon": 11.5820, "tier": 1},
    {"name": "Köln", "lat": 50.9375, "lon": 6.9603, "tier": 1},
    {"name": "Frankfurt", "lat": 50.1109, "lon": 8.6821, "tier": 1},
    {"name": "Stuttgart", "lat": 48.7758, "lon": 9.1829, "tier": 1},
    {"name": "Düsseldorf", "lat": 51.2277, "lon": 6.7735, "tier": 2},
    {"name": "Leipzig", "lat": 51.3397, "lon": 12.3731, "tier": 1},
    {"name": "Dortmund", "lat": 51.5136, "lon": 7.4653, "tier": 2},
    {"name": "Bremen", "lat": 53.0793, "lon": 8.8017, "tier": 1},
    {"name": "Dresden", "lat": 51.0504, "lon": 13.7373, "tier": 1},
    {"name": "Hannover", "lat": 52.3759, "lon": 9.7320, "tier": 1},
    {"name": "Nürnberg", "lat": 49.4521, "lon": 11.0767, "tier": 1},
    {"name": "Magdeburg", "lat": 52.1205, "lon": 11.6276, "tier": 1},
    {"name": "Erfurt", "lat": 50.9848, "lon": 11.0299, "tier": 1},
    {"name": "Rostock", "lat": 54.0924, "lon": 12.0991, "tier": 1},
    {"name": "Kiel", "lat": 54.3233, "lon": 10.1228, "tier": 1},
    {"name": "Schwerin", "lat": 53.6355, "lon": 11.4012, "tier": 2},
    {"name": "Potsdam", "lat": 52.3906, "lon": 13.0645, "tier": 2},
    {"name": "Saarbrücken", "lat": 49.2402, "lon": 6.9969, "tier": 1},
    {"name": "Mainz", "lat": 49.9929, "lon": 8.2473, "tier": 2},
    {"name": "Freiburg", "lat": 47.9990, "lon": 7.8421, "tier": 1},
    {"name": "Regensburg", "lat": 49.0134, "lon": 12.1016, "tier": 2},
    {"name": "Würzburg", "lat": 49.7913, "lon": 9.9534, "tier": 2},
    {"name": "Kassel", "lat": 51.3127, "lon": 9.4797, "tier": 1},
    {"name": "Chemnitz", "lat": 50.8278, "lon": 12.9214, "tier": 2},
    {"name": "Cottbus", "lat": 51.7563, "lon": 14.3329, "tier": 2},
    {"name": "Passau", "lat": 48.5667, "lon": 13.4319, "tier": 2},
    {"name": "Flensburg", "lat": 54.7937, "lon": 9.4469, "tier": 2},
    {"name": "Augsburg", "lat": 48.3705, "lon": 10.8978, "tier": 2},
    {"name": "Mannheim", "lat": 49.4875, "lon": 8.4660, "tier": 2},
    {"name": "Karlsruhe", "lat": 49.0069, "lon": 8.4037, "tier": 2},
    {"name": "Münster", "lat": 51.9607, "lon": 7.6261, "tier": 2},
    {"name": "Bielefeld", "lat": 52.0302, "lon": 8.5325, "tier": 2},
    {"name": "Ulm", "lat": 48.4011, "lon": 9.9876, "tier": 2},
    {"name": "Halle", "lat": 51.4969, "lon": 11.9688, "tier": 2},
    {"name": "Brocken", "lat": 51.7991, "lon": 10.6156, "tier": 3},
    {"name": "Fichtelberg", "lat": 50.4296, "lon": 12.9547, "tier": 3},
    {"name": "Zugspitze", "lat": 47.4211, "lon": 10.9854, "tier": 3},
]

# Optional zuschaltbares Städte-Bündel (für ICON-D2 & ICON-EU)
EXTRA_CITIES: List[Dict[str, Any]] = [
    {"name": "Burg", "lat": 52.2719, "lon": 11.8553, "tier": 4},
    {"name": "Ribnitz-Damgarten", "lat": 54.2433, "lon": 12.4294, "tier": 4},
    {"name": "Aichstetten", "lat": 47.8936, "lon": 10.0789, "tier": 4},
    {"name": "Mittweida", "lat": 50.9864, "lon": 12.9769, "tier": 4},
    {"name": "Rüdersdorf", "lat": 52.4714, "lon": 13.7867, "tier": 4},
]

# Parameter-Definitionen
PARAM_CONFIG: Dict[str, Dict[str, Any]] = {
    "t2m": {
        "label": "Temperatur (2 m)",
        "unit": "°C",
        "raw_param": "T_2M",
        "eps_supported": True,
        "decimals": 1,
        "default_threshold": 0.0,
        "default_op": "le",
        "default_min": -20.0,
        "default_max": 36.0,
        "default_cutoff": None,
        "presets": [
            {"label": "< 0 °C (Frost)", "value": 0.0, "op": "le"},
            {"label": "< −5 °C", "value": -5.0, "op": "le"},
            {"label": "< −10 °C", "value": -10.0, "op": "le"},
            {"label": "≥ 0 °C", "value": 0.0, "op": "ge"},
            {"label": "≥ 10 °C", "value": 10.0, "op": "ge"},
        ],
    },
    "tmax24h": {
        "label": "Höchsttemp. (24h)",
        "unit": "°C",
        "raw_param": "TMAX_2M_24H",
        "eps_supported": True,
        "decimals": 1,
        "default_threshold": 25.0,
        "default_op": "ge",
        "default_min": -20.0,
        "default_max": 36.0,
        "default_cutoff": None,
        "presets": [
            {"label": "≤ 0 °C (Dauerfrost)", "value": 0.0, "op": "le"},
            {"label": "≥ 10 °C", "value": 10.0, "op": "ge"},
            {"label": "≥ 20 °C (Warm)", "value": 20.0, "op": "ge"},
            {"label": "≥ 25 °C (Sommertag)", "value": 25.0, "op": "ge"},
            {"label": "≥ 30 °C (Hitzetag)", "value": 30.0, "op": "ge"},
        ],
    },
    "tmin24h": {
        "label": "Tiefsttemp. (24h)",
        "unit": "°C",
        "raw_param": "TMIN_2M_24H",
        "eps_supported": True,
        "decimals": 1,
        "default_threshold": 0.0,
        "default_op": "le",
        "default_min": -20.0,
        "default_max": 36.0,
        "default_cutoff": None,
        "presets": [
            {"label": "≤ 0 °C (Frost)", "value": 0.0, "op": "le"},
            {"label": "≤ −5 °C (Mäß. Frost)", "value": -5.0, "op": "le"},
            {"label": "≤ −10 °C (Strenger Frost)", "value": -10.0, "op": "le"},
            {"label": "≤ −15 °C", "value": -15.0, "op": "le"},
            {"label": "≥ 20 °C (Tropennacht)", "value": 20.0, "op": "ge"},
        ],
    },
    "tot_prec": {
        "label": "Akk. Niederschlag",
        "unit": "mm",
        "raw_param": "TOT_PREC",
        "eps_supported": True,
        "decimals": 1,
        "default_threshold": 5.0,
        "default_op": "ge",
        "default_min": 0.0,
        "default_max": 55.0,
        "default_cutoff": 0.1,
        "presets": [
            {"label": "≥ 0,5 mm", "value": 0.5, "op": "ge"},
            {"label": "≥ 1 mm", "value": 1.0, "op": "ge"},
            {"label": "≥ 5 mm", "value": 5.0, "op": "ge"},
            {"label": "≥ 10 mm", "value": 10.0, "op": "ge"},
            {"label": "≥ 25 mm", "value": 25.0, "op": "ge"},
        ],
    },
    "prec1h": {
        "label": "Niederschlag (1h)",
        "unit": "mm",
        "raw_param": "TOT_PREC",
        "derived_from": "tot_prec",
        "eps_supported": False,
        "decimals": 1,
        "default_threshold": 2.0,
        "default_op": "ge",
        "default_min": 0.0,
        "default_max": 25.0,
        "default_cutoff": 0.1,
        "presets": [
            {"label": "≥ 0,5 mm", "value": 0.5, "op": "ge"},
            {"label": "≥ 1 mm", "value": 1.0, "op": "ge"},
            {"label": "≥ 5 mm", "value": 5.0, "op": "ge"},
            {"label": "≥ 10 mm", "value": 10.0, "op": "ge"},
            {"label": "≥ 20 mm", "value": 20.0, "op": "ge"},
        ],
    },
    "prec3h": {
        "label": "Niederschlag (3h)",
        "unit": "mm",
        "raw_param": "TOT_PREC",
        "derived_from": "tot_prec",
        "eps_supported": True,
        "decimals": 1,
        "default_threshold": 2.0,
        "default_op": "ge",
        "default_min": 0.0,
        "default_max": 30.0,
        "default_cutoff": 0.1,
        "presets": [
            {"label": "≥ 0,5 mm", "value": 0.5, "op": "ge"},
            {"label": "≥ 2 mm", "value": 2.0, "op": "ge"},
            {"label": "≥ 5 mm", "value": 5.0, "op": "ge"},
            {"label": "≥ 10 mm", "value": 10.0, "op": "ge"},
            {"label": "≥ 20 mm", "value": 20.0, "op": "ge"},
        ],
    },
    "prec6h": {
        "label": "Niederschlag (6h)",
        "unit": "mm",
        "raw_param": "TOT_PREC",
        "derived_from": "tot_prec",
        "eps_supported": True,
        "decimals": 1,
        "default_threshold": 5.0,
        "default_op": "ge",
        "default_min": 0.0,
        "default_max": 40.0,
        "default_cutoff": 0.1,
        "presets": [
            {"label": "≥ 1 mm", "value": 1.0, "op": "ge"},
            {"label": "≥ 5 mm", "value": 5.0, "op": "ge"},
            {"label": "≥ 10 mm", "value": 10.0, "op": "ge"},
            {"label": "≥ 20 mm", "value": 20.0, "op": "ge"},
            {"label": "≥ 35 mm", "value": 35.0, "op": "ge"},
        ],
    },
    "prec12h": {
        "label": "Niederschlag (12h)",
        "unit": "mm",
        "raw_param": "TOT_PREC",
        "derived_from": "tot_prec",
        "eps_supported": True,
        "decimals": 1,
        "default_threshold": 5.0,
        "default_op": "ge",
        "default_min": 0.0,
        "default_max": 50.0,
        "default_cutoff": 0.1,
        "presets": [
            {"label": "≥ 1 mm", "value": 1.0, "op": "ge"},
            {"label": "≥ 5 mm", "value": 5.0, "op": "ge"},
            {"label": "≥ 10 mm", "value": 10.0, "op": "ge"},
            {"label": "≥ 25 mm", "value": 25.0, "op": "ge"},
            {"label": "≥ 40 mm", "value": 40.0, "op": "ge"},
        ],
    },
    "prec24h": {
        "label": "Niederschlag (24h)",
        "unit": "mm",
        "raw_param": "TOT_PREC",
        "derived_from": "tot_prec",
        "eps_supported": True,
        "decimals": 1,
        "default_threshold": 10.0,
        "default_op": "ge",
        "default_min": 0.0,
        "default_max": 60.0,
        "default_cutoff": 0.1,
        "presets": [
            {"label": "≥ 1 mm", "value": 1.0, "op": "ge"},
            {"label": "≥ 5 mm", "value": 5.0, "op": "ge"},
            {"label": "≥ 10 mm", "value": 10.0, "op": "ge"},
            {"label": "≥ 25 mm", "value": 25.0, "op": "ge"},
            {"label": "≥ 50 mm", "value": 50.0, "op": "ge"},
        ],
    },
    "h_snow": {
        "label": "Schneehöhe",
        "unit": "cm",
        "raw_param": "H_SNOW",
        "eps_supported": True,
        "decimals": 1,
        "default_threshold": 1.0,
        "default_op": "ge",
        "default_min": 0.0,
        "default_max": 100.0,
        "default_cutoff": 0.5,
        "presets": [
            {"label": "≥ 1 cm", "value": 1.0, "op": "ge"},
            {"label": "≥ 5 cm", "value": 5.0, "op": "ge"},
            {"label": "≥ 10 cm", "value": 10.0, "op": "ge"},
            {"label": "≥ 20 cm", "value": 20.0, "op": "ge"},
            {"label": "≥ 50 cm", "value": 50.0, "op": "ge"},
        ],
    },
    "dh_snow": {
        "label": "Schneehöhenänderung",
        "unit": "cm",
        "raw_param": "H_SNOW",
        "eps_supported": True,
        "decimals": 1,
        "default_threshold": 1.0,
        "default_op": "ge",
        "default_min": -15.0,
        "default_max": 28.0,
        "default_cutoff": 0.5,
        "presets": [
            {"label": "≥ +1 cm", "value": 1.0, "op": "ge"},
            {"label": "≥ +5 cm", "value": 5.0, "op": "ge"},
            {"label": "≥ +10 cm", "value": 10.0, "op": "ge"},
            {"label": "≤ −2 cm (Tau)", "value": -2.0, "op": "le"},
            {"label": "≤ −5 cm (Tau)", "value": -5.0, "op": "le"},
        ],
    },
    "snowlmt": {
        "label": "Schneefallgrenze",
        "unit": "m",
        "raw_param": "SNOWLMT",
        "eps_supported": False,
        "decimals": 0,
        "default_threshold": 1000.0,
        "default_op": "le",
        "default_min": 0.0,
        "default_max": 3200.0,
        "default_cutoff": None,
        "presets": [
            {"label": "≤ 400 m", "value": 400.0, "op": "le"},
            {"label": "≤ 800 m", "value": 800.0, "op": "le"},
            {"label": "≤ 1200 m", "value": 1200.0, "op": "le"},
            {"label": "≤ 1800 m", "value": 1800.0, "op": "le"},
        ],
    },
    "hzerocl": {
        "label": "Nullgradgrenze (0 °C)",
        "unit": "m",
        "raw_param": "HZEROCL",
        "eps_supported": False,
        "decimals": 0,
        "default_threshold": 1000.0,
        "default_op": "le",
        "default_min": 0.0,
        "default_max": 4000.0,
        "default_cutoff": None,
        "presets": [
            {"label": "≤ 500 m", "value": 500.0, "op": "le"},
            {"label": "≤ 1000 m", "value": 1000.0, "op": "le"},
            {"label": "≤ 1500 m", "value": 1500.0, "op": "le"},
            {"label": "≤ 2000 m", "value": 2000.0, "op": "le"},
        ],
    },
    "snow_prec": {
        "label": "Schneefall Akk. (mm WÄ)",
        "unit": "mm",
        "raw_param": "SNOW_TOT",
        "eps_supported": True,
        "decimals": 1,
        "default_threshold": 2.0,
        "default_op": "ge",
        "default_min": 0.0,
        "default_max": 45.0,
        "default_cutoff": 0.2,
        "presets": [
            {"label": "≥ 0,5 mm", "value": 0.5, "op": "ge"},
            {"label": "≥ 2 mm", "value": 2.0, "op": "ge"},
            {"label": "≥ 5 mm", "value": 5.0, "op": "ge"},
            {"label": "≥ 10 mm", "value": 10.0, "op": "ge"},
            {"label": "≥ 20 mm", "value": 20.0, "op": "ge"},
        ],
    },
    "snow3h": {
        "label": "Schneefall 3h (mm WÄ)",
        "unit": "mm",
        "raw_param": "SNOW_TOT",
        "derived_from": "snow_prec",
        "eps_supported": True,
        "decimals": 1,
        "default_threshold": 1.0,
        "default_op": "ge",
        "default_min": 0.0,
        "default_max": 15.0,
        "default_cutoff": 0.2,
        "presets": [
            {"label": "≥ 0,5 mm", "value": 0.5, "op": "ge"},
            {"label": "≥ 1 mm", "value": 1.0, "op": "ge"},
            {"label": "≥ 2 mm", "value": 2.0, "op": "ge"},
            {"label": "≥ 5 mm", "value": 5.0, "op": "ge"},
            {"label": "≥ 10 mm", "value": 10.0, "op": "ge"},
        ],
    },
    "snow6h": {
        "label": "Schneefall 6h (mm WÄ)",
        "unit": "mm",
        "raw_param": "SNOW_TOT",
        "derived_from": "snow_prec",
        "eps_supported": True,
        "decimals": 1,
        "default_threshold": 2.0,
        "default_op": "ge",
        "default_min": 0.0,
        "default_max": 20.0,
        "default_cutoff": 0.2,
        "presets": [
            {"label": "≥ 0,5 mm", "value": 0.5, "op": "ge"},
            {"label": "≥ 2 mm", "value": 2.0, "op": "ge"},
            {"label": "≥ 5 mm", "value": 5.0, "op": "ge"},
            {"label": "≥ 10 mm", "value": 10.0, "op": "ge"},
            {"label": "≥ 15 mm", "value": 15.0, "op": "ge"},
        ],
    },
    "snow12h": {
        "label": "Schneefall 12h (mm WÄ)",
        "unit": "mm",
        "raw_param": "SNOW_TOT",
        "derived_from": "snow_prec",
        "eps_supported": True,
        "decimals": 1,
        "default_threshold": 2.0,
        "default_op": "ge",
        "default_min": 0.0,
        "default_max": 30.0,
        "default_cutoff": 0.2,
        "presets": [
            {"label": "≥ 0,5 mm", "value": 0.5, "op": "ge"},
            {"label": "≥ 2 mm", "value": 2.0, "op": "ge"},
            {"label": "≥ 5 mm", "value": 5.0, "op": "ge"},
            {"label": "≥ 10 mm", "value": 10.0, "op": "ge"},
            {"label": "≥ 20 mm", "value": 20.0, "op": "ge"},
        ],
    },
    "snow24h": {
        "label": "Schneefall 24h (mm WÄ)",
        "unit": "mm",
        "raw_param": "SNOW_TOT",
        "derived_from": "snow_prec",
        "eps_supported": True,
        "decimals": 1,
        "default_threshold": 2.0,
        "default_op": "ge",
        "default_min": 0.0,
        "default_max": 40.0,
        "default_cutoff": 0.2,
        "presets": [
            {"label": "≥ 0,5 mm", "value": 0.5, "op": "ge"},
            {"label": "≥ 2 mm", "value": 2.0, "op": "ge"},
            {"label": "≥ 5 mm", "value": 5.0, "op": "ge"},
            {"label": "≥ 10 mm", "value": 10.0, "op": "ge"},
            {"label": "≥ 20 mm", "value": 20.0, "op": "ge"},
        ],
    },
    "snow48h": {
        "label": "Schneefall 48h (mm WÄ)",
        "unit": "mm",
        "raw_param": "SNOW_TOT",
        "derived_from": "snow_prec",
        "eps_supported": True,
        "decimals": 1,
        "default_threshold": 5.0,
        "default_op": "ge",
        "default_min": 0.0,
        "default_max": 60.0,
        "default_cutoff": 0.2,
        "presets": [
            {"label": "≥ 1 mm", "value": 1.0, "op": "ge"},
            {"label": "≥ 5 mm", "value": 5.0, "op": "ge"},
            {"label": "≥ 10 mm", "value": 10.0, "op": "ge"},
            {"label": "≥ 20 mm", "value": 20.0, "op": "ge"},
            {"label": "≥ 40 mm", "value": 40.0, "op": "ge"},
        ],
    },
    "frz_rain": {
        "label": "Gefr. Regen",
        "unit": "mm",
        "raw_param": "FRZ_RAIN",
        "eps_supported": False,
        "decimals": 1,
        "default_threshold": 0.5,
        "default_op": "ge",
        "default_min": 0.0,
        "default_max": 15.0,
        "default_cutoff": 0.1,
        "presets": [
            {"label": "≥ 0,1 mm", "value": 0.1, "op": "ge"},
            {"label": "≥ 0,5 mm", "value": 0.5, "op": "ge"},
            {"label": "≥ 1 mm", "value": 1.0, "op": "ge"},
            {"label": "≥ 3 mm", "value": 3.0, "op": "ge"},
            {"label": "≥ 5 mm", "value": 5.0, "op": "ge"},
        ],
    },
    "gust6h": {
        "label": "Windböen (6h)",
        "unit": "km/h",
        "raw_param": "VMAX_10M_6H",
        "eps_supported": True,
        "decimals": 1,
        "default_threshold": 65.0,
        "default_op": "ge",
        "default_min": 20.0,
        "default_max": 150.0,
        "default_cutoff": 20.0,
        "presets": [
            {"label": "≥ 50 km/h (Bft 7)", "value": 50.0, "op": "ge"},
            {"label": "≥ 65 km/h (Bft 8)", "value": 65.0, "op": "ge"},
            {"label": "≥ 75 km/h (Sturm)", "value": 75.0, "op": "ge"},
            {"label": "≥ 90 km/h (Schw. Sturm)", "value": 90.0, "op": "ge"},
            {"label": "≥ 105 km/h (Orkanartig)", "value": 105.0, "op": "ge"},
            {"label": "≥ 120 km/h (Orkan)", "value": 120.0, "op": "ge"},
        ],
    },
    "gust24h": {
        "label": "Windböen (24h)",
        "unit": "km/h",
        "raw_param": "VMAX_10M_24H",
        "derived_from": "gust6h",
        "eps_supported": True,
        "decimals": 1,
        "default_threshold": 65.0,
        "default_op": "ge",
        "default_min": 20.0,
        "default_max": 150.0,
        "default_cutoff": 20.0,
        "presets": [
            {"label": "≥ 50 km/h (Bft 7)", "value": 50.0, "op": "ge"},
            {"label": "≥ 65 km/h (Bft 8)", "value": 65.0, "op": "ge"},
            {"label": "≥ 75 km/h (Sturm)", "value": 75.0, "op": "ge"},
            {"label": "≥ 90 km/h (Schw. Sturm)", "value": 90.0, "op": "ge"},
            {"label": "≥ 105 km/h (Orkanartig)", "value": 105.0, "op": "ge"},
            {"label": "≥ 120 km/h (Orkan)", "value": 120.0, "op": "ge"},
        ],
    },
    "clct": {
        "label": "Bedeckungsgrad",
        "unit": "%",
        "raw_param": "CLCT",
        "eps_supported": True,
        "decimals": 0,
        "default_threshold": 80.0,
        "default_op": "ge",
        "default_min": 0.0,
        "default_max": 100.0,
        "default_cutoff": None,
        "presets": [
            {"label": "≤ 20 % (Heiter)", "value": 20.0, "op": "le"},
            {"label": "≤ 50 % (Aufgelockert)", "value": 50.0, "op": "le"},
            {"label": "≥ 50 % (Bewölkt)", "value": 50.0, "op": "ge"},
            {"label": "≥ 80 % (Stark bewölkt)", "value": 80.0, "op": "ge"},
            {"label": "≥ 95 % (Bedeckt)", "value": 95.0, "op": "ge"},
        ],
    },
    "sun6h": {
        "label": "Sonnenschein (6h)",
        "unit": "h",
        "raw_param": "SUN_6H",
        "eps_supported": True,
        "decimals": 1,
        "default_threshold": 3.0,
        "default_op": "ge",
        "default_min": 0.0,
        "default_max": 6.0,
        "default_cutoff": 0.1,
        "presets": [
            {"label": "≥ 0,5 h", "value": 0.5, "op": "ge"},
            {"label": "≥ 1 h", "value": 1.0, "op": "ge"},
            {"label": "≥ 2 h", "value": 2.0, "op": "ge"},
            {"label": "≥ 4 h", "value": 4.0, "op": "ge"},
            {"label": "≥ 5 h", "value": 5.0, "op": "ge"},
        ],
    },
    "sun12h": {
        "label": "Sonnenschein (12h)",
        "unit": "h",
        "raw_param": "SUN_12H",
        "eps_supported": True,
        "decimals": 1,
        "default_threshold": 6.0,
        "default_op": "ge",
        "default_min": 0.0,
        "default_max": 12.0,
        "default_cutoff": 0.1,
        "presets": [
            {"label": "≥ 1 h", "value": 1.0, "op": "ge"},
            {"label": "≥ 3 h", "value": 3.0, "op": "ge"},
            {"label": "≥ 6 h", "value": 6.0, "op": "ge"},
            {"label": "≥ 8 h", "value": 8.0, "op": "ge"},
            {"label": "≥ 10 h", "value": 10.0, "op": "ge"},
        ],
    },
}

VALID_MODES = {"det", "eps_mean", "eps_p50", "eps_p10", "eps_p90", "eps_spread", "eps_prob"}

# Standard-Farbstops: (Wert, R, G, B, A)
# t2m: hoher Kontrast pro 1–2 °C Stufe mit deutlicher Frostgrenze bei 0 °C
COLOR_STOPS: Dict[str, List[Tuple[float, int, int, int, int]]] = {
    "t2m": [
        (-20.0, 62, 16, 128, 228),
        (-14.0, 92, 42, 178, 222),
        (-10.0, 42, 68, 176, 218),
        (-6.0, 21, 108, 212, 212),
        (-3.0, 46, 152, 238, 206),
        (-0.05, 138, 214, 250, 202),
        (0.05, 132, 226, 206, 202),
        (3.0, 64, 196, 156, 204),
        (6.0, 102, 204, 96, 206),
        (9.0, 180, 224, 78, 208),
        (12.0, 238, 232, 68, 210),
        (15.0, 255, 200, 48, 214),
        (18.0, 255, 148, 34, 218),
        (22.0, 245, 92, 32, 222),
        (26.0, 216, 36, 44, 228),
        (31.0, 164, 16, 72, 232),
        (36.0, 118, 12, 92, 236),
    ],
    "tot_prec": [
        (0.0, 220, 242, 255, 0),
        (0.1, 180, 226, 255, 115),
        (0.5, 120, 195, 250, 165),
        (2.0, 52, 144, 235, 195),
        (5.0, 28, 92, 205, 210),
        (10.0, 94, 53, 177, 220),
        (20.0, 171, 40, 162, 230),
        (35.0, 216, 27, 96, 235),
        (55.0, 136, 14, 79, 240),
    ],
    "h_snow": [
        (0.0, 225, 245, 254, 0),
        (0.5, 205, 235, 252, 135),
        (2.0, 135, 206, 248, 180),
        (5.0, 66, 150, 238, 200),
        (10.0, 30, 95, 210, 215),
        (20.0, 94, 53, 177, 225),
        (35.0, 168, 42, 168, 232),
        (60.0, 233, 30, 99, 238),
        (100.0, 120, 10, 60, 242),
    ],
    "snow_prec": [
        (0.0, 225, 245, 254, 0),
        (0.2, 200, 232, 255, 135),
        (1.0, 126, 196, 250, 178),
        (3.0, 56, 142, 230, 200),
        (6.0, 30, 90, 205, 215),
        (12.0, 94, 53, 177, 225),
        (20.0, 168, 42, 168, 232),
        (32.0, 225, 30, 108, 238),
        (45.0, 130, 12, 68, 242),
    ],
    "snowlmt": [
        (0.0, 165, 212, 255, 222),
        (400.0, 62, 148, 240, 218),
        (800.0, 24, 102, 204, 216),
        (1200.0, 28, 178, 164, 214),
        (1600.0, 98, 204, 96, 214),
        (2000.0, 242, 222, 62, 218),
        (2600.0, 242, 128, 32, 224),
        (3200.0, 192, 34, 68, 232),
    ],
    "hzerocl": [
        (0.0, 165, 212, 255, 222),
        (500.0, 62, 148, 240, 218),
        (1000.0, 24, 102, 204, 216),
        (1500.0, 28, 178, 164, 214),
        (2000.0, 98, 204, 96, 214),
        (2500.0, 242, 222, 62, 218),
        (3200.0, 242, 128, 32, 224),
        (4000.0, 192, 34, 68, 232),
    ],
    "frz_rain": [
        (0.0, 255, 225, 240, 0),
        (0.1, 251, 182, 206, 175),
        (0.5, 244, 114, 182, 205),
        (1.0, 219, 39, 119, 220),
        (3.0, 190, 24, 93, 232),
        (7.0, 157, 23, 77, 238),
        (15.0, 88, 28, 135, 244),
    ],
    "gust6h": [
        (20.0, 214, 236, 252, 0),
        (30.0, 156, 212, 248, 165),
        (40.0, 96, 196, 186, 190),
        (50.0, 116, 212, 108, 202),
        (60.0, 208, 228, 72, 210),
        (70.0, 252, 214, 52, 218),
        (80.0, 252, 154, 38, 224),
        (90.0, 244, 92, 34, 230),
        (100.0, 214, 36, 46, 236),
        (115.0, 174, 22, 108, 240),
        (130.0, 124, 18, 138, 244),
        (150.0, 74, 10, 92, 248),
    ],
    "clct": [
        (0.0, 210, 228, 248, 0),
        (15.0, 226, 232, 240, 85),
        (35.0, 203, 213, 225, 135),
        (55.0, 162, 174, 190, 175),
        (75.0, 120, 132, 148, 208),
        (90.0, 88, 98, 114, 228),
        (100.0, 62, 70, 84, 240),
    ],
    "sun1h": [
        (0.0, 255, 250, 220, 0),
        (0.1, 254, 244, 182, 145),
        (0.25, 254, 226, 98, 190),
        (0.5, 252, 186, 42, 214),
        (0.75, 240, 120, 26, 228),
        (1.0, 186, 42, 22, 240),
    ],
    "sun6h": [
        (0.0, 255, 250, 220, 0),
        (0.1, 254, 244, 182, 140),
        (1.0, 254, 226, 98, 190),
        (2.0, 252, 196, 46, 212),
        (3.0, 248, 152, 32, 224),
        (4.0, 236, 106, 24, 232),
        (5.0, 204, 58, 22, 238),
        (6.0, 148, 26, 24, 244),
    ],
    "sun12h": [
        (0.0, 255, 250, 220, 0),
        (0.1, 254, 244, 182, 140),
        (2.0, 254, 226, 98, 190),
        (4.0, 252, 196, 46, 212),
        (6.0, 248, 152, 32, 224),
        (8.0, 236, 106, 24, 232),
        (10.0, 204, 58, 22, 238),
        (12.0, 148, 26, 24, 244),
    ],
    "sun24h": [
        (0.0, 255, 250, 220, 0),
        (0.1, 254, 244, 182, 140),
        (2.0, 254, 226, 98, 190),
        (4.0, 252, 196, 46, 212),
        (6.0, 248, 152, 32, 224),
        (9.0, 236, 106, 24, 232),
        (12.0, 204, 58, 22, 238),
        (16.0, 148, 26, 24, 244),
    ],
    "dh_snow": [
        (-15.0, 140, 20, 20, 235),
        (-8.0, 211, 47, 47, 220),
        (-3.0, 245, 124, 0, 200),
        (-0.5, 255, 204, 128, 150),
        (-0.2, 255, 255, 255, 0),
        (0.2, 255, 255, 255, 0),
        (0.5, 179, 229, 252, 150),
        (2.0, 79, 175, 242, 195),
        (5.0, 25, 118, 210, 215),
        (10.0, 94, 53, 177, 225),
        (18.0, 171, 40, 162, 232),
        (28.0, 233, 30, 99, 240),
    ],
    "eps_prob": [
        (0.0, 255, 255, 200, 0),
        (2.5, 255, 245, 157, 130),
        (15.0, 255, 235, 59, 175),
        (30.0, 255, 167, 38, 200),
        (50.0, 239, 83, 80, 218),
        (70.0, 183, 28, 28, 228),
        (85.0, 106, 27, 154, 236),
        (100.0, 49, 27, 146, 242),
    ],
}
COLOR_STOPS["tmax24h"] = list(COLOR_STOPS["t2m"])
COLOR_STOPS["tmin24h"] = list(COLOR_STOPS["t2m"])
COLOR_STOPS["gust"] = list(COLOR_STOPS["gust6h"])
COLOR_STOPS["gust1h"] = list(COLOR_STOPS["gust6h"])
COLOR_STOPS["gust24h"] = list(COLOR_STOPS["gust6h"])
COLOR_STOPS["wind10m"] = [
    (5.0, 214, 236, 252, 0),
    (15.0, 156, 212, 248, 165),
    (25.0, 96, 196, 186, 190),
    (35.0, 116, 212, 108, 202),
    (45.0, 208, 228, 72, 210),
    (55.0, 252, 214, 52, 218),
    (65.0, 252, 154, 38, 224),
    (75.0, 244, 92, 34, 230),
    (90.0, 214, 36, 46, 236),
    (110.0, 174, 22, 108, 242),
]
COLOR_STOPS["snow3h"] = [
    (0.0, 225, 245, 254, 0),
    (0.2, 200, 232, 255, 135),
    (0.5, 126, 196, 250, 178),
    (1.0, 56, 142, 230, 200),
    (2.5, 30, 90, 205, 215),
    (5.0, 94, 53, 177, 225),
    (8.0, 168, 42, 168, 232),
    (12.0, 225, 30, 108, 238),
    (15.0, 130, 12, 68, 242),
]
COLOR_STOPS["snow6h"] = [
    (0.0, 225, 245, 254, 0),
    (0.2, 200, 232, 255, 135),
    (0.5, 126, 196, 250, 178),
    (1.5, 56, 142, 230, 200),
    (3.0, 30, 90, 205, 215),
    (6.0, 94, 53, 177, 225),
    (10.0, 168, 42, 168, 232),
    (15.0, 225, 30, 108, 238),
    (20.0, 130, 12, 68, 242),
]
COLOR_STOPS["snow12h"] = [
    (0.0, 225, 245, 254, 0),
    (0.2, 200, 232, 255, 135),
    (1.0, 126, 196, 250, 178),
    (2.0, 56, 142, 230, 200),
    (5.0, 30, 90, 205, 215),
    (10.0, 94, 53, 177, 225),
    (15.0, 168, 42, 168, 232),
    (22.0, 225, 30, 108, 238),
    (30.0, 130, 12, 68, 242),
]
COLOR_STOPS["snow24h"] = [
    (0.0, 225, 245, 254, 0),
    (0.2, 200, 232, 255, 135),
    (1.0, 126, 196, 250, 178),
    (2.5, 56, 142, 230, 200),
    (5.0, 30, 90, 205, 215),
    (10.0, 94, 53, 177, 225),
    (18.0, 168, 42, 168, 232),
    (28.0, 225, 30, 108, 238),
    (40.0, 130, 12, 68, 242),
]
COLOR_STOPS["snow48h"] = [
    (0.0, 225, 245, 254, 0),
    (0.3, 200, 232, 255, 135),
    (1.0, 126, 196, 250, 178),
    (3.0, 56, 142, 230, 200),
    (8.0, 30, 90, 205, 215),
    (15.0, 94, 53, 177, 225),
    (25.0, 168, 42, 168, 232),
    (40.0, 225, 30, 108, 238),
    (60.0, 130, 12, 68, 242),
]
COLOR_STOPS["pmsl"] = [
    (965.0, 106, 27, 154, 225),
    (980.0, 49, 70, 185, 215),
    (995.0, 38, 136, 228, 200),
    (1005.0, 96, 196, 212, 185),
    (1013.0, 148, 214, 156, 175),
    (1020.0, 236, 224, 96, 185),
    (1030.0, 245, 158, 62, 205),
    (1040.0, 214, 62, 54, 220),
    (1050.0, 148, 22, 74, 232),
]
COLOR_STOPS["prec1h"] = [
    (0.0, 220, 242, 255, 0),
    (0.1, 180, 226, 255, 115),
    (0.5, 120, 195, 250, 165),
    (1.5, 52, 144, 235, 195),
    (3.5, 24, 96, 200, 212),
    (7.0, 88, 60, 195, 224),
    (12.0, 156, 39, 176, 232),
    (18.0, 216, 27, 96, 238),
    (25.0, 136, 14, 79, 244),
]
COLOR_STOPS["prec3h"] = [
    (0.0, 220, 242, 255, 0),
    (0.1, 180, 226, 255, 115),
    (0.5, 120, 195, 250, 165),
    (2.0, 52, 144, 235, 195),
    (5.0, 24, 96, 200, 212),
    (10.0, 88, 60, 195, 224),
    (16.0, 156, 39, 176, 232),
    (22.0, 216, 27, 96, 238),
    (30.0, 136, 14, 79, 244),
]
COLOR_STOPS["prec6h"] = [
    (0.0, 220, 242, 255, 0),
    (0.1, 180, 226, 255, 115),
    (0.5, 120, 195, 250, 165),
    (2.0, 52, 144, 235, 195),
    (6.0, 24, 96, 200, 212),
    (12.0, 88, 60, 195, 224),
    (20.0, 156, 39, 176, 232),
    (30.0, 216, 27, 96, 238),
    (40.0, 136, 14, 79, 244),
]
COLOR_STOPS["prec12h"] = [
    (0.0, 220, 242, 255, 0),
    (0.1, 180, 226, 255, 115),
    (0.5, 120, 195, 250, 165),
    (2.0, 52, 144, 235, 195),
    (7.0, 24, 96, 200, 212),
    (15.0, 88, 60, 195, 224),
    (25.0, 156, 39, 176, 232),
    (38.0, 216, 27, 96, 238),
    (50.0, 136, 14, 79, 244),
]
COLOR_STOPS["prec24h"] = [
    (0.0, 220, 242, 255, 0),
    (0.1, 180, 226, 255, 115),
    (0.5, 120, 195, 250, 165),
    (2.0, 52, 144, 235, 195),
    (8.0, 24, 96, 200, 212),
    (18.0, 88, 60, 195, 224),
    (30.0, 156, 39, 176, 232),
    (45.0, 216, 27, 96, 238),
    (60.0, 136, 14, 79, 244),
]
COLOR_STOPS["prec48h"] = [
    (0.0, 220, 242, 255, 0),
    (0.1, 180, 226, 255, 115),
    (1.0, 120, 195, 250, 165),
    (4.0, 52, 144, 235, 195),
    (12.0, 24, 96, 200, 212),
    (25.0, 88, 60, 195, 224),
    (40.0, 156, 39, 176, 232),
    (60.0, 216, 27, 96, 238),
    (80.0, 136, 14, 79, 244),
]

SPREAD_STOPS_BY_PARAM: Dict[str, List[Tuple[float, int, int, int, int]]] = {
    "t2m": [
        (0.0, 255, 255, 255, 0),
        (0.3, 255, 245, 157, 105),
        (1.0, 255, 213, 79, 165),
        (2.0, 255, 138, 40, 195),
        (4.0, 229, 57, 53, 215),
        (7.0, 123, 31, 162, 230),
    ],
    "tmax24h": [
        (0.0, 255, 255, 255, 0),
        (0.3, 255, 245, 157, 105),
        (1.0, 255, 213, 79, 165),
        (2.0, 255, 138, 40, 195),
        (4.0, 229, 57, 53, 215),
        (7.0, 123, 31, 162, 230),
    ],
    "tmin24h": [
        (0.0, 255, 255, 255, 0),
        (0.3, 255, 245, 157, 105),
        (1.0, 255, 213, 79, 165),
        (2.0, 255, 138, 40, 195),
        (4.0, 229, 57, 53, 215),
        (7.0, 123, 31, 162, 230),
    ],
    "tot_prec": [
        (0.0, 255, 255, 255, 0),
        (0.2, 255, 245, 157, 105),
        (1.0, 255, 213, 79, 165),
        (3.0, 255, 138, 40, 195),
        (8.0, 229, 57, 53, 215),
        (15.0, 123, 31, 162, 230),
    ],
    "prec1h": [
        (0.0, 255, 255, 255, 0),
        (0.2, 255, 245, 157, 105),
        (0.8, 255, 213, 79, 165),
        (2.0, 255, 138, 40, 195),
        (5.0, 229, 57, 53, 215),
        (10.0, 123, 31, 162, 230),
    ],
    "prec3h": [
        (0.0, 255, 255, 255, 0),
        (0.2, 255, 245, 157, 105),
        (1.0, 255, 213, 79, 165),
        (2.5, 255, 138, 40, 195),
        (6.0, 229, 57, 53, 215),
        (12.0, 123, 31, 162, 230),
    ],
    "prec6h": [
        (0.0, 255, 255, 255, 0),
        (0.2, 255, 245, 157, 105),
        (1.0, 255, 213, 79, 165),
        (3.0, 255, 138, 40, 195),
        (7.0, 229, 57, 53, 215),
        (14.0, 123, 31, 162, 230),
    ],
    "prec12h": [
        (0.0, 255, 255, 255, 0),
        (0.2, 255, 245, 157, 105),
        (1.0, 255, 213, 79, 165),
        (3.0, 255, 138, 40, 195),
        (8.0, 229, 57, 53, 215),
        (15.0, 123, 31, 162, 230),
    ],
    "prec24h": [
        (0.0, 255, 255, 255, 0),
        (0.2, 255, 245, 157, 105),
        (1.0, 255, 213, 79, 165),
        (3.5, 255, 138, 40, 195),
        (9.0, 229, 57, 53, 215),
        (18.0, 123, 31, 162, 230),
    ],
    "prec48h": [
        (0.0, 255, 255, 255, 0),
        (0.3, 255, 245, 157, 105),
        (1.5, 255, 213, 79, 165),
        (4.5, 255, 138, 40, 195),
        (11.0, 229, 57, 53, 215),
        (22.0, 123, 31, 162, 230),
    ],
    "h_snow": [
        (0.0, 255, 255, 255, 0),
        (0.3, 255, 245, 157, 105),
        (1.5, 255, 213, 79, 165),
        (4.0, 255, 138, 40, 195),
        (8.0, 229, 57, 53, 215),
        (15.0, 123, 31, 162, 230),
    ],
    "snow_prec": [
        (0.0, 255, 255, 255, 0),
        (0.2, 255, 245, 157, 105),
        (1.0, 255, 213, 79, 165),
        (3.0, 255, 138, 40, 195),
        (6.0, 229, 57, 53, 215),
        (12.0, 123, 31, 162, 230),
    ],
    "dh_snow": [
        (0.0, 255, 255, 255, 0),
        (0.3, 255, 245, 157, 105),
        (1.5, 255, 213, 79, 165),
        (4.0, 255, 138, 40, 195),
        (8.0, 229, 57, 53, 215),
        (15.0, 123, 31, 162, 230),
    ],
    "snowlmt": [
        (0.0, 255, 255, 255, 0),
        (50.0, 255, 245, 157, 105),
        (150.0, 255, 213, 79, 165),
        (300.0, 255, 138, 40, 195),
        (600.0, 229, 57, 53, 215),
        (1000.0, 123, 31, 162, 230),
    ],
    "hzerocl": [
        (0.0, 255, 255, 255, 0),
        (50.0, 255, 245, 157, 105),
        (150.0, 255, 213, 79, 165),
        (300.0, 255, 138, 40, 195),
        (600.0, 229, 57, 53, 215),
        (1000.0, 123, 31, 162, 230),
    ],
    "frz_rain": [
        (0.0, 255, 255, 255, 0),
        (0.1, 255, 245, 157, 105),
        (0.5, 255, 213, 79, 165),
        (1.0, 255, 138, 40, 195),
        (3.0, 229, 57, 53, 215),
        (6.0, 123, 31, 162, 230),
    ],
    "gust6h": [
        (0.0, 255, 255, 255, 0),
        (5.0, 255, 245, 157, 105),
        (12.0, 255, 213, 79, 165),
        (20.0, 255, 138, 40, 195),
        (32.0, 229, 57, 53, 215),
        (45.0, 123, 31, 162, 230),
    ],
    "gust24h": [
        (0.0, 255, 255, 255, 0),
        (5.0, 255, 245, 157, 105),
        (12.0, 255, 213, 79, 165),
        (20.0, 255, 138, 40, 195),
        (32.0, 229, 57, 53, 215),
        (45.0, 123, 31, 162, 230),
    ],
    "gust": [
        (0.0, 255, 255, 255, 0),
        (5.0, 255, 245, 157, 105),
        (12.0, 255, 213, 79, 165),
        (20.0, 255, 138, 40, 195),
        (32.0, 229, 57, 53, 215),
        (45.0, 123, 31, 162, 230),
    ],
    "wind10m": [
        (0.0, 255, 255, 255, 0),
        (4.0, 255, 245, 157, 105),
        (10.0, 255, 213, 79, 165),
        (16.0, 255, 138, 40, 195),
        (25.0, 229, 57, 53, 215),
        (36.0, 123, 31, 162, 230),
    ],
    "snow3h": [
        (0.0, 255, 255, 255, 0),
        (0.2, 255, 245, 157, 105),
        (0.6, 255, 213, 79, 165),
        (1.5, 255, 138, 40, 195),
        (3.5, 229, 57, 53, 215),
        (6.0, 123, 31, 162, 230),
    ],
    "snow6h": [
        (0.0, 255, 255, 255, 0),
        (0.2, 255, 245, 157, 105),
        (0.8, 255, 213, 79, 165),
        (2.0, 255, 138, 40, 195),
        (4.0, 229, 57, 53, 215),
        (8.0, 123, 31, 162, 230),
    ],
    "snow12h": [
        (0.0, 255, 255, 255, 0),
        (0.2, 255, 245, 157, 105),
        (1.0, 255, 213, 79, 165),
        (2.5, 255, 138, 40, 195),
        (5.0, 229, 57, 53, 215),
        (10.0, 123, 31, 162, 230),
    ],
    "snow24h": [
        (0.0, 255, 255, 255, 0),
        (0.2, 255, 245, 157, 105),
        (1.0, 255, 213, 79, 165),
        (2.5, 255, 138, 40, 195),
        (5.0, 229, 57, 53, 215),
        (10.0, 123, 31, 162, 230),
    ],
    "snow48h": [
        (0.0, 255, 255, 255, 0),
        (0.3, 255, 245, 157, 105),
        (1.5, 255, 213, 79, 165),
        (3.5, 255, 138, 40, 195),
        (7.5, 229, 57, 53, 215),
        (15.0, 123, 31, 162, 230),
    ],
    "pmsl": [
        (0.0, 255, 255, 255, 0),
        (1.0, 255, 245, 157, 105),
        (3.0, 255, 213, 79, 165),
        (6.0, 255, 138, 40, 195),
        (12.0, 229, 57, 53, 215),
        (20.0, 123, 31, 162, 230),
    ],
    "clct": [
        (0.0, 255, 255, 255, 0),
        (10.0, 255, 245, 157, 105),
        (25.0, 255, 213, 79, 165),
        (45.0, 255, 138, 40, 195),
        (65.0, 229, 57, 53, 215),
        (85.0, 123, 31, 162, 230),
    ],
    "sun6h": [
        (0.0, 255, 255, 255, 0),
        (0.3, 255, 245, 157, 105),
        (1.0, 255, 213, 79, 165),
        (2.0, 255, 138, 40, 195),
        (3.5, 229, 57, 53, 215),
        (5.0, 123, 31, 162, 230),
    ],
    "sun12h": [
        (0.0, 255, 255, 255, 0),
        (0.5, 255, 245, 157, 105),
        (1.5, 255, 213, 79, 165),
        (3.0, 255, 138, 40, 195),
        (5.0, 229, 57, 53, 215),
        (8.0, 123, 31, 162, 230),
    ],
    "sun24h": [
        (0.0, 255, 255, 255, 0),
        (0.5, 255, 245, 157, 105),
        (2.0, 255, 213, 79, 165),
        (4.0, 255, 138, 40, 195),
        (6.5, 229, 57, 53, 215),
        (10.0, 123, 31, 162, 230),
    ],
}

# Diskrete Sonnenscheindauer-Bins in Stunden (< 0,1 h bleibt transparent)
SUN1H_BINS: List[Tuple[float, float, int, int, int, int]] = [
    (0.1, 0.2, 254, 245, 190, 148),
    (0.2, 0.4, 254, 228, 108, 186),
    (0.4, 0.6, 252, 192, 46, 210),
    (0.6, 0.8, 242, 128, 28, 224),
    (0.8, 1.0, 194, 48, 22, 238),
]

SUN6H_BINS: List[Tuple[float, float, int, int, int, int]] = [
    (0.1, 0.5, 254, 245, 190, 148),
    (0.5, 1.0, 254, 232, 128, 178),
    (1.0, 2.0, 254, 212, 68, 200),
    (2.0, 3.0, 252, 178, 38, 214),
    (3.0, 4.0, 246, 132, 28, 224),
    (4.0, 5.0, 226, 82, 22, 232),
    (5.0, 6.0, 176, 36, 22, 240),
]

SUN12H_BINS: List[Tuple[float, float, int, int, int, int]] = [
    (0.1, 0.5, 254, 245, 190, 148),
    (0.5, 1.0, 254, 236, 140, 170),
    (1.0, 2.0, 254, 222, 92, 188),
    (2.0, 3.0, 254, 204, 58, 200),
    (3.0, 4.0, 252, 182, 40, 210),
    (4.0, 6.0, 248, 146, 30, 220),
    (6.0, 8.0, 238, 104, 24, 228),
    (8.0, 10.0, 214, 62, 22, 234),
    (10.0, 12.0, 162, 30, 22, 242),
]

SUN24H_BINS: List[Tuple[float, float, int, int, int, int]] = [
    (0.1, 0.5, 254, 245, 190, 148),
    (0.5, 1.0, 254, 236, 142, 168),
    (1.0, 2.0, 254, 224, 98, 186),
    (2.0, 4.0, 254, 204, 56, 200),
    (4.0, 6.0, 252, 176, 36, 212),
    (6.0, 8.0, 246, 138, 28, 222),
    (8.0, 10.0, 234, 96, 24, 230),
    (10.0, 12.0, 212, 58, 22, 236),
    (12.0, 14.0, 182, 36, 24, 240),
    (14.0, 16.0, 140, 22, 26, 244),
]

# Diskrete 6h-Windböen-Skala in km/h (angelehnt an Beaufort-/DWD-Warnstufen)
GUST_BINS: List[Tuple[float, float, int, int, int, int]] = [
    (20.0, 30.0, 162, 214, 248, 160),
    (30.0, 40.0, 96, 196, 186, 185),
    (40.0, 50.0, 116, 212, 108, 198),
    (50.0, 60.0, 208, 228, 72, 208),
    (60.0, 70.0, 252, 214, 52, 216),
    (70.0, 80.0, 252, 154, 38, 222),
    (80.0, 90.0, 244, 92, 34, 228),
    (90.0, 100.0, 214, 36, 46, 234),
    (100.0, 115.0, 174, 22, 108, 238),
    (115.0, 130.0, 124, 18, 138, 242),
    (130.0, 150.0, 82, 12, 98, 246),
    (150.0, 9999.0, 38, 6, 48, 248),
]

# Diskrete Höhen-Bins für Schneefallgrenze (SNOWLMT) und Nullgradgrenze (HZEROCL)
# Eisblau → Blau → Türkis → Grün → Gelb → Orange → Rot → Dunkelmagenta
SNOWLMT_BINS: List[Tuple[float, float, int, int, int, int]] = [
    (0.0, 200.0, 165, 214, 255, 220),
    (200.0, 400.0, 96, 178, 250, 218),
    (400.0, 600.0, 38, 136, 238, 216),
    (600.0, 800.0, 22, 92, 204, 214),
    (800.0, 1000.0, 24, 152, 184, 214),
    (1000.0, 1200.0, 36, 190, 146, 214),
    (1200.0, 1500.0, 94, 204, 92, 214),
    (1500.0, 1800.0, 182, 222, 68, 216),
    (1800.0, 2200.0, 248, 218, 52, 218),
    (2200.0, 2600.0, 248, 142, 34, 222),
    (2600.0, 3200.0, 224, 58, 52, 228),
    (3200.0, 9999.0, 148, 22, 92, 234),
]

HZEROCL_BINS: List[Tuple[float, float, int, int, int, int]] = [
    (0.0, 300.0, 165, 214, 255, 220),
    (300.0, 600.0, 96, 178, 250, 218),
    (600.0, 900.0, 38, 136, 238, 216),
    (900.0, 1200.0, 22, 92, 204, 214),
    (1200.0, 1500.0, 24, 158, 178, 214),
    (1500.0, 2000.0, 86, 202, 102, 214),
    (2000.0, 2500.0, 188, 222, 64, 216),
    (2500.0, 3000.0, 248, 212, 48, 218),
    (3000.0, 3500.0, 246, 136, 32, 222),
    (3500.0, 4000.0, 222, 54, 54, 228),
    (4000.0, 9999.0, 144, 20, 88, 234),
]

# Diskrete Niederschlagsskala (angelehnt an klassische meteorologische Stufen-Farbskala)
# Tupel: (lo, hi, R, G, B, A)
PREC_METEO_BINS: List[Tuple[float, float, int, int, int, int]] = [
    (0.1, 1.0, 224, 226, 245, 165),
    (1.0, 2.0, 180, 216, 255, 190),
    (2.0, 3.0, 114, 186, 255, 200),
    (3.0, 5.0, 46, 148, 255, 210),
    (5.0, 7.0, 0, 115, 255, 218),
    (7.0, 10.0, 0, 82, 204, 222),
    (10.0, 15.0, 0, 46, 122, 228),
    (15.0, 20.0, 20, 128, 20, 228),
    (20.0, 25.0, 28, 194, 28, 228),
    (25.0, 30.0, 98, 224, 0, 228),
    (30.0, 40.0, 255, 240, 20, 232),
    (40.0, 50.0, 230, 207, 0, 232),
    (50.0, 60.0, 240, 100, 0, 235),
    (60.0, 70.0, 255, 127, 36, 235),
    (70.0, 80.0, 255, 166, 102, 235),
    (80.0, 90.0, 245, 66, 108, 238),
    (90.0, 100.0, 245, 20, 74, 238),
    (100.0, 125.0, 194, 0, 0, 240),
    (125.0, 150.0, 130, 0, 0, 242),
    (150.0, 175.0, 105, 0, 115, 242),
    (175.0, 200.0, 196, 0, 230, 242),
    (200.0, 250.0, 222, 102, 255, 242),
    (250.0, 300.0, 240, 166, 255, 242),
    (300.0, 400.0, 250, 230, 255, 242),
    (400.0, 500.0, 217, 217, 217, 242),
    (500.0, 9999.0, 158, 158, 158, 244),
]


def _make_prec_meteo_bins(
    lower_edges: Sequence[float],
) -> List[Tuple[float, float, int, int, int, int]]:
    """Erstellt zeitraumabhängige Niederschlags-Bins mit exakt der Farbpalette von PREC_METEO_BINS."""
    if len(lower_edges) != len(PREC_METEO_BINS):
        raise ValueError(f"Erwartet {len(PREC_METEO_BINS)} Stufen, erhalten {len(lower_edges)}")
    out: List[Tuple[float, float, int, int, int, int]] = []
    n = len(lower_edges)
    for i, base_bin in enumerate(PREC_METEO_BINS):
        lo = float(lower_edges[i])
        hi = float(lower_edges[i + 1]) if i < n - 1 else 9999.0
        out.append((lo, hi, base_bin[2], base_bin[3], base_bin[4], base_bin[5]))
    return out


# Zeitraumabhängige diskrete Niederschlagsskalen (Basis: PREC_METEO_BINS)
# Kürzere Zeiträume erreichen Gelb/Orange/Rot deutlich früher (orientiert an DWD-Stark-/Dauerregenstufen).
PREC_METEO_BINS_BY_PARAM: Dict[str, List[Tuple[float, float, int, int, int, int]]] = {
    "tot_prec": list(PREC_METEO_BINS),
    "prec48h": _make_prec_meteo_bins(
        [0.1, 0.5, 1.0, 2.0, 4.0, 6.0, 9.0, 12.0, 16.0, 20.0, 25.0, 32.0, 40.0, 50.0, 60.0, 70.0, 80.0, 95.0, 115.0, 140.0, 165.0, 195.0, 230.0, 270.0, 320.0, 400.0]
    ),
    "prec24h": _make_prec_meteo_bins(
        [0.1, 0.5, 1.0, 2.0, 3.0, 5.0, 7.0, 10.0, 13.0, 16.0, 20.0, 25.0, 30.0, 35.0, 42.0, 50.0, 60.0, 70.0, 85.0, 100.0, 120.0, 140.0, 165.0, 190.0, 220.0, 260.0]
    ),
    "prec12h": _make_prec_meteo_bins(
        [0.1, 0.5, 1.0, 2.0, 3.0, 4.0, 6.0, 8.0, 10.0, 12.0, 15.0, 20.0, 25.0, 30.0, 35.0, 40.0, 50.0, 60.0, 75.0, 90.0, 105.0, 120.0, 140.0, 160.0, 180.0, 210.0]
    ),
    "prec6h": _make_prec_meteo_bins(
        [0.1, 0.3, 0.5, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0, 15.0, 20.0, 25.0, 30.0, 35.0, 45.0, 55.0, 65.0, 75.0, 85.0, 100.0, 115.0, 130.0, 150.0, 175.0]
    ),
    "prec3h": _make_prec_meteo_bins(
        [0.1, 0.2, 0.4, 0.7, 1.0, 1.5, 2.0, 3.0, 4.0, 5.0, 6.0, 9.0, 12.0, 16.0, 20.0, 25.0, 32.0, 40.0, 50.0, 60.0, 70.0, 80.0, 95.0, 110.0, 125.0, 150.0]
    ),
    "prec1h": _make_prec_meteo_bins(
        [0.1, 0.2, 0.3, 0.5, 0.8, 1.2, 1.6, 2.0, 3.0, 4.0, 5.0, 7.0, 10.0, 13.0, 16.0, 20.0, 25.0, 30.0, 35.0, 40.0, 50.0, 60.0, 70.0, 80.0, 90.0, 100.0]
    ),
}

# Diskrete Wahrscheinlichkeitsskala (angelehnt an meteorologische Stufenskala, eigenständige Werte/Farben)
# < 1 % bleibt transparent auf der Karte
EPS_PROB_BINS: List[Tuple[float, float, int, int, int, int]] = [
    (1.0, 5.0, 245, 152, 52, 185),
    (5.0, 10.0, 250, 198, 42, 195),
    (10.0, 20.0, 248, 228, 48, 205),
    (20.0, 30.0, 208, 224, 52, 210),
    (30.0, 40.0, 154, 204, 50, 214),
    (40.0, 50.0, 102, 178, 46, 218),
    (50.0, 60.0, 56, 152, 54, 222),
    (60.0, 70.0, 34, 126, 72, 226),
    (70.0, 80.0, 28, 102, 98, 230),
    (80.0, 90.0, 68, 72, 138, 234),
    (90.0, 100.0, 108, 44, 166, 240),
]

# Diskrete Schneehöhenänderungs-Skala (Abnahme: Orange–Gelb–Grün, neutral transparent/weiß, Zuwachs: Blau–Violett–Magenta–Rot)
DH_SNOW_BINS: List[Tuple[float, float, int, int, int, int]] = [
    # Abnahme (Tauwetter/Setzung)
    (-30.0, -20.0, 232, 108, 22, 232),
    (-20.0, -12.0, 248, 158, 28, 224),
    (-12.0, -7.0, 244, 212, 42, 214),
    (-7.0, -4.0, 192, 222, 54, 206),
    (-4.0, -2.0, 88, 188, 48, 198),
    (-2.0, -0.5, 144, 230, 88, 182),
    # Neutral (auf Karte transparent, in Legende weiß)
    (-0.5, 0.5, 255, 255, 255, 0),
    # Zuwachs (Neuschnee)
    (0.5, 1.5, 178, 228, 255, 168),
    (1.5, 3.0, 118, 186, 255, 192),
    (3.0, 5.0, 52, 138, 245, 208),
    (5.0, 8.0, 18, 96, 212, 220),
    (8.0, 12.0, 12, 54, 154, 228),
    (12.0, 18.0, 68, 22, 132, 232),
    (18.0, 26.0, 124, 24, 156, 234),
    (26.0, 38.0, 192, 22, 204, 236),
    (38.0, 55.0, 232, 118, 244, 236),
    (55.0, 80.0, 234, 72, 112, 238),
    (80.0, 9999.0, 128, 14, 24, 244),
]

# Wählbare Farbpaletten (normiert auf 0..1)
CUSTOM_PALETTES: Dict[str, Dict[str, Any]] = {
    "default": {"label": "Standard", "stops": []},
    "prec_meteo": {
        "label": "Niederschlag (Stufen: Blau–Grün–Gelb–Rot–Violett)",
        "stops": [],
        "discrete": True,
    },
    "cold_warm": {
        "label": "Kalt → Warm",
        "stops": [
            (0.00, 74, 20, 140, 220),
            (0.18, 25, 118, 210, 205),
            (0.36, 77, 182, 172, 190),
            (0.55, 220, 231, 117, 190),
            (0.74, 255, 152, 0, 205),
            (0.90, 229, 57, 53, 220),
            (1.00, 136, 14, 79, 232),
        ],
    },
    "blue_purple": {
        "label": "Blau → Violett",
        "stops": [
            (0.00, 225, 245, 254, 100),
            (0.20, 129, 212, 250, 170),
            (0.42, 41, 121, 255, 205),
            (0.66, 94, 53, 177, 220),
            (0.84, 171, 40, 162, 232),
            (1.00, 120, 10, 60, 242),
        ],
    },
    "viridis": {
        "label": "Viridis",
        "stops": [
            (0.00, 68, 1, 84, 210),
            (0.25, 59, 82, 139, 205),
            (0.50, 33, 145, 140, 205),
            (0.75, 94, 201, 98, 212),
            (1.00, 253, 231, 37, 228),
        ],
    },
    "inferno": {
        "label": "Inferno",
        "stops": [
            (0.00, 10, 8, 30, 200),
            (0.25, 87, 15, 109, 210),
            (0.50, 187, 55, 84, 215),
            (0.75, 249, 142, 8, 222),
            (1.00, 252, 255, 164, 232),
        ],
    },
    "div_snow": {
        "label": "Divergierend (Rot / Weiß / Blau)",
        "stops": [
            (0.00, 140, 20, 20, 232),
            (0.25, 239, 83, 80, 205),
            (0.46, 255, 224, 178, 130),
            (0.50, 255, 255, 255, 25),
            (0.54, 179, 229, 252, 130),
            (0.75, 30, 136, 229, 205),
            (1.00, 94, 53, 177, 232),
        ],
    },
}

RELIEF_STOPS: List[Tuple[float, int, int, int]] = [
    (-20.0, 198, 222, 194),
    (0.0, 206, 228, 198),
    (60.0, 220, 233, 202),
    (160.0, 237, 236, 204),
    (320.0, 234, 222, 182),
    (550.0, 222, 201, 154),
    (850.0, 205, 178, 132),
    (1300.0, 186, 157, 122),
    (2000.0, 195, 186, 178),
    (3000.0, 242, 242, 244),
]


def _acquire_lock_cancellable(
    lock: threading.Lock,
    cancel_event: Optional[threading.Event] = None,
    poll_s: float = 0.2,
) -> None:
    if cancel_event is None:
        lock.acquire()
        return
    while True:
        if cancel_event.is_set():
            raise InterruptedError("Preload abgebrochen")
        if lock.acquire(timeout=poll_s):
            return


def _iter_completed_cancellable(
    futs: Sequence[concurrent.futures.Future[Any]],
    cancel_event: Optional[threading.Event] = None,
    poll_s: float = 0.5,
) -> Any:
    if cancel_event is None:
        yield from concurrent.futures.as_completed(futs)
        return
    pending = set(futs)
    wake = threading.Event()

    def _on_done(_fut: concurrent.futures.Future[Any]) -> None:
        wake.set()

    for f in futs:
        f.add_done_callback(_on_done)

    while pending:
        if cancel_event.is_set():
            for f in pending:
                f.cancel()
            raise InterruptedError("Preload abgebrochen")
        done_set = {f for f in pending if f.done()}
        if done_set:
            pending -= done_set
            for fut in done_set:
                if cancel_event.is_set():
                    for f in pending:
                        f.cancel()
                    raise InterruptedError("Preload abgebrochen")
                yield fut
            continue
        wake.clear()
        if any(f.done() for f in pending):
            continue
        wake.wait(timeout=poll_s)


def _shutdown_pool(
    pool: concurrent.futures.ThreadPoolExecutor,
    cancel_event: Optional[threading.Event] = None,
    cancelled: bool = False,
) -> None:
    if cancelled or (cancel_event is not None and cancel_event.is_set()):
        pool.shutdown(wait=False, cancel_futures=True)
    else:
        pool.shutdown(wait=True, cancel_futures=False)


def http_get_bytes(
    url: str,
    timeout: int = 20,
    retries: int = 3,
    cancel_event: Optional[threading.Event] = None,
    accept_gzip: bool = False,
) -> bytes:
    delays = [0.3, 0.8, 1.5]
    last_err: Optional[Exception] = None
    decode_body = bool(accept_gzip) or not url.endswith(".grib2")
    req_headers = {"User-Agent": USER_AGENT, "Accept-Encoding": "gzip, deflate" if accept_gzip else "identity"}
    for attempt in range(retries):
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Preload abgebrochen")
        retry_after_s: Optional[float] = None
        try:
            with _DWD_HTTP_SEM:
                if _HTTP_POOL is not None:
                    req_timeout = urllib3.Timeout(connect=4.0, read=float(timeout)) if urllib3 is not None else float(timeout)
                    resp = _HTTP_POOL.request(
                        "GET",
                        url,
                        headers=req_headers,
                        timeout=req_timeout,
                        preload_content=False,
                        decode_content=decode_body,
                    )
                    conn_released = False
                    try:
                        status = int(resp.status)
                        if status == 404:
                            resp.drain_conn()
                            resp.release_conn()
                            conn_released = True
                            raise urllib.error.HTTPError(url, 404, "Not Found", resp.headers, None)  # type: ignore[arg-type]
                        if status in (400, 403, 410):
                            resp.drain_conn()
                            resp.release_conn()
                            conn_released = True
                            raise urllib.error.HTTPError(url, status, f"HTTP {status}", resp.headers, None)  # type: ignore[arg-type]
                        if status in (429, 503):
                            ra_raw = resp.headers.get("Retry-After")
                            if ra_raw:
                                try:
                                    retry_after_s = max(0.3, min(12.0, float(str(ra_raw).strip())))
                                except (TypeError, ValueError):
                                    retry_after_s = None
                            resp.drain_conn()
                            resp.release_conn()
                            conn_released = True
                            raise RuntimeError(f"HTTP {status} für {url}")
                        if status >= 300:
                            resp.drain_conn()
                            resp.release_conn()
                            conn_released = True
                            raise RuntimeError(f"HTTP {status} für {url}")
                        chunks: List[bytes] = []
                        if cancel_event is not None and cancel_event.is_set():
                            raise InterruptedError("Preload abgebrochen")
                        for chunk in resp.stream(65536, decode_content=decode_body):
                            if cancel_event is not None and cancel_event.is_set():
                                raise InterruptedError("Preload abgebrochen")
                            if chunk:
                                chunks.append(chunk)
                        resp.release_conn()
                        conn_released = True
                        return b"".join(chunks)
                    except BaseException:
                        if not conn_released:
                            try:
                                resp.close()
                            except Exception:
                                pass
                        raise
                req = urllib.request.Request(url, headers=req_headers)
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    chunks = []
                    while True:
                        if cancel_event is not None and cancel_event.is_set():
                            raise InterruptedError("Preload abgebrochen")
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        chunks.append(chunk)
                    return b"".join(chunks)
        except InterruptedError:
            raise
        except urllib.error.HTTPError as exc:
            last_err = exc
            if exc.code in (400, 403, 404, 410):
                raise
        except Exception as exc:
            last_err = exc
        if attempt < retries - 1:
            base_delay = retry_after_s if retry_after_s is not None else delays[min(attempt, len(delays) - 1)]
            delay = base_delay * random.uniform(0.75, 1.25)
            if cancel_event is not None:
                if cancel_event.wait(delay):
                    raise InterruptedError("Preload abgebrochen")
            else:
                time.sleep(delay)
    raise RuntimeError(f"Download fehlgeschlagen: {url} ({last_err})")


def fast_nan_stats(stack: np.ndarray) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Vektorisierte EPS-Statistik (mean, p10, p50, p90) über axis=0.
    Vermeidet den 60–116× langsameren np.nanpercentile-Pfad bei Rand-NaNs."""
    _, ny, nx = stack.shape
    mean_arr = np.full((ny, nx), np.nan, dtype=np.float32)
    p10_arr = np.full((ny, nx), np.nan, dtype=np.float32)
    p50_arr = np.full((ny, nx), np.nan, dtype=np.float32)
    p90_arr = np.full((ny, nx), np.nan, dtype=np.float32)

    fin = np.isfinite(stack)
    all_fin = fin.all(axis=0)
    if np.any(all_fin):
        cols = stack[:, all_fin]
        mean_arr[all_fin] = np.mean(cols, axis=0)
        p10, p50, p90 = np.percentile(cols, [10, 50, 90], axis=0)
        p10_arr[all_fin] = p10
        p50_arr[all_fin] = p50
        p90_arr[all_fin] = p90

    partial = (~all_fin) & fin.any(axis=0)
    if np.any(partial):
        pcols = stack[:, partial]
        mean_arr[partial] = np.nanmean(pcols, axis=0)
        p10, p50, p90 = np.nanpercentile(pcols, [10, 50, 90], axis=0)
        p10_arr[partial] = p10
        p50_arr[partial] = p50
        p90_arr[partial] = p90

    return mean_arr, p10_arr, p50_arr, p90_arr


def http_exists_status(url: str, timeout: int = 8) -> int:
    """Prüft per HEAD: 200 = vorhanden, 404 = sicher nicht vorhanden, -1 = transienter Fehler."""
    try:
        if _HTTP_POOL is not None and urllib3 is not None:
            req_timeout = urllib3.Timeout(connect=3.0, read=float(timeout))
            resp = _HTTP_POOL.request("HEAD", url, timeout=req_timeout)
            st = int(resp.status)
            if st == 200:
                return 200
            if st in (404, 410):
                return 404
            return -1
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 if int(resp.status) == 200 else -1
    except urllib.error.HTTPError as exc:
        if exc.code in (404, 410):
            return 404
        return -1
    except Exception:
        return -1


def http_exists(url: str, timeout: int = 10) -> bool:
    return http_exists_status(url, timeout=timeout) == 200


def decode_grib_message(raw: bytes) -> np.ndarray:
    gid = eccodes.codes_new_from_message(raw)
    try:
        has_bitmap = False
        mv = 9999.0
        try:
            has_bitmap = eccodes.codes_get_long(gid, "bitmapPresent") != 0
            if has_bitmap:
                mv = float(eccodes.codes_get_double(gid, "missingValue"))
        except Exception:
            has_bitmap = False
        vals = np.asarray(eccodes.codes_get_values(gid), dtype=np.float64)
        if has_bitmap:
            vals[vals == mv] = np.nan
        return vals
    finally:
        eccodes.codes_release(gid)


def decode_grib_message_indexed(
    raw: bytes,
    idx_grid: np.ndarray,
    valid_mask: np.ndarray,
) -> np.ndarray:
    """Dekodiert eine GRIB2-Nachricht und slicet direkt auf das Zielgitter (spart ~65x Speicherbandbreite)."""
    gid = eccodes.codes_new_from_message(raw)
    try:
        has_bitmap = False
        mv = 9999.0
        try:
            has_bitmap = eccodes.codes_get_long(gid, "bitmapPresent") != 0
            if has_bitmap:
                mv = float(eccodes.codes_get_double(gid, "missingValue"))
        except Exception:
            has_bitmap = False
        vals = np.asarray(eccodes.codes_get_values(gid))
        reg = vals[idx_grid].astype(np.float32)
        if has_bitmap:
            reg[reg == np.float32(mv)] = np.nan
        if not bool(valid_mask.all()):
            reg[~valid_mask] = np.nan
        return reg
    finally:
        eccodes.codes_release(gid)


_SUBHOURLY_PAT = re.compile(r"_\d{10}_\d{2,3}_(15|30|45)_")


def _cleanup_dwd_classic_caches_for_runs(valid_run_ids: Optional[set] = None) -> None:
    now = time.time()
    with _DWD_CLASSIC_INDEX_LOCK:
        stale_keys = [
            k for k, (ts, _m) in _DWD_CLASSIC_INDEX_CACHE.items()
            if (now - ts) > 3600.0 or (valid_run_ids is not None and k[1] not in valid_run_ids)
        ]
        for k in stale_keys:
            _DWD_CLASSIC_INDEX_CACHE.pop(k, None)
            _DWD_CLASSIC_KEY_LOCKS.pop(k, None)
        if len(_DWD_CLASSIC_WARNED) > 200:
            _DWD_CLASSIC_WARNED.clear()


def _get_dwd_classic_key_lock(key: Tuple[str, str, str]) -> threading.Lock:
    with _DWD_CLASSIC_INDEX_LOCK:
        lk = _DWD_CLASSIC_KEY_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _DWD_CLASSIC_KEY_LOCKS[key] = lk
        return lk


def resolve_dwd_classic_eps_urls(
    model: str,
    run_id: str,
    dwd_var: str,
    cancel_event: Optional[threading.Event] = None,
    required_step: Optional[int] = None,
) -> Dict[int, str]:
    """Ermittelt exakte DWD-Multi-Member-.grib2.bz2-URLs je Vorhersagestunde aus dem
    klassischen Verzeichnis /weather/nwp/{model}/grib/{hh}/{var}/ (1 HTTP-Request je Variable/Lauf)."""
    var_lower = dwd_var.lower()
    cache_key = (model, run_id, var_lower)
    now = time.time()
    with _DWD_CLASSIC_INDEX_LOCK:
        hit = _DWD_CLASSIC_INDEX_CACHE.get(cache_key)
        if hit is not None:
            age = now - hit[0]
            ttl = 600.0 if hit[1] else 30.0
            missing_recent = False
            if required_step is not None and hit[1] and int(required_step) not in hit[1] and age > 30.0:
                try:
                    missing_recent = (dt.datetime.now(dt.timezone.utc) - parse_run_dt(run_id)).total_seconds() < 14400.0
                except Exception:
                    missing_recent = False
            if age < ttl and not missing_recent:
                return hit[1]

    lk = _get_dwd_classic_key_lock(cache_key)
    _acquire_lock_cancellable(lk, cancel_event)
    try:
        now = time.time()
        with _DWD_CLASSIC_INDEX_LOCK:
            hit = _DWD_CLASSIC_INDEX_CACHE.get(cache_key)
            if hit is not None:
                age = now - hit[0]
                ttl = 600.0 if hit[1] else 30.0
                missing_recent = False
                if required_step is not None and hit[1] and int(required_step) not in hit[1] and age > 30.0:
                    try:
                        missing_recent = (dt.datetime.now(dt.timezone.utc) - parse_run_dt(run_id)).total_seconds() < 14400.0
                    except Exception:
                        missing_recent = False
                if age < ttl and not missing_recent:
                    return hit[1]

        run_dt = parse_run_dt(run_id)
        hh = run_dt.strftime("%H")
        run_stamp = run_dt.strftime("%Y%m%d%H")
        dir_url = f"{DWD_CLASSIC_NWP_BASE}/{model}/grib/{hh}/{var_lower}/"
        url_map: Dict[int, str] = {}
        exact_steps: set = set()
        try:
            html_bytes = http_get_bytes(dir_url, timeout=12, retries=2, cancel_event=cancel_event, accept_gzip=True)
            html = html_bytes.decode("utf-8", errors="ignore")
            step_pat = re.compile(rf"_{re.escape(run_stamp)}_(\d{{2,3}})_")
            exact_pat = re.compile(rf"_{re.escape(run_stamp)}_(\d{{2,3}})(?:_00)?_.*_{re.escape(var_lower)}\.grib2\.bz2$", re.IGNORECASE)
            for href in re.findall(r'href="([^"]+)"', html):
                if not href.endswith(".grib2.bz2"):
                    continue
                if not href.startswith(f"{model}_"):
                    continue
                if "_icosahedral_single-level_" not in href:
                    continue
                if _SUBHOURLY_PAT.search(href):
                    continue
                m = step_pat.search(href)
                if not m:
                    continue
                step = int(m.group(1))
                is_exact = bool(exact_pat.search(href))
                if step not in url_map or (is_exact and step not in exact_steps):
                    url_map[step] = urllib.parse.urljoin(dir_url, href)
                    if is_exact:
                        exact_steps.add(step)
        except InterruptedError:
            raise
        except Exception:
            url_map = {}

        with _DWD_CLASSIC_INDEX_LOCK:
            _DWD_CLASSIC_INDEX_CACHE[cache_key] = (time.time(), url_map)
        return url_map
    finally:
        lk.release()


def fetch_dwd_classic_eps_step(
    model: str,
    run_id: str,
    dwd_var: str,
    step: int,
    idx_grid: np.ndarray,
    valid_mask: np.ndarray,
    expected_members: int,
    expected_grid_size: int = 0,
    cancel_event: Optional[threading.Event] = None,
    split_across_workers: bool = True,
    grid_cache_path: Optional[str] = None,
    idx_key: str = "idx_grid",
    valid_key: str = "valid_mask",
) -> Optional[np.ndarray]:
    """Lädt und dekodiert eine einzelne DWD-Multi-Member-.grib2.bz2-Datei (alle Member in 1 Request)."""
    url_map = resolve_dwd_classic_eps_urls(
        model, run_id, dwd_var, cancel_event=cancel_event, required_step=int(step)
    )
    url = url_map.get(int(step))
    if not url:
        return None
    try:
        raw_bz2 = http_get_bytes(url, timeout=45, retries=2, cancel_event=cancel_event)
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Preload abgebrochen")
        return grib_mp_worker.decode_dwd_multi_member_bz2(
            raw_bz2,
            idx_grid,
            valid_mask,
            expected_members=expected_members,
            expected_grid_size=expected_grid_size,
            use_mp=True,
            split_across_workers=split_across_workers,
            grid_cache_path=grid_cache_path,
            idx_key=idx_key,
            valid_key=valid_key,
            cancel_event=cancel_event,
        )
    except InterruptedError:
        raise
    except Exception as exc:
        warn_key = (model, run_id, dwd_var.lower())
        if warn_key not in _DWD_CLASSIC_WARNED:
            _DWD_CLASSIC_WARNED.add(warn_key)
            print(
                f"[{model}] Multi-Member-Fallback auf /v1/m/ für {dwd_var} ({run_id}): {exc}",
                flush=True,
            )
        return None


def fetch_dwd_classic_eps_steps_batch(
    model: str,
    run_id: str,
    dwd_var: str,
    steps: Sequence[int],
    idx_grid: np.ndarray,
    valid_mask: np.ndarray,
    expected_members: int,
    expected_grid_size: int = 0,
    cancel_event: Optional[threading.Event] = None,
    pool: Optional[concurrent.futures.ThreadPoolExecutor] = None,
    progress_cb: Optional[Any] = None,
    grid_cache_path: Optional[str] = None,
    idx_key: str = "idx_grid",
    valid_key: str = "valid_mask",
) -> Optional[Dict[int, np.ndarray]]:
    """Lädt & dekodiert mehrere DWD-Multi-Member-.grib2.bz2-Stunden gepipelined (I/O || CPU)."""
    req_steps = [int(s) for s in steps]
    if not req_steps:
        return {}
    url_map = resolve_dwd_classic_eps_urls(
        model, run_id, dwd_var, cancel_event=cancel_event, required_step=req_steps[-1]
    )
    if not all(s in url_map for s in req_steps):
        return None

    total_units = len(req_steps) * expected_members
    done_units = 0
    prog_lock = threading.Lock()
    own_pool = pool is None
    use_pool = (
        concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(req_steps)))
        if own_pool
        else pool
    )
    assert use_pool is not None
    cancelled = False
    futs: Dict[concurrent.futures.Future[Any], int] = {}

    def _dl_and_decode_one(s: int) -> Tuple[int, np.ndarray]:
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Preload abgebrochen")
        blob = http_get_bytes(url_map[s], timeout=45, retries=2, cancel_event=cancel_event)
        if progress_cb is not None:
            with prog_lock:
                nonlocal done_units
                done_units += max(1, expected_members // 2)
                progress_cb(min(done_units, total_units - 1), total_units)
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Preload abgebrochen")
        stack = grib_mp_worker.decode_dwd_multi_member_bz2(
            blob,
            idx_grid,
            valid_mask,
            expected_members=expected_members,
            expected_grid_size=expected_grid_size,
            use_mp=True,
            split_across_workers=(len(req_steps) == 1),
            grid_cache_path=grid_cache_path,
            idx_key=idx_key,
            valid_key=valid_key,
            cancel_event=cancel_event,
        )
        return s, stack

    try:
        out_map: Dict[int, np.ndarray] = {}
        futs = {use_pool.submit(_dl_and_decode_one, s): s for s in req_steps}
        for fut in _iter_completed_cancellable(list(futs.keys()), cancel_event):
            s, st = fut.result()
            out_map[s] = st
            if progress_cb is not None:
                with prog_lock:
                    done_units += max(1, expected_members - (expected_members // 2))
                    progress_cb(min(done_units, total_units), total_units)
        if progress_cb is not None:
            progress_cb(total_units, total_units)
        return out_map
    except InterruptedError:
        cancelled = True
        for f in futs:
            f.cancel()
        raise
    except Exception as exc:
        for f in futs:
            f.cancel()
        warn_key = (model, run_id, dwd_var.lower())
        if warn_key not in _DWD_CLASSIC_WARNED:
            _DWD_CLASSIC_WARNED.add(warn_key)
            print(
                f"[{model}] Multi-Member-Batch-Fallback auf /v1/m/ für {dwd_var} ({run_id}): {exc}",
                flush=True,
            )
        return None
    finally:
        if own_pool:
            _shutdown_pool(use_pool, cancel_event, cancelled)


def run_to_slug(run_id: str) -> str:
    return run_id.replace(":", "").replace("-", "").replace("%3A", "")


def parse_run_dt(run_id: str) -> dt.datetime:
    clean = urllib.parse.unquote(run_id).strip("/")
    return dt.datetime.fromisoformat(clean).replace(tzinfo=dt.timezone.utc)


def format_local_dt(utc_dt: dt.datetime, short: bool = False) -> str:
    loc = utc_dt.astimezone(LOCAL_TZ)
    if short:
        wds = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]
        return f"{wds[loc.weekday()]}, {loc.strftime('%d.%m. %H:%M')}"
    tz_label = loc.tzname() or ""
    if tz_label == "CET":
        tz_label = "MEZ"
    elif tz_label == "CEST":
        tz_label = "MESZ"
    return f"{loc.strftime('%Y-%m-%d %H:%M')} {tz_label}".strip()


def build_nice_ticks(vmin: float, vmax: float, count: int = 7) -> List[float]:
    span = vmax - vmin
    if not math.isfinite(span) or span <= 0:
        return [round(vmin, 1), round(vmax, 1)]
    raw_step = span / max(1, count - 1)
    mag = 10.0 ** math.floor(math.log10(raw_step))
    norm = raw_step / mag
    if norm <= 1.2:
        step = 1.0 * mag
    elif norm <= 2.2:
        step = 2.0 * mag
    elif norm <= 3.5:
        step = 2.5 * mag
    elif norm <= 7.0:
        step = 5.0 * mag
    else:
        step = 10.0 * mag

    ticks = [round(vmin, 2)]
    cur = math.ceil((vmin + step * 0.25) / step) * step
    while cur < vmax - step * 0.25:
        t = round(cur, 2)
        if t == -0.0:
            t = 0.0
        ticks.append(t)
        cur += step
    ticks.append(round(vmax, 2))
    # Duplikate entfernen und Ganzzahlen als int ausgeben
    cleaned: List[float] = []
    for t in ticks:
        val = int(t) if float(t).is_integer() else round(float(t), 2)
        if not cleaned or val > cleaned[-1]:
            cleaned.append(val)
    return cleaned


def resolve_stops(
    param: str,
    mode: str,
    vmin: Optional[float] = None,
    vmax: Optional[float] = None,
    cutoff: Optional[float] = None,
    palette: str = "default",
) -> Tuple[List[Tuple[float, int, int, int, int]], List[float], Optional[float]]:
    """Erstellt Farbstops, Ticks und ggf. Transparenz-Cutoff unter Berücksichtigung von Overrides."""
    if mode == "eps_prob":
        base_stops = list(COLOR_STOPS["eps_prob"])
    elif mode == "eps_spread":
        base_stops = list(SPREAD_STOPS_BY_PARAM[param])
    else:
        base_stops = list(COLOR_STOPS[param])

    old_min = base_stops[0][0]
    old_max = base_stops[-1][0]
    is_custom_range = vmin is not None or vmax is not None
    new_min = old_min if vmin is None or not math.isfinite(vmin) else float(vmin)
    new_max = old_max if vmax is None or not math.isfinite(vmax) else float(vmax)
    if new_max <= new_min:
        new_max = new_min + 1.0

    # Palette auswählen
    pal_key = palette if palette in CUSTOM_PALETTES else "default"
    if pal_key != "default":
        norm_stops = CUSTOM_PALETTES[pal_key]["stops"]
        stops: List[Tuple[float, int, int, int, int]] = [
            (new_min + f * (new_max - new_min), r, g, b, a) for f, r, g, b, a in norm_stops
        ]
    elif is_custom_range:
        # Spezialfall dh_snow: Null als neutrale Mitte verankern
        if param == "dh_snow" and mode not in ("eps_prob", "eps_spread") and new_min < 0.0 < new_max:
            neg = [s for s in base_stops if s[0] < 0.0]
            pos = [s for s in base_stops if s[0] > 0.0]
            old_neg_min = neg[0][0]
            old_pos_max = pos[-1][0]
            stops = []
            for v, r, g, b, a in neg:
                nv = (v / old_neg_min) * new_min
                stops.append((nv, r, g, b, a))
            for v, r, g, b, a in pos:
                nv = (v / old_pos_max) * new_max
                stops.append((nv, r, g, b, a))
            # Strikte Monotonie sicherstellen
            stops.sort(key=lambda s: s[0])
        else:
            span_old = max(1e-6, old_max - old_min)
            stops = [
                (new_min + ((v - old_min) / span_old) * (new_max - new_min), r, g, b, a)
                for v, r, g, b, a in base_stops
            ]
    else:
        stops = base_stops

    # Ticks bestimmen
    if not is_custom_range:
        if mode == "eps_prob":
            ticks: List[float] = [0, 15, 30, 50, 70, 85, 100]
        elif mode == "eps_spread":
            ticks = [s[0] for s in base_stops]
        else:
            ticks_map: Dict[str, List[float]] = {
                "t2m": [-20, -10, -5, 0, 5, 10, 15, 20, 25, 30, 35],
                "tmax24h": [-20, -10, -5, 0, 5, 10, 15, 20, 25, 30, 35],
                "tmin24h": [-20, -10, -5, 0, 5, 10, 15, 20, 25, 30, 35],
                "tot_prec": [0, 0.5, 2, 5, 10, 20, 35, 55],
                "prec1h": [0, 0.2, 1, 2, 5, 10, 15, 25],
                "prec3h": [0, 0.5, 1, 3, 6, 12, 20, 30],
                "prec6h": [0, 0.5, 2, 5, 10, 20, 30, 40],
                "prec12h": [0, 0.5, 2, 5, 10, 20, 35, 50],
                "prec24h": [0, 0.5, 2, 5, 10, 20, 35, 60],
                "prec48h": [0, 1, 5, 10, 20, 40, 60, 80],
                "h_snow": [0, 0.5, 2, 5, 10, 20, 35, 60, 100],
                "dh_snow": [-15, -8, -3, 0, 2, 5, 10, 18, 28],
                "snowlmt": [0, 400, 800, 1200, 1600, 2000, 2600, 3200],
                "hzerocl": [0, 500, 1000, 1500, 2000, 2500, 3200, 4000],
                "snow_prec": [0, 0.5, 1, 3, 6, 12, 20, 32, 45],
                "snow3h": [0, 0.2, 0.5, 1, 2.5, 5, 8, 12, 15],
                "snow6h": [0, 0.2, 0.5, 1.5, 3, 6, 10, 15, 20],
                "snow12h": [0, 0.2, 1, 2, 5, 10, 15, 22, 30],
                "snow24h": [0, 0.5, 1, 2.5, 5, 10, 18, 28, 40],
                "snow48h": [0, 0.5, 1, 3, 8, 15, 25, 40, 60],
                "frz_rain": [0, 0.1, 0.5, 1, 3, 7, 15],
                "gust1h": [20, 30, 40, 50, 60, 70, 80, 90, 100, 115, 130, 150],
                "gust6h": [20, 30, 40, 50, 60, 70, 80, 90, 100, 115, 130, 150],
                "gust24h": [20, 30, 40, 50, 60, 70, 80, 90, 100, 115, 130, 150],
                "clct": [0, 10, 25, 50, 75, 90, 100],
                "sun1h": [0, 0.2, 0.4, 0.6, 0.8, 1.0],
                "sun6h": [0, 0.5, 1, 2, 3, 4, 5, 6],
                "sun12h": [0, 1, 2, 4, 6, 8, 10, 12],
                "sun24h": [0, 1, 2, 4, 6, 8, 10, 12, 14, 16],
                "pmsl": [980, 990, 1000, 1010, 1015, 1020, 1030, 1040],
                "wind10m": [0, 10, 20, 30, 40, 50, 65, 80, 100],
                "gust": [20, 30, 40, 50, 60, 70, 80, 90, 100, 115, 130, 150],
            }
            ticks = ticks_map.get(param) or build_nice_ticks(new_min, new_max, count=7)
    else:
        ticks = build_nice_ticks(new_min, new_max, count=7)

    eff_cutoff: Optional[float] = None
    if cutoff is not None and math.isfinite(cutoff):
        eff_cutoff = float(cutoff)

    return stops, ticks, eff_cutoff


def apply_colormap_rgba(
    vals: np.ndarray,
    stops: Sequence[Tuple[float, int, int, int, int]],
    cutoff: Optional[float] = None,
    symmetric_cutoff: bool = False,
) -> np.ndarray:
    n_s = len(stops)
    xs = np.array([s[0] for s in stops], dtype=np.float32)
    rgba_lut = np.array([[s[1], s[2], s[3], s[4]] for s in stops], dtype=np.float32)

    valid = np.isfinite(vals)
    safe = np.where(valid, vals, xs[0]).astype(np.float32, copy=False)

    if n_s <= 1:
        f_out = np.broadcast_to(rgba_lut[0], vals.shape + (4,)).copy()
    else:
        idx = np.clip(np.searchsorted(xs, safe, side="right") - 1, 0, n_s - 2)
        x0 = xs[idx]
        dx = xs[idx + 1] - x0
        t = np.where(dx > np.float32(0.0), (safe - x0) / np.where(dx > np.float32(0.0), dx, np.float32(1.0)), np.float32(0.0))
        np.clip(t, 0.0, 1.0, out=t)
        c0 = rgba_lut[idx]
        c1 = rgba_lut[idx + 1]
        f_out = c0 + (c1 - c0) * t[..., None]

    out = np.clip(np.rint(f_out), 0, 255).astype(np.uint8)
    a = out[..., 3]
    if not bool(valid.all()):
        a[~valid] = 0
    if cutoff is not None:
        if symmetric_cutoff:
            a[np.abs(safe) < abs(cutoff)] = 0
        else:
            a[safe < cutoff] = 0
    return out


def parse_bbox_fractions(
    bbox: Optional[Tuple[float, float, float, float]] = None,
) -> Tuple[float, float, float, float, bool]:
    """Konvertiert (lat_min, lat_max, lon_min, lon_max) in normierte Raster-Fraktionen (fx0, fy0, fx1, fy1, is_full)."""
    if bbox is None:
        return 0.0, 0.0, 1.0, 1.0, True
    lat_min, lat_max, lon_min, lon_max = bbox
    lat_lo = max(LAT_MIN, min(LAT_MAX, float(lat_min)))
    lat_hi = max(LAT_MIN, min(LAT_MAX, float(lat_max)))
    lon_lo = max(LON_MIN, min(LON_MAX, float(lon_min)))
    lon_hi = max(LON_MIN, min(LON_MAX, float(lon_max)))
    if lat_hi <= lat_lo or lon_hi <= lon_lo:
        return 0.0, 0.0, 1.0, 1.0, True
    fx0 = (lon_lo - LON_MIN) / (LON_MAX - LON_MIN)
    fx1 = (lon_hi - LON_MIN) / (LON_MAX - LON_MIN)
    fy0 = (LAT_MAX - lat_hi) / (LAT_MAX - LAT_MIN)
    fy1 = (LAT_MAX - lat_lo) / (LAT_MAX - LAT_MIN)
    is_full = fx0 <= 0.002 and fy0 <= 0.002 and fx1 >= 0.998 and fy1 >= 0.998
    return fx0, fy0, fx1, fy1, is_full


def compute_output_size(
    fx0: float,
    fy0: float,
    fx1: float,
    fy1: float,
    out_w: int = 1000,
) -> Tuple[int, int]:
    """Berechnet (w, h) exakt passend zum geografischen Seitenverhältnis des Ausschnitts."""
    w = max(400, min(1600, int(out_w)))
    frac_w = max(1e-4, fx1 - fx0)
    frac_h = max(1e-4, fy1 - fy0)
    h = int(round(w * (frac_h / frac_w) / ASPECT_RATIO))
    h = max(200, min(2200, h))
    return w, h


def resample_field_bbox(
    field: np.ndarray,
    fx0: float,
    fy0: float,
    fx1: float,
    fy1: float,
    out_w: int,
    out_h: int,
) -> np.ndarray:
    """NaN-sichere subpixel-exakte bilineare Ausschnitts-Transformation eines Float-Felds."""
    h, w = field.shape
    extent = (
        fx0 * (w - 1) + 0.5,
        fy0 * (h - 1) + 0.5,
        fx1 * (w - 1) + 0.5,
        fy1 * (h - 1) + 0.5,
    )
    field_f = field.astype(np.float32, copy=False)
    valid_bool = np.isfinite(field_f)
    if bool(valid_bool.all()):
        return np.asarray(
            Image.fromarray(field_f, mode="F").transform((out_w, out_h), Image.Transform.EXTENT, extent, Image.Resampling.BILINEAR),
            dtype=np.float32,
        )
    valid = valid_bool.astype(np.float32)
    filled = np.where(valid_bool, field_f, 0.0).astype(np.float32)
    f_up = np.asarray(
        Image.fromarray(filled, mode="F").transform((out_w, out_h), Image.Transform.EXTENT, extent, Image.Resampling.BILINEAR),
        dtype=np.float32,
    )
    w_up = np.asarray(
        Image.fromarray(valid, mode="F").transform((out_w, out_h), Image.Transform.EXTENT, extent, Image.Resampling.BILINEAR),
        dtype=np.float32,
    )
    return np.where(w_up > 0.5, f_up / np.maximum(w_up, 1e-6), np.nan).astype(np.float32)


def resample_rgba_bbox(
    rgba: np.ndarray,
    fx0: float,
    fy0: float,
    fx1: float,
    fy1: float,
    out_w: int,
    out_h: int,
) -> Image.Image:
    """Subpixel-exakte bilineare RGBA-Ausschnitts-Transformation via nativem Pillow-RGBa (C-Premultiplied)."""
    alpha_u8 = rgba[:, :, 3]
    if int(alpha_u8.max()) == 0:
        return Image.new("RGBA", (out_w, out_h), (0, 0, 0, 0))
    h, w, _ = rgba.shape
    extent = (
        fx0 * (w - 1) + 0.5,
        fy0 * (h - 1) + 0.5,
        fx1 * (w - 1) + 0.5,
        fy1 * (h - 1) + 0.5,
    )
    img_in = Image.fromarray(rgba, mode="RGBA")
    if int(alpha_u8.min()) == 255:
        return img_in.transform((out_w, out_h), Image.Transform.EXTENT, extent, Image.Resampling.BILINEAR)
    return (
        img_in.convert("RGBa")
        .transform((out_w, out_h), Image.Transform.EXTENT, extent, Image.Resampling.BILINEAR)
        .convert("RGBA")
    )


def upscale_field_2x(field: np.ndarray, scale: int = 2) -> np.ndarray:
    """Skaliert ein Float-Feld NaN-sicher bilinear hoch, ideal vor diskreter Klassifizierung."""
    h, w = field.shape
    valid = np.isfinite(field).astype(np.float32)
    filled = np.where(np.isfinite(field), field, 0.0).astype(np.float32)
    f_up = np.asarray(
        Image.fromarray(filled, mode="F").resize((w * scale, h * scale), Image.Resampling.BILINEAR),
        dtype=np.float32,
    )
    w_up = np.asarray(
        Image.fromarray(valid, mode="F").resize((w * scale, h * scale), Image.Resampling.BILINEAR),
        dtype=np.float32,
    )
    return np.where(w_up > 0.5, f_up / np.maximum(w_up, 1e-6), np.nan).astype(np.float32)


def apply_discrete_bins_rgba(
    vals: np.ndarray,
    bins: Sequence[Tuple[float, float, int, int, int, int]],
    cutoff: Optional[float] = None,
    clamp_low: bool = False,
    symmetric_cutoff: bool = False,
) -> np.ndarray:
    """Weist Werten diskrete RGBA-Klassen zu (saubere Kanten ohne Mischfarben)."""
    h, w = vals.shape
    out = np.zeros((h, w, 4), dtype=np.uint8)
    if not bins:
        return out
    edges = np.array([b[0] for b in bins], dtype=np.float32)
    colors = np.array([[b[2], b[3], b[4], b[5]] for b in bins], dtype=np.uint8)

    valid = np.isfinite(vals)
    mask = valid.copy()
    if not clamp_low:
        min_edge = float(edges[0])
        if cutoff is not None:
            min_edge = max(min_edge, float(cutoff))
        mask &= vals >= min_edge
    elif cutoff is not None:
        if symmetric_cutoff:
            mask &= np.abs(vals) >= abs(float(cutoff))
        else:
            mask &= vals >= float(cutoff)
    if not np.any(mask):
        return out

    idx = np.searchsorted(edges, vals[mask], side="right") - 1
    idx = np.clip(idx, 0, len(bins) - 1)
    out[mask] = colors[idx]
    return out


def build_eps_prob_bins(
    vmin: Optional[float] = None,
    vmax: Optional[float] = None,
) -> List[Tuple[float, float, int, int, int, int]]:
    """Erstellt die diskreten Wahrscheinlichkeits-Bins (Standard 1–100 %, < 1 % transparent)."""
    if vmin is None and vmax is None:
        return list(EPS_PROB_BINS)
    lo_lim = 1.0 if vmin is None or not math.isfinite(vmin) else max(0.0, min(99.0, float(vmin)))
    hi_lim = 100.0 if vmax is None or not math.isfinite(vmax) else max(lo_lim + 1.0, min(100.0, float(vmax)))
    step = (hi_lim - lo_lim) / len(EPS_PROB_BINS)
    return [
        (round(lo_lim + i * step, 2), round(lo_lim + (i + 1) * step, 2), b[2], b[3], b[4], b[5])
        for i, b in enumerate(EPS_PROB_BINS)
    ]


def build_dh_snow_bins(
    vmin: Optional[float] = None,
    vmax: Optional[float] = None,
) -> List[Tuple[float, float, int, int, int, int]]:
    """Erstellt die diskreten Schneehöhenänderungs-Bins, optional skaliert um 0."""
    if vmin is None and vmax is None:
        return list(DH_SNOW_BINS)
    lo_lim = -30.0 if vmin is None or not math.isfinite(vmin) else float(vmin)
    hi_lim = 80.0 if vmax is None or not math.isfinite(vmax) else float(vmax)
    if hi_lim <= lo_lim:
        hi_lim = lo_lim + 1.0
    if lo_lim < 0.0 < hi_lim:
        neg = [b for b in DH_SNOW_BINS if b[1] <= 0.0]
        neu = [b for b in DH_SNOW_BINS if b[0] < 0.0 < b[1]]
        pos = [b for b in DH_SNOW_BINS if b[0] >= 0.0]
        old_neg_min = neg[0][0]
        old_pos_max = pos[-2][1] if pos[-1][1] >= 9000 else pos[-1][1]
        out: List[Tuple[float, float, int, int, int, int]] = []
        for blo, bhi, r, g, bl, a in neg:
            out.append((round((blo / old_neg_min) * lo_lim, 2), round((bhi / old_neg_min) * lo_lim, 2), r, g, bl, a))
        neg_end = out[-1][1] if out else round(-0.5, 2)
        pos_scale = hi_lim / old_pos_max
        pos_start = round(max(0.1, pos[0][0] * pos_scale), 2)
        if neu:
            out.append((neg_end, pos_start, neu[0][2], neu[0][3], neu[0][4], neu[0][5]))
        for idx, (blo, bhi, r, g, bl, a) in enumerate(pos):
            nlo = pos_start if idx == 0 else round(blo * pos_scale, 2)
            nhi = 9999.0 if (bhi >= 9000 and vmax is None) else round(min(hi_lim, bhi * pos_scale) if bhi < 9000 else hi_lim, 2)
            if bhi >= 9000 and vmax is not None:
                continue
            if nhi > nlo:
                out.append((nlo, nhi, r, g, bl, a))
        return out
    selected = [b for b in DH_SNOW_BINS if b[1] > lo_lim and b[0] < hi_lim]
    if len(selected) >= 4:
        return selected
    return list(DH_SNOW_BINS)


def build_bin_tick_positions(
    bins: Sequence[Tuple[float, float, int, int, int, int]],
) -> List[Dict[str, Any]]:
    """Berechnet exakte prozentuale Positionen aller Bin-Kanten für die HTML-Legende."""
    n = len(bins)
    if n == 0:
        return []
    pos: List[Dict[str, Any]] = []
    for i, b in enumerate(bins):
        pos.append({
            "pct": round(i / n * 100.0, 3),
            "label": str(_fmt_tick_num(b[0])),
        })
    if bins[-1][1] < 9000:
        pos.append({
            "pct": 100.0,
            "label": str(_fmt_tick_num(bins[-1][1])),
        })
    return pos


def build_height_bins(
    base_bins: Sequence[Tuple[float, float, int, int, int, int]],
    vmin: Optional[float] = None,
    vmax: Optional[float] = None,
) -> List[Tuple[float, float, int, int, int, int]]:
    """Erstellt diskrete Höhen-Bins (SNOWLMT/HZEROCL), optional angepasst auf [vmin, vmax]."""
    if vmin is None and vmax is None:
        return list(base_bins)
    default_lo = float(base_bins[0][0])
    default_hi = float(base_bins[-2][1]) if base_bins[-1][1] >= 9000 else float(base_bins[-1][1])
    lo_lim = default_lo if vmin is None or not math.isfinite(vmin) else max(0.0, float(vmin))
    hi_lim = default_hi if vmax is None or not math.isfinite(vmax) else float(vmax)
    if hi_lim <= lo_lim:
        hi_lim = lo_lim + 100.0
    n = len(base_bins)
    step = (hi_lim - lo_lim) / n
    out: List[Tuple[float, float, int, int, int, int]] = []
    for i, b in enumerate(base_bins):
        nlo = round(lo_lim + i * step, 0)
        nhi = 9999.0 if (i == n - 1 and vmax is None) else round(lo_lim + (i + 1) * step, 0)
        out.append((nlo, nhi, b[2], b[3], b[4], b[5]))
    return out


def build_sun_bins(
    base_bins: Sequence[Tuple[float, float, int, int, int, int]],
    vmin: Optional[float] = None,
    vmax: Optional[float] = None,
) -> List[Tuple[float, float, int, int, int, int]]:
    """Erstellt diskrete Sonnenscheindauer-Bins in Stunden, optional angepasst auf [vmin, vmax]."""
    if vmin is None and vmax is None:
        return list(base_bins)
    default_lo = float(base_bins[0][0])
    default_hi = float(base_bins[-1][1])
    lo_lim = default_lo if vmin is None or not math.isfinite(vmin) else max(0.0, float(vmin))
    hi_lim = default_hi if vmax is None or not math.isfinite(vmax) else max(lo_lim + 0.5, float(vmax))
    n = len(base_bins)
    step = (hi_lim - lo_lim) / n
    return [
        (round(lo_lim + i * step, 2), round(lo_lim + (i + 1) * step, 2), b[2], b[3], b[4], b[5])
        for i, b in enumerate(base_bins)
    ]


def build_gust_bins(
    vmin: Optional[float] = None,
    vmax: Optional[float] = None,
) -> List[Tuple[float, float, int, int, int, int]]:
    """Erstellt diskrete 6h-Windböen-Bins in km/h, optional angepasst auf [vmin, vmax]."""
    if vmin is None and vmax is None:
        return list(GUST_BINS)
    default_lo = float(GUST_BINS[0][0])
    default_hi = float(GUST_BINS[-2][1])
    lo_lim = default_lo if vmin is None or not math.isfinite(vmin) else max(0.0, float(vmin))
    hi_lim = default_hi if vmax is None or not math.isfinite(vmax) else float(vmax)
    if hi_lim <= lo_lim:
        hi_lim = lo_lim + 10.0
    n = len(GUST_BINS)
    step = (hi_lim - lo_lim) / n
    out: List[Tuple[float, float, int, int, int, int]] = []
    for i, b in enumerate(GUST_BINS):
        nlo = round(lo_lim + i * step, 1)
        nhi = 9999.0 if (i == n - 1 and vmax is None) else round(lo_lim + (i + 1) * step, 1)
        out.append((nlo, nhi, b[2], b[3], b[4], b[5]))
    return out


def build_prec_meteo_bins(
    vmin: Optional[float] = None,
    vmax: Optional[float] = None,
    param: str = "tot_prec",
) -> List[Tuple[float, float, int, int, int, int]]:
    """Erstellt die diskreten Niederschlags-Bins (zeitraumabhängig nach `param`), optional gefiltert/skaliert auf [vmin, vmax]."""
    base_bins = PREC_METEO_BINS_BY_PARAM.get(param, PREC_METEO_BINS)
    if vmin is None and vmax is None:
        return list(base_bins)
    default_lo = float(base_bins[0][0])
    default_hi = float(base_bins[-1][0]) if base_bins[-1][1] >= 9000 else float(base_bins[-1][1])
    lo_lim = default_lo if vmin is None or not math.isfinite(vmin) else max(0.0, float(vmin))
    hi_lim = default_hi if vmax is None or not math.isfinite(vmax) else float(vmax)
    if hi_lim <= lo_lim:
        hi_lim = lo_lim + 1.0

    selected = [b for b in base_bins if b[1] > lo_lim and b[0] < hi_lim]
    if len(selected) >= 4 and hi_lim >= 5.0:
        clipped: List[Tuple[float, float, int, int, int, int]] = []
        for idx, (blo, bhi, r, g, bl, a) in enumerate(selected):
            nlo = max(blo, lo_lim) if idx == 0 else blo
            nhi = min(bhi, hi_lim) if idx == len(selected) - 1 else bhi
            if nhi > nlo:
                clipped.append((round(nlo, 2), round(nhi, 2), r, g, bl, a))
        if clipped:
            return clipped

    # Bei sehr kleinem Bereich (z. B. 0..3 mm) gleichmäßig über die ersten kräftigen Farben verteilen
    palette_slice = base_bins[:16]
    step = (hi_lim - lo_lim) / len(palette_slice)
    return [
        (round(lo_lim + i * step, 2), round(lo_lim + (i + 1) * step, 2), b[2], b[3], b[4], b[5])
        for i, b in enumerate(palette_slice)
    ]


def build_step_bins(
    stops: Sequence[Tuple[float, int, int, int, int]],
    step: float,
    vmin: float,
    vmax: float,
) -> List[Tuple[float, float, int, int, int, int]]:
    """Erstellt diskrete Farbbänder der Breite `step` (z. B. 1 °C oder 2 °C)."""
    xs = np.array([s[0] for s in stops], dtype=np.float32)
    rs = np.array([s[1] for s in stops], dtype=np.float32)
    gs = np.array([s[2] for s in stops], dtype=np.float32)
    bs = np.array([s[3] for s in stops], dtype=np.float32)
    al = np.array([s[4] for s in stops], dtype=np.float32)

    start = math.floor(vmin / step) * step
    end = math.ceil(vmax / step) * step
    if end <= start:
        end = start + step

    bins: List[Tuple[float, float, int, int, int, int]] = []
    cur = start
    max_bins = 120
    while cur < end - 1e-6 and len(bins) < max_bins:
        nxt = cur + step
        mid = cur + step * 0.5
        r = int(np.clip(round(float(np.interp(mid, xs, rs))), 0, 255))
        g = int(np.clip(round(float(np.interp(mid, xs, gs))), 0, 255))
        b = int(np.clip(round(float(np.interp(mid, xs, bs))), 0, 255))
        a = int(np.clip(round(float(np.interp(mid, xs, al))), 0, 255))
        bins.append((round(cur, 2), round(nxt, 2), r, g, b, a))
        cur = nxt
    return bins


def _fmt_tick_num(v: float) -> float:
    return int(v) if float(v).is_integer() else round(float(v), 2)


def upscale_rgba_clean(rgba: np.ndarray, scale: int = 2) -> Image.Image:
    """Skaliert RGBA mit Premultiplied-Alpha, um dunkle Ränder an Transparenzkanten zu vermeiden."""
    h, w, _ = rgba.shape
    f = rgba.astype(np.float32)
    alpha = f[:, :, 3:4] / 255.0
    pm = np.concatenate([f[:, :, :3] * alpha, f[:, :, 3:4]], axis=-1)
    img_pm = Image.fromarray(np.clip(pm, 0, 255).astype(np.uint8), mode="RGBA")
    img_up = img_pm.resize((w * scale, h * scale), Image.Resampling.BILINEAR)
    up = np.asarray(img_up, dtype=np.float32)
    a_up = up[:, :, 3:4]
    rgb_up = np.where(a_up > 1.0, up[:, :, :3] * (255.0 / np.maximum(a_up, 1.0)), 0.0)
    out = np.concatenate([np.clip(rgb_up, 0, 255), up[:, :, 3:4]], axis=-1).astype(np.uint8)
    return Image.fromarray(out, mode="RGBA")


def build_legend_payload(
    param: str,
    mode: str,
    threshold: float,
    op: str,
    vmin: Optional[float] = None,
    vmax: Optional[float] = None,
    cutoff: Optional[float] = None,
    palette: str = "default",
    step: Optional[float] = None,
    param_cfg: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Tuple[Dict[str, Any], Optional[float], Optional[List[Tuple[float, float, int, int, int, int]]]]:
    cfg = (param_cfg or PARAM_CONFIG)[param]
    if mode == "eps_prob":
        sym = "≥" if op == "ge" else "≤"
        title = f"Wahrsch. {cfg['label']} {sym} {threshold:g} {cfg['unit']} (%)"
        unit = "%"
    elif mode == "eps_spread":
        title = f"Ensemble-Spread P90−P10 ({cfg['label']}, {cfg['unit']})"
        unit = cfg["unit"]
    else:
        mode_labels = {
            "det": "Hauptlauf",
            "eps_mean": "EPS Mittel",
            "eps_p50": "EPS Median (P50)",
            "eps_p10": "EPS P10",
            "eps_p90": "EPS P90",
        }
        title = f"{cfg['label']} · {mode_labels.get(mode, mode)} ({cfg['unit']})"
        unit = cfg["unit"]

    pal_key = palette if palette in CUSTOM_PALETTES else "default"
    eff_cutoff: Optional[float] = float(cutoff) if (cutoff is not None and math.isfinite(cutoff)) else None

    # Fall 1: Diskrete Niederschlagsskala nach Vorlage (prec_meteo)
    if pal_key == "prec_meteo":
        bins = build_prec_meteo_bins(vmin=vmin, vmax=vmax, param=param)
        ticks = [_fmt_tick_num(b[0]) for b in bins]
        if bins[-1][1] < 9000:
            ticks.append(_fmt_tick_num(bins[-1][1]))
        legend = {
            "title": title,
            "unit": unit,
            "discrete": True,
            "step": None,
            "bins": [
                {
                    "lo": _fmt_tick_num(b[0]),
                    "hi": None if b[1] >= 9000 else _fmt_tick_num(b[1]),
                    "color": f"rgba({b[2]},{b[3]},{b[4]},{round(max(0.22, b[5]/255.0), 2)})",
                }
                for b in bins
            ],
            "stops": [[_fmt_tick_num(b[0]), b[2], b[3], b[4], b[5]] for b in bins],
            "ticks": ticks,
            "tickPositions": build_bin_tick_positions(bins),
            "vmin": _fmt_tick_num(bins[0][0]),
            "vmax": _fmt_tick_num(bins[-1][1] if bins[-1][1] < 9000 else bins[-1][0]),
            "cutoff": eff_cutoff,
            "palette": pal_key,
            "custom": True,
        }
        return legend, eff_cutoff, bins

    # Fall 1b: Diskrete Wahrscheinlichkeitsskala (EPS-Wahrsch., Standard-Palette)
    if mode == "eps_prob" and pal_key == "default":
        bins = build_eps_prob_bins(vmin=vmin, vmax=vmax)
        ticks = [_fmt_tick_num(b[0]) for b in bins] + [_fmt_tick_num(bins[-1][1])]
        legend = {
            "title": title,
            "unit": unit,
            "discrete": True,
            "step": None,
            "bins": [
                {
                    "lo": _fmt_tick_num(b[0]),
                    "hi": _fmt_tick_num(b[1]),
                    "color": f"rgba({b[2]},{b[3]},{b[4]},{round(max(0.28, b[5]/255.0), 2)})",
                }
                for b in bins
            ],
            "stops": [[_fmt_tick_num(b[0]), b[2], b[3], b[4], b[5]] for b in bins],
            "ticks": ticks,
            "tickPositions": build_bin_tick_positions(bins),
            "vmin": _fmt_tick_num(bins[0][0]),
            "vmax": _fmt_tick_num(bins[-1][1]),
            "cutoff": eff_cutoff,
            "palette": pal_key,
            "custom": (vmin is not None or vmax is not None or cutoff is not None),
        }
        return legend, eff_cutoff, bins

    # Fall 1c: Diskrete Schneehöhenänderungs-Skala (Standard-Palette)
    if param == "dh_snow" and mode not in ("eps_prob", "eps_spread") and pal_key == "default":
        bins = build_dh_snow_bins(vmin=vmin, vmax=vmax)
        ticks = [_fmt_tick_num(b[0]) for b in bins]
        if bins[-1][1] < 9000:
            ticks.append(_fmt_tick_num(bins[-1][1]))
        legend = {
            "title": title,
            "unit": unit,
            "discrete": True,
            "step": None,
            "bins": [
                {
                    "lo": _fmt_tick_num(b[0]),
                    "hi": None if b[1] >= 9000 else _fmt_tick_num(b[1]),
                    "color": "#ffffff" if b[5] == 0 else f"rgba({b[2]},{b[3]},{b[4]},{round(max(0.28, b[5]/255.0), 2)})",
                    "neutral": (b[5] == 0),
                }
                for b in bins
            ],
            "stops": [[_fmt_tick_num(b[0]), b[2], b[3], b[4], b[5]] for b in bins],
            "ticks": ticks,
            "tickPositions": build_bin_tick_positions(bins),
            "vmin": _fmt_tick_num(bins[0][0]),
            "vmax": _fmt_tick_num(bins[-1][1] if bins[-1][1] < 9000 else 80),
            "cutoff": eff_cutoff,
            "palette": pal_key,
            "custom": (vmin is not None or vmax is not None or cutoff is not None),
        }
        return legend, eff_cutoff, bins

    # Fall 1d: Diskrete Höhen-Bins für Schneefallgrenze (SNOWLMT) und Nullgradgrenze (HZEROCL)
    if param in ("snowlmt", "hzerocl") and mode == "det" and pal_key == "default" and (step is None or not math.isfinite(step) or step <= 0):
        base_bins = SNOWLMT_BINS if param == "snowlmt" else HZEROCL_BINS
        bins = build_height_bins(base_bins, vmin=vmin, vmax=vmax)
        ticks = [_fmt_tick_num(b[0]) for b in bins]
        if bins[-1][1] < 9000:
            ticks.append(_fmt_tick_num(bins[-1][1]))
        legend = {
            "title": title,
            "unit": unit,
            "discrete": True,
            "step": None,
            "bins": [
                {
                    "lo": _fmt_tick_num(b[0]),
                    "hi": None if b[1] >= 9000 else _fmt_tick_num(b[1]),
                    "color": f"rgba({b[2]},{b[3]},{b[4]},{round(max(0.28, b[5]/255.0), 2)})",
                }
                for b in bins
            ],
            "stops": [[_fmt_tick_num(b[0]), b[2], b[3], b[4], b[5]] for b in bins],
            "ticks": ticks,
            "tickPositions": build_bin_tick_positions(bins),
            "vmin": _fmt_tick_num(bins[0][0]),
            "vmax": _fmt_tick_num(bins[-1][1] if bins[-1][1] < 9000 else base_bins[-2][1]),
            "cutoff": eff_cutoff,
            "palette": pal_key,
            "custom": (vmin is not None or vmax is not None or cutoff is not None),
        }
        if param == "snowlmt":
            legend["ground_chip"] = {
                "label": "≤ Boden (Schnee)",
                "color": f"rgba({SNOWLMT_GROUND_RGBA[0]},{SNOWLMT_GROUND_RGBA[1]},{SNOWLMT_GROUND_RGBA[2]},{round(SNOWLMT_GROUND_RGBA[3]/255.0, 2)})",
            }
        return legend, eff_cutoff, bins

    # Fall 1e: Diskrete 1h-/6h-/24h-Windböen-Bins (Standard-Palette, keine explizite Stufenbreite)
    if param in ("gust1h", "gust6h", "gust24h") and mode not in ("eps_prob", "eps_spread") and pal_key == "default" and (step is None or not math.isfinite(step) or step <= 0):
        bins = build_gust_bins(vmin=vmin, vmax=vmax)
        ticks = [_fmt_tick_num(b[0]) for b in bins]
        if bins[-1][1] < 9000:
            ticks.append(_fmt_tick_num(bins[-1][1]))
        legend = {
            "title": title,
            "unit": unit,
            "discrete": True,
            "step": None,
            "bins": [
                {
                    "lo": _fmt_tick_num(b[0]),
                    "hi": None if b[1] >= 9000 else _fmt_tick_num(b[1]),
                    "color": f"rgba({b[2]},{b[3]},{b[4]},{round(max(0.28, b[5]/255.0), 2)})",
                }
                for b in bins
            ],
            "stops": [[_fmt_tick_num(b[0]), b[2], b[3], b[4], b[5]] for b in bins],
            "ticks": ticks,
            "tickPositions": build_bin_tick_positions(bins),
            "vmin": _fmt_tick_num(bins[0][0]),
            "vmax": _fmt_tick_num(bins[-1][1] if bins[-1][1] < 9000 else GUST_BINS[-2][1]),
            "cutoff": eff_cutoff,
            "palette": pal_key,
            "custom": (vmin is not None or vmax is not None or cutoff is not None),
        }
        return legend, eff_cutoff, bins

    # Fall 1f: Diskrete Sonnenscheindauer-Bins (1h / 6h / 12h, Standard-Palette)
    if param in ("sun1h", "sun6h", "sun12h") and mode not in ("eps_prob", "eps_spread") and pal_key == "default" and (step is None or not math.isfinite(step) or step <= 0):
        base_bins = SUN1H_BINS if param == "sun1h" else (SUN6H_BINS if param == "sun6h" else SUN12H_BINS)
        bins = build_sun_bins(base_bins, vmin=vmin, vmax=vmax)
        ticks = [_fmt_tick_num(b[0]) for b in bins] + [_fmt_tick_num(bins[-1][1])]
        legend = {
            "title": title,
            "unit": unit,
            "discrete": True,
            "step": None,
            "bins": [
                {
                    "lo": _fmt_tick_num(b[0]),
                    "hi": _fmt_tick_num(b[1]),
                    "color": f"rgba({b[2]},{b[3]},{b[4]},{round(max(0.28, b[5]/255.0), 2)})",
                }
                for b in bins
            ],
            "stops": [[_fmt_tick_num(b[0]), b[2], b[3], b[4], b[5]] for b in bins],
            "ticks": ticks,
            "tickPositions": build_bin_tick_positions(bins),
            "vmin": _fmt_tick_num(bins[0][0]),
            "vmax": _fmt_tick_num(bins[-1][1]),
            "cutoff": eff_cutoff,
            "palette": pal_key,
            "custom": (vmin is not None or vmax is not None or cutoff is not None),
        }
        return legend, eff_cutoff, bins

    # Kontinuierliche Basis-Stops bestimmen
    stops, ticks, eff_cutoff = resolve_stops(
        param=param,
        mode=mode,
        vmin=vmin,
        vmax=vmax,
        cutoff=cutoff,
        palette=pal_key,
    )

    # Fall 2: Diskrete Stufen (z. B. 1 °C / 2 °C für Temperatur)
    eff_step = float(step) if (step is not None and math.isfinite(step) and step > 0) else None
    if eff_step is not None and mode not in ("eps_prob", "eps_spread"):
        s_min = float(stops[0][0])
        s_max = float(stops[-1][0])
        # Bei sehr großem Standardbereich auf sinnvolle Mitteleuropaspanne begrenzen, falls kein vmin/vmax gesetzt ist
        if param in ("t2m", "tmax24h", "tmin24h") and vmin is None and vmax is None:
            s_min, s_max = -16.0, 20.0 if eff_step <= 1.0 else 28.0
        bins = build_step_bins(stops, eff_step, s_min, s_max)
        if bins:
            b_lo = bins[0][0]
            b_hi = bins[-1][1]
            # Lesbare Tick-Abstände
            if len(bins) <= 14:
                step_ticks = [_fmt_tick_num(b[0]) for b in bins] + [_fmt_tick_num(b_hi)]
            else:
                stride = 2 if len(bins) <= 24 else 4
                step_ticks = [_fmt_tick_num(bins[i][0]) for i in range(0, len(bins), stride)]
                if step_ticks[-1] != _fmt_tick_num(b_hi):
                    step_ticks.append(_fmt_tick_num(b_hi))
            title_step = f"{title} · {int(eff_step) if eff_step.is_integer() else eff_step} {unit}-Stufen"
            legend = {
                "title": title_step,
                "unit": unit,
                "discrete": True,
                "step": eff_step,
                "bins": [
                    {
                        "lo": _fmt_tick_num(b[0]),
                        "hi": _fmt_tick_num(b[1]),
                        "color": f"rgba({b[2]},{b[3]},{b[4]},{round(max(0.22, b[5]/255.0), 2)})",
                    }
                    for b in bins
                ],
                "stops": [[round(float(s[0]), 2), s[1], s[2], s[3], s[4]] for s in stops],
                "ticks": step_ticks,
                "tickPositions": build_bin_tick_positions(bins),
                "vmin": _fmt_tick_num(b_lo),
                "vmax": _fmt_tick_num(b_hi),
                "cutoff": eff_cutoff,
                "palette": pal_key,
                "custom": (vmin is not None or vmax is not None or cutoff is not None or pal_key != "default"),
            }
            return legend, eff_cutoff, bins

    legend = {
        "title": title,
        "unit": unit,
        "discrete": False,
        "step": None,
        "bins": None,
        "stops": [[round(float(s[0]), 2), s[1], s[2], s[3], s[4]] for s in stops],
        "ticks": ticks,
        "vmin": round(float(stops[0][0]), 2),
        "vmax": round(float(stops[-1][0]), 2),
        "cutoff": eff_cutoff,
        "palette": pal_key,
        "custom": (vmin is not None or vmax is not None or cutoff is not None or pal_key != "default"),
    }
    return legend, eff_cutoff, None


def format_run_short(run_id: str) -> str:
    try:
        dt_r = parse_run_dt(run_id)
        return f"{dt_r.strftime('%d.%m. %H')}Z"
    except Exception:
        return f"{run_id}Z"


def compute_ref_hour(run_id: str, ref_run_id: str, hour: int, max_hour: int) -> Tuple[Optional[int], int]:
    """Berechnet die Vorhersagestunde im Vergleichslauf `ref_run_id` für denselben Zielzeitpunkt (valid_utc)."""
    delta_h = int(round((parse_run_dt(run_id) - parse_run_dt(ref_run_id)).total_seconds() / 3600.0))
    ref_hour = int(hour) + delta_h
    if 0 <= ref_hour <= int(max_hour):
        return ref_hour, delta_h
    return None, delta_h


def compute_merge_overlap(
    base_run_id: str,
    merge_run_ids: Sequence[str],
    max_hour_fn: Callable[[str], int],
) -> Tuple[List[str], dt.datetime, int, int]:
    """Berechnet den gemeinsamen Überlappungszeitraum [overlap_min_h, overlap_max_h] relativ zu `base_run_id`."""
    all_runs: List[str] = [base_run_id]
    for r in merge_run_ids:
        rs = str(r or "").strip()
        if rs and rs not in all_runs and len(all_runs) < 5:
            all_runs.append(rs)
    base_dt = parse_run_dt(base_run_id)
    common_start_dt = max(parse_run_dt(r) for r in all_runs)
    common_end_dt = min(parse_run_dt(r) + dt.timedelta(hours=int(max_hour_fn(r))) for r in all_runs)
    overlap_min_h = max(0, int(round((common_start_dt - base_dt).total_seconds() / 3600.0)))
    overlap_max_h = int(round((common_end_dt - base_dt).total_seconds() / 3600.0))
    return all_runs, common_start_dt, overlap_min_h, overlap_max_h


def _diff_default_range(param: str, mode: str) -> Tuple[float, float, str, str]:
    """Gibt (sym_limit, default_cutoff, palette_kind, unit_override) für Lauf-Differenzen zurück."""
    if mode == "eps_prob":
        return 80.0, 3.0, "prob", "%-Pkt."
    if mode == "eps_spread":
        if param in ("t2m", "tmax24h", "tmin24h"):
            return 6.0, 0.2, "spread", ""
        if param in ("tot_prec", "prec24h", "prec48h", "snow48h"):
            return 15.0, 0.3, "spread", ""
        if param in ("prec1h", "prec3h", "prec6h", "prec12h", "snow_prec", "snow3h", "snow6h", "snow12h", "snow24h"):
            return 10.0, 0.2, "spread", ""
        if param in ("h_snow", "dh_snow"):
            return 10.0, 0.2, "spread", ""
        if param in ("gust1h", "gust6h", "gust24h", "gust"):
            return 25.0, 1.0, "spread", ""
        if param == "wind10m":
            return 18.0, 0.8, "spread", ""
        if param == "clct":
            return 50.0, 2.5, "spread", ""
        if param == "sun1h":
            return 0.6, 0.05, "spread", ""
        return 4.0, 0.15, "spread", ""
    if param in ("t2m", "tmax24h", "tmin24h"):
        return 8.0, 0.25, "temp", ""
    if param in ("tot_prec", "prec24h", "prec48h", "snow48h"):
        return 20.0, 0.3, "precip", ""
    if param in ("prec3h", "prec6h", "prec12h", "snow_prec", "snow6h", "snow12h", "snow24h", "frz_rain"):
        return 10.0, 0.25, "precip", ""
    if param in ("prec1h", "snow3h"):
        return 5.0, 0.15, "precip", ""
    if param in ("h_snow", "dh_snow"):
        return 15.0, 0.3, "snow", ""
    if param in ("snowlmt", "hzerocl"):
        return 800.0, 30.0, "temp", ""
    if param in ("gust1h", "gust6h", "gust24h", "gust"):
        return 30.0, 1.5, "gust", ""
    if param == "wind10m":
        return 22.0, 1.0, "gust", ""
    if param == "pmsl":
        return 12.0, 0.5, "temp", ""
    if param == "clct":
        return 60.0, 3.0, "cloud", ""
    if param == "sun1h":
        return 1.0, 0.05, "sun", ""
    if param == "sun6h":
        return 4.0, 0.2, "sun", ""
    if param == "sun12h":
        return 6.0, 0.25, "sun", ""
    if param == "sun24h":
        return 8.0, 0.25, "sun", ""
    return 10.0, 0.25, "temp", ""


def _diff_stops_for_kind(
    kind: str,
    lo: float,
    hi: float,
    palette: str = "default",
) -> List[Tuple[float, int, int, int, int]]:
    """Erstellt eine divergierende Farbskala über [lo, hi] (bei lo < 0 < hi bleibt 0 exakt neutral)."""
    if palette and palette != "default" and palette in CUSTOM_PALETTES:
        base_stops = CUSTOM_PALETTES[palette]["stops"]
        n = max(1, len(base_stops) - 1)
        return [
            (round(lo + (i / n) * (hi - lo), 4), s[1], s[2], s[3], s[4])
            for i, s in enumerate(base_stops)
        ]
    if kind in ("precip", "snow"):
        # Negativ = trockener/weniger (Braun/Amber), 0 = neutral, Positiv = nasser/mehr (Türkis/Blau/Violett)
        anchors = [
            (-1.00, 113, 45, 18, 240),
            (-0.62, 180, 83, 9, 228),
            (-0.28, 245, 158, 11, 200),
            (-0.08, 254, 243, 199, 130),
            (0.00, 255, 255, 255, 0),
            (0.08, 204, 251, 241, 130),
            (0.28, 20, 184, 166, 205),
            (0.62, 37, 99, 235, 230),
            (1.00, 109, 40, 217, 242),
        ]
    elif kind == "gust":
        # Negativ = schwächer (Blau/Türkis), Positiv = stärker (Orange/Rot/Magenta)
        anchors = [
            (-1.00, 12, 74, 110, 240),
            (-0.62, 2, 132, 199, 226),
            (-0.28, 56, 189, 248, 198),
            (-0.08, 224, 242, 254, 125),
            (0.00, 255, 255, 255, 0),
            (0.08, 254, 243, 199, 125),
            (0.28, 249, 115, 22, 208),
            (0.62, 220, 38, 38, 232),
            (1.00, 134, 25, 143, 244),
        ]
    elif kind == "spread":
        # Negativ = sicherer/kleinerer Spread (Grün), Positiv = unsicherer/größerer Spread (Rot)
        anchors = [
            (-1.00, 6, 95, 70, 240),
            (-0.60, 16, 185, 129, 224),
            (-0.25, 110, 231, 183, 190),
            (-0.08, 209, 250, 229, 120),
            (0.00, 255, 255, 255, 0),
            (0.08, 254, 226, 226, 120),
            (0.25, 249, 115, 22, 202),
            (0.60, 220, 38, 38, 230),
            (1.00, 127, 29, 29, 242),
        ]
    elif kind == "cloud":
        # Negativ = sonniger/weniger Wolken (Gold), Positiv = bewölkter (Schieferblau)
        anchors = [
            (-1.00, 180, 83, 9, 238),
            (-0.60, 245, 158, 11, 220),
            (-0.25, 253, 224, 71, 192),
            (-0.08, 254, 249, 195, 120),
            (0.00, 255, 255, 255, 0),
            (0.08, 226, 232, 240, 120),
            (0.25, 148, 163, 184, 196),
            (0.60, 71, 85, 105, 226),
            (1.00, 30, 41, 59, 242),
        ]
    elif kind == "sun":
        # Negativ = weniger Sonne (Blaugrau), Positiv = mehr Sonne (Gold/Orange)
        anchors = [
            (-1.00, 30, 58, 138, 240),
            (-0.60, 59, 130, 246, 222),
            (-0.25, 147, 197, 253, 192),
            (-0.08, 219, 234, 254, 120),
            (0.00, 255, 255, 255, 0),
            (0.08, 254, 249, 195, 120),
            (0.25, 250, 204, 21, 202),
            (0.60, 245, 158, 11, 228),
            (1.00, 194, 65, 12, 242),
        ]
    else:
        # temp / prob: Blau (negativ) -> Neutral -> Orange/Rot (positiv)
        anchors = [
            (-1.00, 29, 78, 216, 242),
            (-0.65, 37, 99, 235, 228),
            (-0.32, 56, 189, 248, 202),
            (-0.08, 224, 242, 254, 125),
            (0.00, 255, 255, 255, 0),
            (0.08, 254, 226, 226, 125),
            (0.32, 251, 146, 60, 205),
            (0.65, 220, 38, 38, 232),
            (1.00, 127, 29, 29, 244),
        ]
    if lo < 0.0 < hi:
        out: List[Tuple[float, int, int, int, int]] = []
        for frac, r, g, b, a in anchors:
            val = (lo * (-frac)) if frac < 0.0 else (hi * frac if frac > 0.0 else 0.0)
            out.append((round(val, 4), r, g, b, a))
        return out
    return [(round(lo + ((frac + 1.0) * 0.5) * (hi - lo), 4), r, g, b, a) for frac, r, g, b, a in anchors]


def build_diff_legend_payload(
    param: str,
    label: str,
    unit: str,
    mode: str,
    threshold: float,
    op: str,
    run_id: str,
    ref_run_id: str,
    delta_h: int,
    vmin: Optional[float] = None,
    vmax: Optional[float] = None,
    cutoff: Optional[float] = None,
    palette: str = "default",
    aligned_from_base: bool = False,
) -> Tuple[Dict[str, Any], float, List[Tuple[float, int, int, int, int]]]:
    def_lim, def_cut, kind, unit_ovr = _diff_default_range(param, mode)
    eff_unit = unit_ovr or unit
    has_min = vmin is not None and math.isfinite(vmin)
    has_max = vmax is not None and math.isfinite(vmax)
    if has_min and has_max and float(vmax) > float(vmin):
        lo, hi = float(vmin), float(vmax)
    elif has_max and abs(float(vmax)) > 1e-6:
        lim = abs(float(vmax))
        lo, hi = -lim, lim
    elif has_min and abs(float(vmin)) > 1e-6:
        lim = abs(float(vmin))
        lo, hi = -lim, lim
    else:
        lo, hi = -def_lim, def_lim
    pal_key = palette if (palette in CUSTOM_PALETTES) else "default"
    eff_cut = float(cutoff) if (cutoff is not None and math.isfinite(cutoff) and float(cutoff) >= 0) else def_cut
    stops = _diff_stops_for_kind(kind, lo, hi, palette=pal_key)

    r_a = format_run_short(run_id)
    r_b = format_run_short(ref_run_id)
    mode_labels = {
        "det": "Hauptlauf",
        "eps_mean": "EPS Mittel",
        "eps_p50": "EPS Median (P50)",
        "eps_p10": "EPS P10",
        "eps_p90": "EPS P90",
        "eps_spread": "EPS Spread",
    }
    if mode == "eps_prob":
        sym = "≥" if op == "ge" else "≤"
        base_title = f"Δ Wahrsch. {label} {sym} {threshold:g} {unit}"
    else:
        base_title = f"Δ {label} · {mode_labels.get(mode, mode)}"
    align_note = f", ab {r_a}" if aligned_from_base else ""
    title = f"{base_title} ({r_a} − {r_b}{align_note}, {eff_unit})"

    if lo < 0.0 < hi and abs(lo + hi) < 1e-6:
        ticks = [_fmt_tick_num(f * hi) for f in (-1.0, -0.5, 0.0, 0.5, 1.0)]
    else:
        ticks = [_fmt_tick_num(lo + f * (hi - lo)) for f in (0.0, 0.25, 0.5, 0.75, 1.0)]
    legend = {
        "title": title,
        "unit": eff_unit,
        "discrete": False,
        "step": None,
        "bins": None,
        "stops": [[round(float(s[0]), 4), s[1], s[2], s[3], s[4]] for s in stops],
        "ticks": ticks,
        "vmin": _fmt_tick_num(lo),
        "vmax": _fmt_tick_num(hi),
        "cutoff": _fmt_tick_num(eff_cut),
        "palette": pal_key,
        "custom": (has_min or has_max or cutoff is not None or pal_key != "default"),
        "diff": True,
        "run_id": run_id,
        "ref_run_id": ref_run_id,
        "delta_h": delta_h,
    }
    return legend, eff_cut, stops


def diff_contour_levels(param: str, mode: str, lim: float) -> Tuple[List[float], List[float]]:
    """Gibt (negative_levels, positive_levels) für Differenz-Isolinien zurück."""
    if mode == "eps_prob":
        pos = [20.0, 40.0, 60.0, 80.0]
    elif param in ("t2m", "tmax24h", "tmin24h"):
        pos = [1.0, 2.0, 4.0, 6.0, 8.0, 10.0] if lim <= 10.0 else [2.0, 4.0, 6.0, 10.0, 15.0]
    elif param in ("snowlmt", "hzerocl"):
        pos = [200.0, 400.0, 600.0, 800.0, 1200.0]
    elif param in ("gust1h", "gust6h", "gust24h", "gust"):
        pos = [10.0, 20.0, 30.0, 40.0]
    elif param == "wind10m":
        pos = [5.0, 10.0, 20.0, 30.0]
    elif param == "pmsl":
        pos = [2.0, 4.0, 8.0, 12.0]
    elif param == "clct":
        pos = [20.0, 40.0, 60.0]
    elif param == "sun1h":
        pos = [0.2, 0.4, 0.6, 0.8]
    elif param in ("sun6h", "sun12h", "sun24h"):
        pos = [1.0, 2.0, 4.0, 6.0]
    else:
        pos = [2.0, 5.0, 10.0, 20.0, 40.0]
    neg = [-x for x in reversed(pos)]
    return neg, pos


def compute_nanmean_fields(fields: Sequence[np.ndarray]) -> np.ndarray:
    """Berechnet das elementweise NaN-sichere Mittel über 1..N 2D-Felder gleicher Form."""
    if not fields:
        raise ValueError("Keine Felder für das Lauf-Mittel vorhanden.")
    if len(fields) == 1:
        return fields[0].astype(np.float32, copy=False)
    sum_arr = np.zeros_like(fields[0], dtype=np.float64)
    cnt_arr = np.zeros_like(fields[0], dtype=np.int32)
    for f in fields:
        fin = np.isfinite(f)
        sum_arr = np.where(fin, sum_arr + f, sum_arr)
        cnt_arr += fin.astype(np.int32)
    return np.where(cnt_arr > 0, sum_arr / np.maximum(cnt_arr, 1), np.nan).astype(np.float32)


def _format_run_list_compact(run_ids: Sequence[str]) -> str:
    """Formatiert Läufe kompakt, z. B. '29.12. 12Z, 06Z, 00Z' (Datum nur bei Wechsel)."""
    parts: List[str] = []
    prev_day = ""
    for rid in run_ids:
        try:
            d = parse_run_dt(rid)
            day = d.strftime("%d.%m.")
            hr = f"{d.strftime('%H')}Z"
            if day == prev_day:
                parts.append(hr)
            else:
                parts.append(f"{day} {hr}")
                prev_day = day
        except Exception:
            parts.append(format_run_short(rid))
    return ", ".join(parts)


def annotate_mean_legend(
    legend: Dict[str, Any],
    label: str,
    unit: str,
    mode: str,
    threshold: float,
    op: str,
    used_runs: Sequence[str],
    skipped_runs: Sequence[str],
    aligned_from_run: Optional[str] = None,
) -> Dict[str, Any]:
    """Reichert eine Standard-Legende um Lauf-Mittel-Titel und Metadaten an."""
    total_n = len(used_runs) + len(skipped_runs)
    used_n = len(used_runs)
    cnt_txt = f"{used_n}×" if not skipped_runs else f"{used_n}/{total_n}×"
    runs_txt = _format_run_list_compact(used_runs)
    align_note = ""
    if aligned_from_run:
        try:
            ad = parse_run_dt(aligned_from_run)
            align_note = f", ab {ad.strftime('%H')}Z"
        except Exception:
            align_note = f", ab {format_run_short(aligned_from_run)}"

    mode_labels = {
        "det": "Hauptlauf",
        "aicon": "AICON",
        "eps_mean": "EPS Mittel",
        "eps_p50": "EPS Median",
        "eps_p10": "EPS P10",
        "eps_p90": "EPS P90",
        "eps_spread": "EPS Spread",
    }
    if mode == "eps_prob":
        sym = "≥" if op == "ge" else "≤"
        m_txt = f"Wahrsch. {sym} {threshold:g} {unit}"
        eff_unit = "%"
    else:
        m_txt = mode_labels.get(mode, mode)
        eff_unit = unit

    legend["title"] = f"{label} · Lauf-Mittel ({cnt_txt} {m_txt}: {runs_txt}{align_note}) ({eff_unit})"
    legend["multi_mean"] = True
    legend["used_runs"] = list(used_runs)
    legend["skipped_runs"] = list(skipped_runs)
    legend["total_runs"] = total_n
    legend["aligned_from"] = aligned_from_run
    return legend


def annotate_merged_legend(
    legend: Dict[str, Any],
    label: str,
    unit: str,
    mode: str,
    threshold: float,
    op: str,
    used_runs: Sequence[str],
    det_count: int,
    eps_member_count: int,
    overlap_min_h: int,
    overlap_max_h: int,
    aligned_from_run: Optional[str] = None,
) -> Dict[str, Any]:
    """Reichert eine Standard-Legende um Kombi-Lauf-Titel und Überlappungs-Metadaten an."""
    runs_txt = " + ".join(format_run_short(r) for r in used_runs)
    align_note = ""
    if aligned_from_run:
        try:
            ad = parse_run_dt(aligned_from_run)
            align_note = f", ab {ad.strftime('%H')}Z"
        except Exception:
            align_note = f", ab {format_run_short(aligned_from_run)}"

    mode_labels = {
        "det": f"{det_count} Hauptläufe",
        "aicon": f"{det_count} Hauptläufe",
        "eps_mean": f"{det_count} Läufe · {eps_member_count} EPS-Member · Mittel",
        "eps_p50": f"{det_count} Läufe · {eps_member_count} EPS-Member · Median",
        "eps_p10": f"{det_count} Läufe · {eps_member_count} EPS-Member · P10",
        "eps_p90": f"{det_count} Läufe · {eps_member_count} EPS-Member · P90",
        "eps_spread": f"{det_count} Läufe · {eps_member_count} EPS-Member · Spread",
    }
    if mode == "eps_prob":
        sym = "≥" if op == "ge" else "≤"
        m_txt = f"{det_count} Läufe · {eps_member_count} EPS-Member · Wahrsch. {sym} {threshold:g} {unit}"
        eff_unit = "%"
    else:
        m_txt = mode_labels.get(mode, mode)
        eff_unit = unit

    legend["title"] = f"{label} · Kombi-Lauf ({runs_txt} · {m_txt}{align_note} · +{overlap_min_h}..+{overlap_max_h}h) ({eff_unit})"
    legend["merged_runs"] = True
    legend["used_runs"] = list(used_runs)
    legend["det_count"] = int(det_count)
    legend["eps_member_count"] = int(eps_member_count)
    legend["overlap_min_h"] = int(overlap_min_h)
    legend["overlap_max_h"] = int(overlap_max_h)
    legend["aligned_from"] = aligned_from_run
    return legend


def compute_run_compare_mean_series(
    runs_payload: Sequence[Dict[str, Any]],
    n_steps: int,
    digits: int = 2,
) -> Dict[str, Any]:
    """Berechnet das zeitlich abgeglichene Lauf-Mittel über alle Läufe einer point-compare-Antwort."""
    keys = ("det", "eps_mean", "eps_p50", "eps_p10", "eps_p90", "eps_spread", "eps_prob")
    out: Dict[str, Any] = {
        "label": f"⌀ Lauf-Mittel ({len(runs_payload)} Läufe)",
        "run_count": len(runs_payload),
        "counts_det": [],
        "counts_eps": [],
    }
    for k in keys:
        out[k] = []
    for i in range(n_steps):
        c_det = 0
        c_eps = 0
        for k in keys:
            vals = []
            for r in runs_payload:
                arr = r.get(k)
                if isinstance(arr, list) and i < len(arr) and arr[i] is not None:
                    fv = float(arr[i])
                    if math.isfinite(fv):
                        vals.append(fv)
            if k == "det":
                c_det = len(vals)
            elif k == "eps_mean":
                c_eps = len(vals)
            if vals:
                d = 1 if k == "eps_prob" else digits
                out[k].append(round(sum(vals) / len(vals), d))
            else:
                out[k].append(None)
        out["counts_det"].append(c_det)
        out["counts_eps"].append(c_eps)
    return out


def encode_mpl_canvas_png(canvas: FigureCanvasAgg) -> bytes:
    """Schneller RGBA-PNG-Export für Matplotlib-Konturkarten (compress_level=1 statt zlib-6)."""
    canvas.draw()
    rgba = np.asarray(canvas.buffer_rgba())
    buf = io.BytesIO()
    Image.fromarray(rgba, mode="RGBA").save(buf, format="PNG", compress_level=1)
    return buf.getvalue()


def _encode_rgba_bytes_png(rgba: np.ndarray) -> bytes:
    buf = io.BytesIO()
    Image.fromarray(rgba, mode="RGBA").save(buf, format="PNG", compress_level=1)
    return buf.getvalue()


def render_scalar_contours_from_field(
    mpl_lock: threading.Lock,
    field: np.ndarray,
    param: str,
    fx0: float,
    fy0: float,
    fx1: float,
    fy1: float,
    rw: int,
    rh: int,
    sigma: float = 1.4,
    scale: float = 1.0,
) -> bytes:
    """Rendert transparente Isolinien aus einem beliebigen 2D-Skalarfeld (Zoom-Bbox-Zuschnitt + PNG außerhalb mpl_lock)."""
    sc = max(0.5, min(2.5, float(scale)))
    field_f = field.astype(np.float32, copy=False)
    valid = np.isfinite(field_f)
    if not np.any(valid):
        return _EMPTY_PNG_1X1
    if bool(valid.all()):
        sm_full = gaussian_filter(field_f, sigma=sigma)
    else:
        w = gaussian_filter(valid.astype(np.float32), sigma=sigma)
        filled = np.where(valid, field_f, 0.0).astype(np.float32)
        sm_full = np.where(w > 0.5, gaussian_filter(filled, sigma=sigma) / np.maximum(w, 1e-6), np.nan)

    ny, nx = sm_full.shape
    x_lo, x_hi = fx0 * (nx - 1), fx1 * (nx - 1)
    y_lo, y_hi = fy0 * (ny - 1), fy1 * (ny - 1)
    ix0 = max(0, int(math.floor(x_lo)) - 4)
    ix1 = min(nx, int(math.ceil(x_hi)) + 5)
    iy0 = max(0, int(math.floor(y_lo)) - 4)
    iy1 = min(ny, int(math.ceil(y_hi)) + 5)
    sm = sm_full[iy0:iy1, ix0:ix1]
    if not np.any(np.isfinite(sm)):
        return _EMPTY_PNG_1X1
    fmin = float(np.nanmin(sm))
    fmax = float(np.nanmax(sm))
    xs_sub = np.arange(ix0, ix1, dtype=np.float32)
    ys_sub = np.arange(iy0, iy1, dtype=np.float32)

    rgba_out: Optional[np.ndarray] = None
    with mpl_lock:
        fig = Figure(figsize=(rw / 100.0, rh / 100.0), dpi=100)
        canvas = FigureCanvasAgg(fig)
        ax = fig.add_axes([0, 0, 1, 1])
        ax.set_xlim(x_lo, x_hi)
        ax.set_ylim(y_hi, y_lo)
        ax.axis("off")
        fig.patch.set_alpha(0.0)
        ax.patch.set_alpha(0.0)

        drew_any = False
        if param in ("t2m", "tmax24h", "tmin24h"):
            other = [lv for lv in TEMP_CONTOUR_LEVELS if lv != 0 and fmin < lv < fmax]
            if other:
                cs = ax.contour(xs_sub, ys_sub, sm, levels=other, colors="#111827", linewidths=1.05 * sc, alpha=0.84)
                for txt in ax.clabel(cs, inline=True, inline_spacing=4, fmt="%d°", fontsize=9.0 * sc, colors="#111827"):
                    txt.set_path_effects([pe.withStroke(linewidth=2.4 * sc, foreground="white", alpha=0.92)])
                drew_any = True
            if fmin < 0.0 < fmax:
                cs0 = ax.contour(xs_sub, ys_sub, sm, levels=[0.0], colors="#0f3d7a", linewidths=1.85 * sc, alpha=0.96)
                for txt in ax.clabel(cs0, inline=True, inline_spacing=4, fmt="0°", fontsize=9.6 * sc, colors="#0f3d7a"):
                    txt.set_fontweight("bold")
                    txt.set_path_effects([pe.withStroke(linewidth=2.8 * sc, foreground="white", alpha=0.95)])
                drew_any = True
        elif param in ("snowlmt", "hzerocl"):
            active_lv = [lv for lv in HEIGHT_CONTOUR_LEVELS if fmin < lv < fmax]
            if active_lv:
                lws = [(1.55 if lv in (1000, 2000) else 1.0) * sc for lv in active_lv]
                cs = ax.contour(xs_sub, ys_sub, sm, levels=active_lv, colors="#0f172a", linewidths=lws, alpha=0.86)
                for txt in ax.clabel(cs, inline=True, inline_spacing=4, fmt="%dm", fontsize=8.5 * sc, colors="#0f172a"):
                    txt.set_path_effects([pe.withStroke(linewidth=2.4 * sc, foreground="white", alpha=0.92)])
                drew_any = True
        elif param in ("gust1h", "gust6h", "gust24h", "gust"):
            active_lv = [lv for lv in GUST_CONTOUR_LEVELS if fmin < lv < fmax]
            if active_lv:
                lws = [(1.55 if lv in (75, 105, 120) else 1.0) * sc for lv in active_lv]
                cs = ax.contour(xs_sub, ys_sub, sm, levels=active_lv, colors="#0f172a", linewidths=lws, alpha=0.88)
                for txt in ax.clabel(cs, inline=True, inline_spacing=4, fmt="%d", fontsize=8.5 * sc, colors="#0f172a"):
                    txt.set_path_effects([pe.withStroke(linewidth=2.4 * sc, foreground="white", alpha=0.92)])
                drew_any = True
        elif param == "wind10m":
            active_lv = [lv for lv in [20, 30, 40, 50, 60, 75, 90, 110] if fmin < lv < fmax]
            if active_lv:
                lws = [(1.5 if lv >= 60 else 1.0) * sc for lv in active_lv]
                cs = ax.contour(xs_sub, ys_sub, sm, levels=active_lv, colors="#0f172a", linewidths=lws, alpha=0.86)
                for txt in ax.clabel(cs, inline=True, inline_spacing=4, fmt="%d", fontsize=8.4 * sc, colors="#0f172a"):
                    txt.set_path_effects([pe.withStroke(linewidth=2.4 * sc, foreground="white", alpha=0.92)])
                drew_any = True
        elif param == "pmsl":
            active_lv = [lv for lv in range(950, 1065, 5) if fmin < lv < fmax]
            if active_lv:
                lws = [(1.55 if lv % 20 == 0 else 1.0) * sc for lv in active_lv]
                cs = ax.contour(xs_sub, ys_sub, sm, levels=active_lv, colors="#0f172a", linewidths=lws, alpha=0.86)
                for txt in ax.clabel(cs, inline=True, inline_spacing=4, fmt="%d", fontsize=8.4 * sc, colors="#0f172a"):
                    txt.set_path_effects([pe.withStroke(linewidth=2.4 * sc, foreground="white", alpha=0.92)])
                drew_any = True
        elif param == "sun1h":
            active_lv = [lv for lv in SUN1H_CONTOUR_LEVELS if fmin < lv < fmax]
            if active_lv:
                cs = ax.contour(xs_sub, ys_sub, sm, levels=active_lv, colors="#7c2d12", linewidths=1.05 * sc, alpha=0.86)
                for txt in ax.clabel(cs, inline=True, inline_spacing=4, fmt="%.1fh", fontsize=8.3 * sc, colors="#7c2d12"):
                    txt.set_path_effects([pe.withStroke(linewidth=2.4 * sc, foreground="white", alpha=0.92)])
                drew_any = True
        elif param in ("sun6h", "sun12h", "sun24h"):
            sun_lv = SUN6H_CONTOUR_LEVELS if param == "sun6h" else (SUN12H_CONTOUR_LEVELS if param == "sun12h" else SUN24H_CONTOUR_LEVELS)
            active_lv = [lv for lv in sun_lv if fmin < lv < fmax]
            if active_lv:
                cs = ax.contour(xs_sub, ys_sub, sm, levels=active_lv, colors="#7c2d12", linewidths=1.05 * sc, alpha=0.86)
                for txt in ax.clabel(cs, inline=True, inline_spacing=4, fmt="%dh", fontsize=8.5 * sc, colors="#7c2d12"):
                    txt.set_path_effects([pe.withStroke(linewidth=2.4 * sc, foreground="white", alpha=0.92)])
                drew_any = True
        else:
            prec_lvs = PREC_CONTOUR_LEVELS_BY_PARAM.get(param, PREC_CONTOUR_LEVELS)
            active_lv = [lv for lv in prec_lvs if fmin < lv < fmax]
            if active_lv:
                lws = [(1.55 if lv >= 30 else 1.05) * sc for lv in active_lv]
                cs = ax.contour(xs_sub, ys_sub, sm, levels=active_lv, colors="#0f172a", linewidths=lws, alpha=0.88)
                for txt in ax.clabel(cs, inline=True, inline_spacing=4, fmt="%d", fontsize=8.5 * sc, colors="#0f172a"):
                    txt.set_path_effects([pe.withStroke(linewidth=2.4 * sc, foreground="white", alpha=0.92)])
                drew_any = True

        if not drew_any:
            return _EMPTY_PNG_1X1
        canvas.draw()
        rgba_out = np.asarray(canvas.buffer_rgba()).copy()

    return _encode_rgba_bytes_png(rgba_out)


def _atomic_save_npy(path: pathlib.Path, arr: np.ndarray) -> None:
    tmp = path.parent / f"{path.stem}.{os.getpid()}.{threading.get_ident()}.tmp.npy"
    old_sz = 0
    try:
        old_sz = path.stat().st_size
    except OSError:
        pass
    try:
        np.save(tmp, arr)
        new_sz = tmp.stat().st_size
        os.replace(tmp, path)
        _adjust_cache_size_for_file(path, new_sz - old_sz)
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def _safe_load_npy(path: pathlib.Path) -> Optional[np.ndarray]:
    """Lädt eine .npy-Datei sicher; löscht korrupte Dateien zur Selbstheilung und gibt None zurück."""
    try:
        return np.load(path)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, EOFError):
        try:
            path.unlink(missing_ok=True)
            invalidate_cache_size(path.parent.parent.parent)
        except OSError:
            pass
        return None


def _atomic_save_npz(path: pathlib.Path, arr: np.ndarray) -> None:
    tmp = path.parent / f"{path.stem}.{os.getpid()}.{threading.get_ident()}.tmp.npz"
    old_sz = 0
    try:
        old_sz = path.stat().st_size
    except OSError:
        pass
    try:
        np.savez_compressed(tmp, data=arr)
        new_sz = tmp.stat().st_size
        os.replace(tmp, path)
        _adjust_cache_size_for_file(path, new_sz - old_sz)
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


_ZSTD_TLS = threading.local()


def _get_zstd_compressor() -> Any:
    cctx = getattr(_ZSTD_TLS, "cctx", None)
    if cctx is None:
        cctx = zstd.ZstdCompressor(level=1)
        _ZSTD_TLS.cctx = cctx
    return cctx


def _get_zstd_decompressor() -> Any:
    dctx = getattr(_ZSTD_TLS, "dctx", None)
    if dctx is None:
        dctx = zstd.ZstdDecompressor()
        _ZSTD_TLS.dctx = dctx
    return dctx


def eps_cache_exists(run_dir: pathlib.Path, stem: str, files_set: Optional[set] = None) -> bool:
    if files_set is not None:
        return f"{stem}.f16.zst" in files_set or f"{stem}.npz" in files_set
    return (run_dir / f"{stem}.f16.zst").exists() or (run_dir / f"{stem}.npz").exists()


def save_eps_stack(
    run_dir: pathlib.Path,
    stem: str,
    arr: np.ndarray,
    dtype: Any = np.float16,
) -> pathlib.Path:
    """Speichert einen EPS-Stack komprimiert (Standard: float16+zstd; optional float32 z. B. für PMSL)."""
    arr_out = np.asarray(arr, dtype=dtype)
    if _HAS_ZSTD and zstd is not None:
        target = run_dir / f"{stem}.f16.zst"
        tmp = run_dir / f"{stem}.{os.getpid()}.{threading.get_ident()}.tmp.f16.zst"
        old_sz = 0
        try:
            old_sz = target.stat().st_size
        except OSError:
            pass
        try:
            buf = io.BytesIO()
            np.save(buf, arr_out)
            comp = _get_zstd_compressor().compress(buf.getvalue())
            tmp.write_bytes(comp)
            new_sz = len(comp)
            os.replace(tmp, target)
            _adjust_cache_size_for_file(target, new_sz - old_sz)
            return target
        except Exception:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            raise
    target = run_dir / f"{stem}.npz"
    _atomic_save_npz(target, arr_out)
    return target


def load_eps_stack(run_dir: pathlib.Path, stem: str) -> Optional[np.ndarray]:
    zpath = run_dir / f"{stem}.f16.zst"
    if zpath.exists() and _HAS_ZSTD and zstd is not None:
        try:
            raw = _get_zstd_decompressor().decompress(zpath.read_bytes())
            return np.load(io.BytesIO(raw)).astype(np.float32)
        except FileNotFoundError:
            return None
        except Exception:
            try:
                zpath.unlink(missing_ok=True)
                invalidate_cache_size(run_dir.parent.parent)
            except OSError:
                pass
            return None
    npath = run_dir / f"{stem}.npz"
    if npath.exists():
        try:
            with np.load(npath) as z:
                return z["data"].astype(np.float32)
        except FileNotFoundError:
            return None
        except Exception:
            try:
                npath.unlink(missing_ok=True)
                invalidate_cache_size(run_dir.parent.parent)
            except OSError:
                pass
            return None
    return None


def save_eps_summary(
    run_dir: pathlib.Path,
    stem: str,
    summary: Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray],
    dtype: Any = np.float16,
) -> pathlib.Path:
    """Speichert vorberechnete EPS-Statistiken (mean, p10, p50, p90) kompakt als (4, NY, NX)."""
    arr4 = np.stack([s.astype(dtype, copy=False) for s in summary], axis=0)
    return save_eps_stack(run_dir, f"epssum_{stem}", arr4, dtype=dtype)


def load_eps_summary(
    run_dir: pathlib.Path,
    stem: str,
) -> Optional[Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]]:
    """Lädt vorberechnete EPS-Statistiken direkt als Array-Tupel (~1–3 ms statt Stack-Dekomprimierung)."""
    arr: Optional[np.ndarray] = None
    zpath = run_dir / f"epssum_{stem}.f16.zst"
    if zpath.exists() and _HAS_ZSTD and zstd is not None:
        try:
            raw = _get_zstd_decompressor().decompress(zpath.read_bytes())
            loaded = np.load(io.BytesIO(raw))
            arr = loaded if loaded.dtype == np.float32 else loaded.astype(np.float16, copy=False)
        except FileNotFoundError:
            arr = None
        except Exception:
            try:
                zpath.unlink(missing_ok=True)
            except OSError:
                pass
            arr = None
    if arr is None:
        npath = run_dir / f"epssum_{stem}.npz"
        if npath.exists():
            try:
                with np.load(npath) as z:
                    loaded = z["data"]
                    arr = loaded if loaded.dtype == np.float32 else loaded.astype(np.float16, copy=False)
            except FileNotFoundError:
                arr = None
            except Exception:
                try:
                    npath.unlink(missing_ok=True)
                except OSError:
                    pass
                arr = None
    if arr is None or arr.ndim != 3 or arr.shape[0] != 4:
        return None
    return (arr[0], arr[1], arr[2], arr[3])


def compute_and_save_eps_summary(
    run_dir: pathlib.Path,
    stem: str,
    stack: np.ndarray,
    dtype: Any = np.float16,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Berechnet (mean, p10, p50, p90) via fast_nan_stats und persistiert sie atomar im Run-Cache."""
    mean_a, p10_a, p50_a, p90_a = fast_nan_stats(stack)
    summary = (
        mean_a.astype(dtype),
        p10_a.astype(dtype),
        p50_a.astype(dtype),
        p90_a.astype(dtype),
    )
    try:
        save_eps_summary(run_dir, stem, summary, dtype=dtype)
    except Exception:
        pass
    return summary


_EPS_RAW_TO_DIRECT_PARAM: Dict[str, str] = {
    "T_2M": "t2m",
    "TOT_PREC": "tot_prec",
    "H_SNOW": "h_snow",
    "SNOW_TOT": "snow_prec",
    "CLCT": "clct",
    "VMAX_10M_1H": "gust1h",
    "VMAX_10M_6H": "gust6h",
    "VMAX_10M_6H_FAST": "gust6h_fast",
    "SUN_1H": "sun1h",
}


def _window_sub_hours(hour: int, window_h: int) -> List[int]:
    """Gibt die stündlichen Teilfenster bis `hour` für ein Fenster der Länge `window_h` zurück."""
    h = int(hour)
    if h <= 0:
        return []
    return list(range(max(1, h - int(window_h) + 1), h + 1))


def _gust6h_sub_hours(hour: int, fast: bool = False) -> List[int]:
    """Gibt die stündlichen Teilfenster (1h-VMAX_10M) für das 6h-Maximum bis `hour` zurück.
    Bei `fast=True` (2h-Takt) nur jede 2. Stunde inkl. Endstunde (`h-4, h-2, h`) -> 2× schneller."""
    full = _window_sub_hours(hour, 6)
    if fast and len(full) >= 2:
        return full[::-2][::-1]
    return full


def _gust24h_eps_sub_hours(hour: int) -> List[int]:
    """Gibt die gecachten 6h-EPS-Böenblöcke für volle 24h bis `hour` zurück (inkl. überlappender Randblöcke)."""
    h = int(hour)
    if h <= 0:
        return []
    if h % 6 == 0:
        return [k for k in (h - 18, h - 12, h - 6, h) if k > 0]
    # Bei 03/09/15/21Z (h % 6 == 3): ab h-21 alle 6h-Blöcke + Endstunde, sodass (h-24, h] vollständig abgedeckt ist
    blks = [k for k in range(6, h + 1, 6) if k >= h - 21]
    if h not in blks:
        blks.append(h)
    return blks


def _temp24h_sub_hours(hour: int) -> List[int]:
    """Gibt die 6h-Blöcke (plus ggf. Endstunde) für das 24h-Extrem aus TMAX_2M/TMIN_2M zurück."""
    h = int(hour)
    if h <= 0:
        return []
    blks = [k for k in range(6, h + 1, 6) if k >= h - 18]
    if h % 6 != 0 and h not in blks:
        blks.append(h)
    return blks


def _temp24h_leading_hours(hour: int) -> List[int]:
    """Liefert ggf. fehlende führende Stunden [h-24, first_blk-6) bei 03/09/15/21Z-Läufen."""
    h = int(hour)
    if h <= 6 or h % 6 == 0:
        return []
    blks = _temp24h_sub_hours(h)
    if not blks:
        return []
    first_start = blks[0] - 6
    target_start = max(0, h - 24)
    if first_start > target_start:
        return list(range(target_start, first_start))
    return []


def utc00_hours_for_run(run_id: str, max_hour: int = 48) -> List[int]:
    """Gibt alle Vorhersagestunden > 0 bis max_hour zurück, die exakt auf 00:00 UTC fallen."""
    run_dt = parse_run_dt(run_id)
    first = (24 - (run_dt.hour % 24)) % 24
    if first == 0:
        first = 24
    return list(range(first, int(max_hour) + 1, 24))


def _get_solar_static(
    lats_2d: np.ndarray,
    lons_2d: np.ndarray,
    hsurf_2d: np.ndarray,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    ck = id(hsurf_2d)
    with _SOLAR_CACHE_LOCK:
        hit = _SOLAR_STATIC_CACHE.get(ck)
        if hit is not None and hit[0].shape == lats_2d.shape:
            return hit
    p_ratio = np.exp(-np.clip(np.where(np.isfinite(hsurf_2d), hsurf_2d, 0.0), 0.0, 5000.0) / 8434.0).astype(np.float32)
    lat_r = np.deg2rad(lats_2d).astype(np.float32)
    sin_lat = np.sin(lat_r)
    cos_lat = np.cos(lat_r)
    lons_f = lons_2d.astype(np.float32, copy=False)
    val = (sin_lat, cos_lat, lons_f, p_ratio)
    with _SOLAR_CACHE_LOCK:
        if len(_SOLAR_STATIC_CACHE) > 8:
            _SOLAR_STATIC_CACHE.clear()
        _SOLAR_STATIC_CACHE[ck] = val
    return val


def compute_solar_clearsky_hour(
    lats_2d: np.ndarray,
    lons_2d: np.ndarray,
    hsurf_2d: np.ndarray,
    utc_end_dt: dt.datetime,
    n_sub: int = 6,
) -> Tuple[np.ndarray, np.ndarray, float]:
    """Berechnet für die Stunde (utc_end_dt - 1h, utc_end_dt] mit statischem Gitter- & Stunden-Cache."""
    grid_tag = f"{lats_2d.shape[0]}x{lats_2d.shape[1]}:{float(lats_2d[0, 0]):.2f}:{float(lons_2d[0, 0]):.2f}"
    ck = (grid_tag, utc_end_dt.strftime("%Y%m%d%H"), int(n_sub))
    with _SOLAR_CACHE_LOCK:
        hit = _SOLAR_HOUR_CACHE.get(ck)
        if hit is not None:
            _SOLAR_HOUR_CACHE.move_to_end(ck)
            return hit

    corners_lat = np.array([lats_2d[0, 0], lats_2d[0, -1], lats_2d[-1, 0], lats_2d[-1, -1]], dtype=np.float32)
    corners_lon = np.array([lons_2d[0, 0], lons_2d[0, -1], lons_2d[-1, 0], lons_2d[-1, -1]], dtype=np.float32)
    c_sin_lat = np.sin(np.deg2rad(corners_lat))
    c_cos_lat = np.cos(np.deg2rad(corners_lat))

    sub_params: List[Tuple[int, float, float, float]] = []
    any_daylight = False
    for k in range(n_sub):
        frac = (k + 0.5) / n_sub
        t = utc_end_dt - dt.timedelta(hours=1.0 - frac)
        doy = t.timetuple().tm_yday
        hour_utc = t.hour + t.minute / 60.0 + t.second / 3600.0
        gamma = 2.0 * math.pi / 365.0 * (doy - 1 + (hour_utc - 12.0) / 24.0)
        eqtime = 229.18 * (
            0.000075
            + 0.001868 * math.cos(gamma)
            - 0.032077 * math.sin(gamma)
            - 0.014615 * math.cos(2 * gamma)
            - 0.040849 * math.sin(2 * gamma)
        )
        decl = (
            0.006918
            - 0.399912 * math.cos(gamma)
            + 0.070257 * math.sin(gamma)
            - 0.006758 * math.cos(2 * gamma)
            + 0.000907 * math.sin(2 * gamma)
            - 0.002697 * math.cos(3 * gamma)
            + 0.00148 * math.sin(3 * gamma)
        )
        c_ha = np.deg2rad((hour_utc * 60.0 + eqtime + 4.0 * corners_lon) / 4.0 - 180.0)
        c_sin_a = c_sin_lat * math.sin(decl) + c_cos_lat * math.cos(decl) * np.cos(c_ha)
        if float(np.max(c_sin_a)) > 0.008:
            any_daylight = True
        sub_params.append((doy, hour_utc, eqtime, decl))

    if not any_daylight:
        zeros = np.zeros_like(lats_2d, dtype=np.float32)
        res = (zeros, zeros, 0.0)
        with _SOLAR_CACHE_LOCK:
            _SOLAR_HOUR_CACHE[ck] = res
            while len(_SOLAR_HOUR_CACHE) > 256:
                _SOLAR_HOUR_CACHE.popitem(last=False)
        return res

    sin_lat, cos_lat, lons_f, p_ratio = _get_solar_static(lats_2d, lons_2d, hsurf_2d)
    f_astro = np.zeros_like(lats_2d, dtype=np.float32)
    cs_hor_sum = np.zeros_like(lats_2d, dtype=np.float32)
    max_sin = 0.0
    inv_sub = np.float32(1.0 / n_sub)

    for doy, hour_utc, eqtime, decl in sub_params:
        tst = np.float32(hour_utc * 60.0 + eqtime) + np.float32(4.0) * lons_f
        ha = np.deg2rad(tst * np.float32(0.25) - np.float32(180.0)).astype(np.float32)
        sin_a = sin_lat * np.float32(math.sin(decl)) + cos_lat * np.float32(math.cos(decl)) * np.cos(ha)
        cur_max = float(np.nanmax(sin_a))
        if cur_max > max_sin:
            max_sin = cur_max
        up = sin_a > np.float32(0.005)
        if not np.any(up):
            continue
        sa_u = sin_a[up]
        elev_deg = np.rad2deg(np.arcsin(np.clip(sa_u, np.float32(0.005), np.float32(1.0))))
        am = p_ratio[up] / (sa_u + np.float32(0.50572) * np.power(elev_deg + np.float32(6.07995), np.float32(-1.6364)))
        i0 = np.float32(1361.0 * (1.0 + 0.033 * math.cos(2.0 * math.pi * doy / 365.0)))
        dni_cs = i0 * np.power(np.float32(0.7), np.power(np.clip(am, np.float32(0.5), np.float32(38.0)), np.float32(0.678)))
        f_astro[up] += (dni_cs >= np.float32(120.0)).astype(np.float32) * inv_sub
        cs_hor_sum[up] += (dni_cs * sa_u) * inv_sub

    res = (f_astro, cs_hor_sum, math.degrees(math.asin(max(0.0, min(1.0, max_sin)))))
    with _SOLAR_CACHE_LOCK:
        _SOLAR_HOUR_CACHE[ck] = res
        while len(_SOLAR_HOUR_CACHE) > 256:
            _SOLAR_HOUR_CACHE.popitem(last=False)
    return res


def compute_sun_1h_from_aswdir(
    asw_prev: np.ndarray,
    asw_curr: np.ndarray,
    hour: int,
    valid_mask: np.ndarray,
    f_astro: np.ndarray,
    cs_hor: np.ndarray,
) -> np.ndarray:
    """Leitet die stündliche Sonnenscheindauer (0..1 h) aus kumulierten ASWDIR_S-Mitteln ab."""
    dir_h = np.maximum(np.float32(0.0), np.float32(hour) * asw_curr - np.float32(hour - 1) * asw_prev)
    ratio = np.divide(dir_h, cs_hor, out=np.zeros_like(dir_h, dtype=np.float32), where=cs_hor > np.float32(3.0))
    frac = np.clip((ratio - np.float32(0.03)) / np.float32(0.92), np.float32(0.0), np.float32(1.0))
    out = np.where(valid_mask, f_astro * frac, np.nan).astype(np.float32)
    return np.round(out, 2).astype(np.float32)


def load_cache_config(base_dir: pathlib.Path) -> Dict[str, Any]:
    global _CACHE_CONFIG_CACHE
    cfg_path = base_dir / "data" / "cache_config.json"
    cfg_key = str(cfg_path)
    with _CACHE_CONFIG_LOCK:
        try:
            st = cfg_path.stat()
            if (
                _CACHE_CONFIG_CACHE is not None
                and _CACHE_CONFIG_CACHE[0] == cfg_key
                and _CACHE_CONFIG_CACHE[1] == st.st_mtime_ns
                and _CACHE_CONFIG_CACHE[2] == st.st_size
            ):
                return dict(_CACHE_CONFIG_CACHE[3])
        except OSError:
            default_cfg = {
                "auto_prune_enabled": DEFAULT_AUTO_PRUNE_ENABLED,
                "auto_prune_max_runs": DEFAULT_AUTO_PRUNE_MAX_RUNS,
            }
            return default_cfg

        cfg: Dict[str, Any] = {
            "auto_prune_enabled": DEFAULT_AUTO_PRUNE_ENABLED,
            "auto_prune_max_runs": DEFAULT_AUTO_PRUNE_MAX_RUNS,
        }
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                if "auto_prune_enabled" in raw:
                    cfg["auto_prune_enabled"] = bool(raw["auto_prune_enabled"])
                if "auto_prune_max_runs" in raw:
                    try:
                        cfg["auto_prune_max_runs"] = max(1, min(20, int(raw["auto_prune_max_runs"])))
                    except Exception:
                        cfg["auto_prune_max_runs"] = DEFAULT_AUTO_PRUNE_MAX_RUNS
        except Exception:
            pass
        _CACHE_CONFIG_CACHE = (cfg_key, st.st_mtime_ns, st.st_size, dict(cfg))
        return cfg


def save_cache_config(base_dir: pathlib.Path, updates: Dict[str, Any]) -> Dict[str, Any]:
    global _CACHE_CONFIG_CACHE
    cfg = load_cache_config(base_dir)
    if "auto_prune_enabled" in updates:
        cfg["auto_prune_enabled"] = bool(updates["auto_prune_enabled"])
    if "auto_prune_max_runs" in updates:
        try:
            cfg["auto_prune_max_runs"] = max(1, min(20, int(updates["auto_prune_max_runs"])))
        except Exception:
            pass
    cfg_path = base_dir / "data" / "cache_config.json"
    with _CACHE_CONFIG_LOCK:
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cfg_path.parent / f"{cfg_path.stem}.{os.getpid()}.{threading.get_ident()}.tmp.json"
        try:
            tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, cfg_path)
            _CACHE_CONFIG_CACHE = None
        except Exception:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            raise
    return cfg


def reap_stale_temp_files(root_cache: pathlib.Path, max_age_s: float = _STALE_TMP_AGE_S) -> int:
    """Entfernt verwaiste .tmp.*-Dateien, die älter als `max_age_s` sind."""
    if not root_cache.exists():
        return 0
    now = time.time()
    removed = 0
    for model_dir in root_cache.iterdir():
        if not model_dir.is_dir():
            continue
        try:
            entries = list(model_dir.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.is_file():
                if entry.name.endswith(_TEMP_CACHE_SUFFIXES) or ".tmp." in entry.name:
                    try:
                        if (now - entry.stat().st_mtime) > max_age_s:
                            entry.unlink(missing_ok=True)
                            removed += 1
                    except OSError:
                        pass
            elif entry.is_dir() and _RUN_SLUG_RE.match(entry.name):
                try:
                    for f in entry.iterdir():
                        if f.is_file() and (f.name.endswith(_TEMP_CACHE_SUFFIXES) or ".tmp." in f.name):
                            try:
                                if (now - f.stat().st_mtime) > max_age_s:
                                    f.unlink(missing_ok=True)
                                    removed += 1
                            except OSError:
                                pass
                except OSError:
                    pass
    return removed


def prune_old_runs_if_enabled(
    base_dir: pathlib.Path,
    keep_model: Optional[str] = None,
    keep_slug: Optional[str] = None,
    force_apply: bool = False,
) -> Dict[str, Any]:
    root_cache = base_dir / "cache"
    cache_key = str(root_cache)
    now = time.time()
    if not force_apply:
        last_t = _LAST_PRUNE_AT.get(cache_key, 0.0)
        if (now - last_t) < _PRUNE_THROTTLE_S:
            return {"removed": [], "removed_count": 0, "freed_mb": 0.0, "max_runs": DEFAULT_AUTO_PRUNE_MAX_RUNS}

    cfg = load_cache_config(base_dir)
    max_runs = max(1, int(cfg["auto_prune_max_runs"]))
    if not cfg["auto_prune_enabled"] and not force_apply:
        _LAST_PRUNE_AT[cache_key] = now
        return {"removed": [], "removed_count": 0, "freed_mb": 0.0, "max_runs": max_runs}

    removed: List[str] = []
    freed_bytes = 0
    with SHARED_CACHE_LOCK:
        _LAST_PRUNE_AT[cache_key] = time.time()
        if not root_cache.exists():
            return {"removed": [], "removed_count": 0, "freed_mb": 0.0, "max_runs": max_runs}
        reap_stale_temp_files(root_cache)
        for model_dir in sorted(root_cache.iterdir(), key=lambda p: p.name):
            if not model_dir.is_dir():
                continue
            run_dirs = sorted(
                [p for p in model_dir.iterdir() if p.is_dir() and _RUN_SLUG_RE.match(p.name)],
                key=lambda p: p.name,
                reverse=True,
            )
            if len(run_dirs) <= max_runs:
                continue
            for old_dir in run_dirs[max_runs:]:
                if (keep_model == model_dir.name and keep_slug == old_dir.name) or _is_run_protected(model_dir.name, old_dir.name):
                    continue
                for f in old_dir.rglob("*"):
                    if f.is_file():
                        try:
                            freed_bytes += f.stat().st_size
                        except OSError:
                            pass
                shutil.rmtree(old_dir, ignore_errors=True)
                removed.append(f"{model_dir.name}/{old_dir.name}")
        if removed:
            invalidate_cache_size(root_cache)
            freed_mb = freed_bytes / (1024 * 1024)
            print(
                f"[Cache-AutoCleanup] {len(removed)} alte Läufe entfernt (> {max_runs} Läufe/Modell, {freed_mb:.1f} MB): {', '.join(removed)}",
                flush=True,
            )
    return {
        "removed": removed,
        "removed_count": len(removed),
        "freed_mb": round(freed_bytes / (1024 * 1024), 1),
        "max_runs": max_runs,
    }


def invalidate_cache_size(root_cache: pathlib.Path) -> None:
    with _CACHE_SIZE_LOCK:
        _CACHE_SIZE_CACHE.pop(str(root_cache), None)


def adjust_cache_size(root_cache: pathlib.Path, delta_bytes: int) -> None:
    if delta_bytes == 0:
        return
    key = str(root_cache)
    with _CACHE_SIZE_LOCK:
        hit = _CACHE_SIZE_CACHE.get(key)
        if hit is not None:
            _CACHE_SIZE_CACHE[key] = (hit[0], max(0, hit[1] + int(delta_bytes)))


def _adjust_cache_size_for_file(file_path: pathlib.Path, delta_bytes: int) -> None:
    if delta_bytes == 0:
        return
    cur = file_path.parent
    with _CACHE_SIZE_LOCK:
        for _ in range(3):
            key = str(cur)
            hit = _CACHE_SIZE_CACHE.get(key)
            if hit is not None:
                _CACHE_SIZE_CACHE[key] = (hit[0], max(0, hit[1] + int(delta_bytes)))
                return
            parent = cur.parent
            if parent == cur:
                break
            cur = parent


def _fast_dir_size_bytes(path: pathlib.Path) -> int:
    total = 0
    if not path.exists():
        return 0
    stack = [str(path)]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False) and not entry.name.endswith(_TEMP_CACHE_SUFFIXES):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return total


def scan_model_cache_inventory(cache_dir: pathlib.Path, current_slug: Optional[str]) -> Dict[str, Any]:
    """Scannt einen Modell-Cache-Ordner schnell via os.scandir (ohne pathlib.rglob-Overhead)."""
    runs: List[Dict[str, Any]] = []
    if cache_dir.exists():
        dirs = sorted([p for p in cache_dir.iterdir() if p.is_dir()], key=lambda x: x.name, reverse=True)
        if current_slug is None and dirs:
            current_slug = dirs[0].name
        for p in dirs:
            sz = 0
            cnt = 0
            stack = [str(p)]
            while stack:
                d = stack.pop()
                try:
                    with os.scandir(d) as it:
                        for entry in it:
                            try:
                                if entry.is_dir(follow_symlinks=False):
                                    stack.append(entry.path)
                                elif entry.is_file(follow_symlinks=False) and not entry.name.endswith(_TEMP_CACHE_SUFFIXES):
                                    sz += entry.stat(follow_symlinks=False).st_size
                                    cnt += 1
                            except OSError:
                                pass
                except OSError:
                    pass
            runs.append(
                {
                    "slug": p.name,
                    "size_mb": round(sz / (1024 * 1024), 1),
                    "files": cnt,
                    "is_current": (p.name == current_slug),
                }
            )
    old_runs = [r for r in runs if not r["is_current"]]
    return {
        "current_slug": current_slug,
        "runs": runs,
        "old_runs_count": len(old_runs),
        "old_runs_mb": round(sum(r["size_mb"] for r in old_runs), 1),
        "current_run_mb": round(sum(r["size_mb"] for r in runs if r["is_current"]), 1),
        "total_runs_mb": round(sum(r["size_mb"] for r in runs), 1),
    }


def get_dir_cache_size_bytes(root_cache: pathlib.Path, use_cache: bool = True) -> int:
    key = str(root_cache)
    now = time.monotonic()
    if use_cache:
        with _CACHE_SIZE_LOCK:
            hit = _CACHE_SIZE_CACHE.get(key)
            if hit is not None and (now - hit[0]) < _CACHE_SIZE_TTL_S:
                return hit[1]
    total = _fast_dir_size_bytes(root_cache)
    with _CACHE_SIZE_LOCK:
        _CACHE_SIZE_CACHE[key] = (now, total)
    return total


class IconD2Engine:
    model_slug_det: str = "icon-d2"
    model_slug_eps: str = "icon-d2-eps"
    model_label: str = "ICON-D2"
    model_label_eps: str = "ICON-D2-EPS"
    cache_subdir: str = "icon_d2"
    shared_relief_dir_name: Optional[str] = None
    max_hour: int = 48
    hours_1h: List[int] = HOURS_1H
    hours_3h: List[int] = HOURS_3H
    hours_eps_preload: List[int] = HOURS_EPS_PRELOAD
    max_available_runs: int = MAX_AVAILABLE_RUNS
    check_run_param: str = "T_2M"
    default_param: str = "t2m"
    param_config: Dict[str, Dict[str, Any]] = PARAM_CONFIG
    raw_params_ordered: List[str] = RAW_PARAMS_ORDERED
    eps_raw_params_ordered: List[str] = EPS_RAW_PARAMS_ORDERED
    use_classic_eps: bool = True

    def __init__(self, base_dir: pathlib.Path, skip_init_cache_check: bool = False) -> None:
        self.base_dir = base_dir.resolve()
        self.data_dir = self.base_dir / "data"
        self.cache_dir = self.base_dir / "cache" / self.cache_subdir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)

        shared_dir = (self.base_dir / "cache" / self.shared_relief_dir_name) if self.shared_relief_dir_name else self.cache_dir
        shared_dir.mkdir(parents=True, exist_ok=True)
        self.grid_cache_path = self.data_dir / "icon_d2_grid_cache.npz"
        self.relief_png_path = shared_dir / "base_relief.png"
        self.radar_h5_path = shared_dir / "radar_hymecng_latest.h5"
        self.borders_path = self.data_dir / "bundeslaender_de.geo.json"
        self.counties_path = self.data_dir / "landkreise_de.geo.json"
        self.autobahns_path = self.data_dir / "autobahnen_de.geo.json"
        self.rivers_path = self.data_dir / "fluesse_de.geo.json"

        self._grid: Optional[Dict[str, np.ndarray]] = None
        self._relief_rgb: Optional[np.ndarray] = None
        self._relief_png_cache: "OrderedDict[Tuple[Any, ...], Tuple[bytes, str]]" = OrderedDict()
        self._grid_lock = _SHARED_GRID_FILE_LOCK
        self._key_locks_guard = threading.Lock()
        self._key_locks: "weakref.WeakValueDictionary[str, threading.Lock]" = weakref.WeakValueDictionary()
        self._run_lock = threading.Lock()
        self._active_run: Optional[str] = None
        self._available_runs: List[str] = []
        self._active_run_checked_at: float = 0.0

        self._cache_guard = SHARED_CACHE_LOCK
        self._mem_lock = threading.Lock()
        self._det_mem_cache: "OrderedDict[Tuple[str, str, int], np.ndarray]" = OrderedDict()
        self._eps_raw_cache: "OrderedDict[Tuple[str, str, int], np.ndarray]" = OrderedDict()
        self._eps_asw_cache: "OrderedDict[Tuple[str, int], np.ndarray]" = OrderedDict()
        self._eps_summary_cache: "OrderedDict[Tuple[str, str, int], Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]]" = OrderedDict()
        self._contour_png_cache: "OrderedDict[Tuple[Any, ...], bytes]" = OrderedDict()
        self._overlay_png_cache: "OrderedDict[Tuple[Any, ...], Tuple[bytes, Dict[str, Any]]]" = OrderedDict()

        self._radar_lock = _SHARED_RADAR_LOCK
        self._mpl_lock = threading.Lock()
        self._status_lock = threading.Lock()
        self._preload_lock = threading.Lock()
        self._preload_cancel = threading.Event()
        self.preload_status: Dict[str, Any] = {
            "running": False,
            "cancelled": False,
            "finished_ok": False,
            "scope": "",
            "label": "",
            "current_item": "",
            "done": 0,
            "total": 0,
            "skipped": 0,
            "elapsed_s": 0.0,
            "cache_mb": 0.0,
            "max_cache_mb": MAX_CACHE_MB,
            "error": "",
        }
        if not skip_init_cache_check:
            try:
                self.enforce_cache_limit()
            except Exception:
                pass

    def _get_lock(self, key: str) -> threading.Lock:
        with self._key_locks_guard:
            lock = self._key_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._key_locks[key] = lock
            return lock

    def get_cached_runs(self) -> Tuple[List[str], float]:
        with self._run_lock:
            return list(self._available_runs), float(self._active_run_checked_at)

    def _get_status_snapshot(self) -> Dict[str, Any]:
        with self._status_lock:
            return dict(self.preload_status)

    def _update_status(self, **kwargs: Any) -> None:
        with self._status_lock:
            self.preload_status.update(kwargs)

    # ---------------- Cache-Management (gemeinsames 12-GB-Limit für alle Modelle) ----------------

    def get_cache_size_bytes(self, use_cache: bool = True) -> int:
        return get_dir_cache_size_bytes(self.base_dir / "cache", use_cache=use_cache)

    def get_cache_mb(self) -> float:
        return round(self.get_cache_size_bytes() / (1024 * 1024), 1)

    def enforce_cache_limit(self, keep_run_id: Optional[str] = None) -> float:
        """Hält den gesamten cache/-Ordner (ICON-D2 + ICON-EU) strikt unter MAX_CACHE_BYTES."""
        with self._cache_guard:
            keep_slug = run_to_slug(keep_run_id) if keep_run_id else ""
            prune_old_runs_if_enabled(self.base_dir, keep_model=self.cache_dir.name, keep_slug=keep_slug or None)
            root_cache = self.base_dir / "cache"
            total_est = self.get_cache_size_bytes(use_cache=True)
            if total_est <= SOFT_CACHE_BYTES - (128 * 1024 * 1024):
                return round(total_est / (1024 * 1024), 1)
            total = self.get_cache_size_bytes(use_cache=False)
            if total <= SOFT_CACHE_BYTES:
                return round(total / (1024 * 1024), 1)

            other_files: List[Tuple[float, int, pathlib.Path]] = []
            keep_files: List[Tuple[float, int, pathlib.Path]] = []
            for model_dir in root_cache.iterdir():
                if not model_dir.is_dir():
                    continue
                for run_dir in model_dir.iterdir():
                    if not run_dir.is_dir():
                        continue
                    is_keep = bool(
                        (keep_slug and model_dir == self.cache_dir and run_dir.name == keep_slug)
                        or _is_run_protected(model_dir.name, run_dir.name)
                    )
                    bucket = keep_files if is_keep else other_files
                    for f in run_dir.iterdir():
                        if f.is_file() and f.name not in PROTECTED_CACHE_FILES and not f.name.endswith(_TEMP_CACHE_SUFFIXES):
                            try:
                                st = f.stat()
                                bucket.append((st.st_mtime, st.st_size, f))
                            except OSError:
                                pass

            other_files.sort(key=lambda t: t[0])
            for _mt, sz, f in other_files:
                if total <= SOFT_CACHE_BYTES:
                    break
                try:
                    f.unlink(missing_ok=True)
                    total -= sz
                except OSError:
                    pass

            if total > MAX_CACHE_BYTES:
                keep_files.sort(key=lambda t: t[0])
                for _mt, sz, f in keep_files:
                    if total <= SOFT_CACHE_BYTES:
                        break
                    try:
                        f.unlink(missing_ok=True)
                        total -= sz
                    except OSError:
                        pass

            for model_dir in root_cache.iterdir():
                if not model_dir.is_dir():
                    continue
                for run_dir in model_dir.iterdir():
                    if run_dir.is_dir() and not (model_dir == self.cache_dir and run_dir.name == keep_slug):
                        try:
                            if not any(run_dir.iterdir()):
                                run_dir.rmdir()
                        except OSError:
                            pass

            invalidate_cache_size(root_cache)
            return round(total / (1024 * 1024), 1)

    def _clear_mem_caches(self, keep_run_id: Optional[str] = None) -> None:
        with self._mem_lock:
            if not keep_run_id:
                self._det_mem_cache.clear()
                self._eps_raw_cache.clear()
                self._eps_asw_cache.clear()
                self._eps_summary_cache.clear()
                self._contour_png_cache.clear()
                self._overlay_png_cache.clear()
            else:
                for cache in (self._det_mem_cache, self._eps_raw_cache, self._eps_asw_cache, self._eps_summary_cache):
                    for k in [k for k in cache if k[0] != keep_run_id]:
                        del cache[k]
                for cache in (self._contour_png_cache, self._overlay_png_cache):
                    for k in [
                        k for k in cache
                        if not (isinstance(k, tuple) and len(k) > 1 and k[0] == keep_run_id and k[1] not in ("diff", "mean", "merge"))
                    ]:
                        del cache[k]

    def _put_det_mem(self, run_id: str, raw_param: str, hour: int, arr: np.ndarray) -> None:
        key = (run_id, raw_param, int(hour))
        with self._mem_lock:
            self._det_mem_cache[key] = arr
            self._det_mem_cache.move_to_end(key)
            while len(self._det_mem_cache) > 96:
                self._det_mem_cache.popitem(last=False)

    def _get_det_mem(self, run_id: str, raw_param: str, hour: int) -> Optional[np.ndarray]:
        key = (run_id, raw_param, int(hour))
        with self._mem_lock:
            arr = self._det_mem_cache.get(key)
            if arr is not None:
                self._det_mem_cache.move_to_end(key)
            return arr

    def _put_eps_raw_mem(self, run_id: str, raw_param: str, hour: int, arr: np.ndarray) -> None:
        key = (run_id, raw_param, int(hour))
        arr16 = arr if arr.dtype == np.float16 else arr.astype(np.float16)
        with self._mem_lock:
            self._eps_raw_cache[key] = arr16
            self._eps_raw_cache.move_to_end(key)
            while len(self._eps_raw_cache) > 16:
                self._eps_raw_cache.popitem(last=False)

    def _get_eps_raw_mem(self, run_id: str, raw_param: str, hour: int) -> Optional[np.ndarray]:
        key = (run_id, raw_param, int(hour))
        with self._mem_lock:
            arr = self._eps_raw_cache.get(key)
            if arr is not None:
                self._eps_raw_cache.move_to_end(key)
                return arr.astype(np.float32)
            return None

    def _put_eps_asw_mem(self, run_id: str, hour: int, arr: np.ndarray) -> None:
        key = (run_id, int(hour))
        with self._mem_lock:
            self._eps_asw_cache[key] = arr
            self._eps_asw_cache.move_to_end(key)
            while len(self._eps_asw_cache) > 18:
                self._eps_asw_cache.popitem(last=False)

    def _get_eps_asw_mem(self, run_id: str, hour: int) -> Optional[np.ndarray]:
        key = (run_id, int(hour))
        with self._mem_lock:
            arr = self._eps_asw_cache.get(key)
            if arr is not None:
                self._eps_asw_cache.move_to_end(key)
            return arr

    def _put_eps_summary_mem(
        self,
        key: Tuple[str, str, int, bool],
        summary: Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray],
    ) -> None:
        with self._mem_lock:
            self._eps_summary_cache[key] = summary
            self._eps_summary_cache.move_to_end(key)
            while len(self._eps_summary_cache) > 64:
                self._eps_summary_cache.popitem(last=False)

    def _get_eps_summary(
        self,
        run_id: str,
        param: str,
        hour: int,
        gust_fast: bool = False,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """Gecachte float16-(mean, p10, p50, p90)-Zusammenfassungen (RAM-LRU + persistenter Disk-Cache)."""
        has_exact = (
            self.is_raw_eps_cached(
                run_id,
                self.param_config[param]["raw_param"],
                hour,
                gust_fast=False,
                allow_fast_fallback=False,
            )
            if param in ("gust6h", "gust24h")
            else True
        )
        has_fast = (
            self.is_raw_eps_cached(
                run_id,
                self.param_config[param]["raw_param"],
                hour,
                gust_fast=True,
                allow_fast_fallback=True,
            )
            if (param in ("gust6h", "gust24h") and not has_exact)
            else False
        )
        use_fast = bool(param in ("gust6h", "gust24h") and not has_exact and (gust_fast or has_fast))
        key = (run_id, param, int(hour), use_fast)
        with self._mem_lock:
            hit = self._eps_summary_cache.get(key)
            if hit is not None:
                self._eps_summary_cache.move_to_end(key)
                return hit

        run_dir = self._run_dir(run_id)
        sum_stem = f"{param}_fast_h{int(hour):02d}" if use_fast else f"{param}_h{int(hour):02d}"
        disk_hit = load_eps_summary(run_dir, sum_stem)
        if disk_hit is not None:
            self._put_eps_summary_mem(key, disk_hit)
            return disk_hit

        stack = self.get_derived_eps(run_id, param, hour, gust_fast=gust_fast)
        summary = compute_and_save_eps_summary(run_dir, sum_stem, stack)
        self._put_eps_summary_mem(key, summary)
        return summary

    def get_cache_inventory(self) -> Dict[str, Any]:
        current_slug = run_to_slug(self._active_run) if self._active_run else None
        inv = scan_model_cache_inventory(self.cache_dir, current_slug)
        radar_bytes = 0
        if self.radar_h5_path.exists():
            try:
                radar_bytes = self.radar_h5_path.stat().st_size
            except OSError:
                radar_bytes = 0
        inv["radar_mb"] = round(radar_bytes / (1024 * 1024), 2)
        return inv

    def _list_run_files(self, run_id: str) -> set:
        try:
            return set(os.listdir(self._run_dir(run_id)))
        except OSError:
            return set()

    def clear_cache(
        self,
        include_current: bool = False,
        keep_run_id: Optional[str] = None,
        only_slugs: Optional[Sequence[str]] = None,
        clear_radar: bool = False,
    ) -> Dict[str, Any]:
        removed_dirs = 0
        removed_radar = False
        safe_only = None
        if only_slugs is not None and len(only_slugs) > 0:
            safe_only = {
                s for s in only_slugs
                if isinstance(s, str) and s and "/" not in s and "\\" not in s and ".." not in s
            }
        with self._cache_guard:
            if self.cache_dir.exists():
                dirs = sorted([p for p in self.cache_dir.iterdir() if p.is_dir()], key=lambda x: x.name, reverse=True)
                if safe_only is not None:
                    for p in dirs:
                        if p.name in safe_only:
                            shutil.rmtree(p, ignore_errors=True)
                            removed_dirs += 1
                elif include_current:
                    for p in dirs:
                        shutil.rmtree(p, ignore_errors=True)
                        removed_dirs += 1
                else:
                    if keep_run_id:
                        keep_slug = run_to_slug(keep_run_id)
                    elif self._active_run:
                        keep_slug = run_to_slug(self._active_run)
                    else:
                        keep_slug = dirs[0].name if dirs else None
                    for p in dirs:
                        if p.name != keep_slug:
                            shutil.rmtree(p, ignore_errors=True)
                            removed_dirs += 1
        if clear_radar:
            if self.radar_h5_path.exists():
                try:
                    self.radar_h5_path.unlink()
                    removed_radar = True
                except OSError:
                    pass
            with self._radar_lock:
                global _SHARED_RADAR_CACHE
                _SHARED_RADAR_CACHE = None
            invalidate_cache_size(self.base_dir / "cache")
        mem_keep = None if (include_current or safe_only is not None) else keep_run_id
        self._clear_mem_caches(keep_run_id=mem_keep)
        return {
            "ok": True,
            "removed_runs": removed_dirs,
            "removed_radar": removed_radar,
            "cache_mb": self.get_cache_mb(),
            "max_cache_mb": MAX_CACHE_MB,
        }

    def clear_old_runs(self, keep_run_id: str) -> Dict[str, Any]:
        keep_slug = run_to_slug(keep_run_id)
        removed_dirs = 0
        with self._cache_guard:
            for p in self.cache_dir.iterdir():
                if p.is_dir() and p.name != keep_slug:
                    shutil.rmtree(p, ignore_errors=True)
                    removed_dirs += 1
            invalidate_cache_size(self.base_dir / "cache")
        self._clear_mem_caches(keep_run_id=keep_run_id)
        return {
            "ok": True,
            "removed_runs": removed_dirs,
            "cache_mb": self.get_cache_mb(),
            "max_cache_mb": MAX_CACHE_MB,
        }

    # ---------------- Lauf-Erkennung & Gitter-Cache ----------------

    def _list_runs(self) -> List[str]:
        url = f"{DWD_NWP_BASE}/{self.model_slug_det}/p/{self.check_run_param}/r/"
        html = http_get_bytes(url, timeout=15).decode("utf-8", "replace")
        links = [
            urllib.parse.unquote(x).strip("/")
            for x in re.findall(r'href="([^"]+/)"', html)
            if not x.startswith((".", "?"))
        ]
        links = [x for x in links if "T" in x]
        links.sort(reverse=True)
        return links

    def list_complete_runs(self, force: bool = False, limit: Optional[int] = None) -> List[str]:
        eff_limit = self.max_available_runs if limit is None else limit
        with self._run_lock:
            if not force and self._available_runs and (time.time() - self._active_run_checked_at) < 300:
                return list(self._available_runs[:eff_limit])

            runs = self._list_runs()
            found: List[str] = []
            if runs:
                candidates = runs[: min(10, len(runs))]

                def _is_locally_cached_run(r: str) -> bool:
                    d = self.cache_dir / run_to_slug(r)
                    if not d.is_dir():
                        return False
                    cnt = 0
                    try:
                        for _ in d.iterdir():
                            cnt += 1
                            if cnt >= 5:
                                return True
                    except OSError:
                        return False
                    return False

                def _check_complete(r: str) -> bool:
                    if _is_locally_cached_run(r):
                        return True
                    r_enc = urllib.parse.quote(r, safe="")
                    det_end = f"{DWD_NWP_BASE}/{self.model_slug_det}/p/{self.check_run_param}/r/{r_enc}/s/PT{self.max_hour:03d}H00M.grib2"
                    eps_end = f"{DWD_NWP_BASE}/{self.model_slug_eps}/p/{self.check_run_param}/r/{r_enc}/e/20/s/PT{self.max_hour:03d}H00M.grib2"
                    st_d = http_exists_status(det_end, timeout=6)
                    if st_d == 404:
                        return False
                    st_e = http_exists_status(eps_end, timeout=6)
                    if st_e == 404:
                        return False
                    if st_d == 200 and st_e == 200:
                        return True
                    time.sleep(0.25)
                    return http_exists_status(det_end, timeout=6) == 200 and http_exists_status(eps_end, timeout=6) == 200

                batch1 = candidates[: min(len(candidates), eff_limit + 2)]
                batch2 = candidates[len(batch1):]
                with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                    for batch in (batch1, batch2):
                        if not batch or len(found) >= eff_limit:
                            break
                        statuses = list(pool.map(_check_complete, batch))
                        for r, ok in zip(batch, statuses):
                            if ok:
                                found.append(r)
                                if len(found) >= eff_limit:
                                    break

                if not found:
                    def _check_00(r: str) -> bool:
                        r_enc = urllib.parse.quote(r, safe="")
                        det_00 = f"{DWD_NWP_BASE}/{self.model_slug_det}/p/{self.check_run_param}/r/{r_enc}/s/PT000H00M.grib2"
                        eps_00 = f"{DWD_NWP_BASE}/{self.model_slug_eps}/p/{self.check_run_param}/r/{r_enc}/e/01/s/PT000H00M.grib2"
                        return http_exists(det_00, timeout=6) and http_exists(eps_00, timeout=6)

                    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                        for batch in (batch1, batch2):
                            if not batch or len(found) >= eff_limit:
                                break
                            statuses0 = list(pool.map(_check_00, batch))
                            for r, ok in zip(batch, statuses0):
                                if ok:
                                    found.append(r)
                                    if len(found) >= eff_limit:
                                        break

            # Lokal gecachte Läufe (>=5 Dateien) immer mit einmischen, damit kein lokal vorhandener Lauf verschwindet
            if self.cache_dir.exists():
                cached_runs = sorted(
                    [p for p in self.cache_dir.iterdir() if p.is_dir() and p.name.startswith("20")],
                    key=lambda p: p.name,
                    reverse=True,
                )
                for p in cached_runs:
                    slug = p.name
                    if len(slug) == 13 and "T" in slug:
                        try:
                            has_data = sum(1 for _ in p.iterdir()) >= 5
                        except OSError:
                            has_data = False
                        if not has_data:
                            continue
                        rid_c = f"{slug[:4]}-{slug[4:6]}-{slug[6:8]}T{slug[9:11]}:{slug[11:13]}"
                        if rid_c not in found:
                            found.append(rid_c)
                if found:
                    found.sort(reverse=True)
                    found = found[:eff_limit]

            if not found:
                if self._available_runs:
                    return list(self._available_runs[:eff_limit])
                if self._active_run:
                    return [self._active_run]
                raise RuntimeError(f"Kein vollständiger {self.model_label} / {self.model_label_eps} Lauf verfügbar.")

            newest = found[0]
            self._available_runs = list(found)
            self._active_run = newest
            self._active_run_checked_at = time.time()
            _cleanup_dwd_classic_caches_for_runs(set(found))
            print(f"[{self.model_label}] Verfügbare Läufe ({len(found)}): {', '.join(found)}", flush=True)
            return list(found[:eff_limit])

    def find_latest_complete_run(self, force: bool = False) -> str:
        return self.list_complete_runs(force=force, limit=self.max_available_runs)[0]

    def _run_dir(self, run_id: str, create: bool = True) -> pathlib.Path:
        d = self.cache_dir / run_to_slug(run_id)
        if create:
            d.mkdir(parents=True, exist_ok=True)
        return d

    def ensure_grid_cache(self, run_id: Optional[str] = None) -> Dict[str, np.ndarray]:
        with self._grid_lock:
            if self._grid is not None:
                return self._grid
            if self.grid_cache_path.exists():
                with np.load(self.grid_cache_path) as z:
                    self._grid = {k: z[k] for k in z.files}
                return self._grid

            # Für ICON-D2-RUC immer einen icon-d2-Lauf verwenden (01Z/02Z existiert bei icon-d2 nicht!)
            d2_run = run_id if (run_id and self.model_slug_det == "icon-d2") else None
            if d2_run is None:
                try:
                    html = http_get_bytes(f"{DWD_NWP_BASE}/icon-d2/p/T_2M/r/", timeout=15, accept_gzip=True).decode("utf-8", "replace")
                    d2_runs = sorted([urllib.parse.unquote(x).strip("/") for x in re.findall(r'href="([^"]+/)"', html) if "T" in x], reverse=True)
                    d2_run = d2_runs[0] if d2_runs else self.find_latest_complete_run()
                except Exception:
                    d2_run = self.find_latest_complete_run()
            r_enc = urllib.parse.quote(d2_run, safe="")
            print(f"[{self.model_label}] Erzeuge einmaligen Gitter-Cache aus icon-d2 Lauf {d2_run}...", flush=True)

            def _fetch_dec(url: str) -> np.ndarray:
                return decode_grib_message(http_get_bytes(url, timeout=25))

            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                f_lat = pool.submit(_fetch_dec, f"{DWD_NWP_BASE}/icon-d2/p/CLAT/r/{r_enc}/s/PT000H00M.grib2")
                f_lon = pool.submit(_fetch_dec, f"{DWD_NWP_BASE}/icon-d2/p/CLON/r/{r_enc}/s/PT000H00M.grib2")
                f_hs = pool.submit(_fetch_dec, f"{DWD_NWP_BASE}/icon-d2/p/HSURF/r/{r_enc}/s/PT000H00M.grib2")
                f_fl = pool.submit(_fetch_dec, f"{DWD_NWP_BASE}/icon-d2/p/FR_LAND/r/{r_enc}/s/PT000H00M.grib2")
                clat_raw = f_lat.result()
                clon_raw = f_lon.result()
                hsurf_raw = f_hs.result()
                try:
                    fr_land_raw = f_fl.result()
                except Exception as exc:
                    print(f"[{self.model_label}] Warnung: FR_LAND nicht verfügbar ({exc}), nutze HSURF > 0.1", flush=True)
                    fr_land_raw = np.where(np.isfinite(hsurf_raw) & (hsurf_raw > 0.1), 1.0, 0.0)

            valid = np.isfinite(clat_raw) & np.isfinite(clon_raw)
            cos_ref = math.cos(math.radians(REF_LAT))
            src_pts = np.column_stack([clat_raw[valid], clon_raw[valid] * cos_ref])
            valid_indices = np.flatnonzero(valid)

            tree = cKDTree(src_pts)
            lat2d, lon2d = np.meshgrid(LATS, LONS, indexing="ij")
            tgt_pts = np.column_stack([lat2d.ravel(), lon2d.ravel() * cos_ref])
            dists, nn_local = tree.query(tgt_pts, workers=min(4, os.cpu_count() or 2))
            idx_grid = valid_indices[nn_local].reshape(NY, NX).astype(np.int32)
            valid_mask = dists.reshape(NY, NX) <= 0.08

            hsurf_grid = np.where(valid_mask, hsurf_raw[idx_grid], np.nan).astype(np.float32)
            fr_land_grid = np.where(valid_mask, fr_land_raw[idx_grid], 0.0).astype(np.float32)

            grid = {
                "idx_grid": idx_grid,
                "valid_mask": valid_mask,
                "hsurf_grid": hsurf_grid,
                "fr_land_grid": fr_land_grid,
                "lats": LATS.astype(np.float32),
                "lons": LONS.astype(np.float32),
            }
            tmp = self.grid_cache_path.parent / f"{self.grid_cache_path.stem}.{os.getpid()}.{threading.get_ident()}.tmp.npz"
            try:
                np.savez_compressed(tmp, **grid)
                os.replace(tmp, self.grid_cache_path)
            except Exception:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass
                raise
            self._grid = grid
            print(f"[{self.model_label}] Gitter-Cache gespeichert: {self.grid_cache_path} ({NY}x{NX})", flush=True)
            return grid

    def _get_relief_rgb(self, run_id: Optional[str] = None) -> np.ndarray:
        if self._relief_rgb is not None:
            return self._relief_rgb
        grid = self.ensure_grid_cache(run_id=run_id)
        hsurf = np.where(np.isfinite(grid["hsurf_grid"]), grid["hsurf_grid"], 0.0).astype(np.float32)
        is_sea = grid["fr_land_grid"] < 0.5

        xs = np.array([s[0] for s in RELIEF_STOPS], dtype=np.float32)
        rs = np.array([s[1] for s in RELIEF_STOPS], dtype=np.float32)
        gs = np.array([s[2] for s in RELIEF_STOPS], dtype=np.float32)
        bs = np.array([s[3] for s in RELIEF_STOPS], dtype=np.float32)

        r = np.interp(hsurf, xs, rs)
        g = np.interp(hsurf, xs, gs)
        b = np.interp(hsurf, xs, bs)

        dy, dx = np.gradient(hsurf, 2500.0)
        slope = np.arctan(np.sqrt(dx * dx + dy * dy) * 3.8)
        aspect = np.arctan2(-dy, dx)
        az = math.radians(315.0)
        alt = math.radians(42.0)
        shade = math.sin(alt) * np.cos(slope) + math.cos(alt) * np.sin(slope) * np.cos(az - aspect)
        shade = np.clip(0.84 + 0.24 * (shade - 0.65), 0.72, 1.12)

        r = np.where(is_sea, 204.0, r * shade)
        g = np.where(is_sea, 226.0, g * shade)
        b = np.where(is_sea, 242.0, b * shade)

        self._relief_rgb = np.clip(np.round(np.stack([r, g, b], axis=-1)), 0, 255).astype(np.uint8)
        return self._relief_rgb

    def ensure_relief_png(self, run_id: Optional[str] = None) -> pathlib.Path:
        with _SHARED_RELIEF_LOCK:
            self.relief_png_path.parent.mkdir(parents=True, exist_ok=True)
            if self.relief_png_path.exists():
                try:
                    with Image.open(self.relief_png_path) as existing:
                        if existing.width >= 950:
                            return self.relief_png_path
                except Exception:
                    pass
            rgb = self._get_relief_rgb(run_id=run_id)
            out_w, out_h = compute_output_size(0.0, 0.0, 1.0, 1.0, out_w=1000)
            img = Image.fromarray(rgb, mode="RGB").resize((out_w, out_h), Image.Resampling.BILINEAR)
            tmp = self.relief_png_path.parent / f"{self.relief_png_path.stem}.{os.getpid()}.{threading.get_ident()}.tmp.png"
            try:
                img.save(tmp, format="PNG", optimize=True)
                os.replace(tmp, self.relief_png_path)
            except Exception:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass
                raise
            print(f"[{self.model_label}] Höhenkarte erzeugt: {self.relief_png_path} ({out_w}x{out_h})", flush=True)
            return self.relief_png_path

    def relief_etag(self, bbox: Optional[Tuple[float, float, float, float]] = None, out_w: int = 1000) -> str:
        fx0, fy0, fx1, fy1, is_full = parse_bbox_fractions(bbox)
        rw, rh = compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bkey = "full" if is_full else f"{round(fx0, 4)}-{round(fy0, 4)}-{round(fx1, 4)}-{round(fy1, 4)}"
        mt = 0
        try:
            mt = int(self.relief_png_path.stat().st_mtime)
        except OSError:
            pass
        return f'"rel-d2-{mt}-{bkey}-{rw}x{rh}"'

    def render_relief_png_with_etag(
        self,
        bbox: Optional[Tuple[float, float, float, float]] = None,
        out_w: int = 1000,
    ) -> Tuple[bytes, str]:
        fx0, fy0, fx1, fy1, is_full = parse_bbox_fractions(bbox)
        rw, rh = compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        etag = self.relief_etag(bbox=bbox, out_w=out_w)
        ck = (etag,)
        with self._mem_lock:
            hit = self._relief_png_cache.get(ck)
            if hit is not None:
                self._relief_png_cache.move_to_end(ck)
                return hit
        if is_full and out_w == 1000:
            data = self.ensure_relief_png().read_bytes()
        else:
            rgb = self._get_relief_rgb()
            h, w, _ = rgb.shape
            extent = (
                fx0 * (w - 1) + 0.5,
                fy0 * (h - 1) + 0.5,
                fx1 * (w - 1) + 0.5,
                fy1 * (h - 1) + 0.5,
            )
            img = Image.fromarray(rgb, mode="RGB").transform(
                (rw, rh), Image.Transform.EXTENT, extent, Image.Resampling.BILINEAR
            )
            buf = io.BytesIO()
            img.save(buf, format="PNG", compress_level=1)
            data = buf.getvalue()
        val = (data, etag)
        with self._mem_lock:
            self._relief_png_cache[ck] = val
            self._relief_png_cache.move_to_end(ck)
            while len(self._relief_png_cache) > 24:
                self._relief_png_cache.popitem(last=False)
        return val

    def render_relief_png(
        self,
        bbox: Optional[Tuple[float, float, float, float]] = None,
        out_w: int = 1000,
    ) -> bytes:
        return self.render_relief_png_with_etag(bbox=bbox, out_w=out_w)[0]

    # ---------------- Feld-Abruf & Caching ----------------

    def _convert_raw_values(
        self,
        raw_param: str,
        arr: np.ndarray,
        hsurf_grid: Optional[np.ndarray] = None,
    ) -> np.ndarray:
        out = arr.astype(np.float32, copy=False)
        if raw_param in ("T_2M", "TMAX_2M", "TMIN_2M", "TMAX_2M_24H", "TMIN_2M_24H"):
            return out - np.float32(273.15)
        if raw_param == "H_SNOW":
            return out * np.float32(100.0)
        if raw_param == "SNOWLMT":
            cleaned = np.where(out < -500.0, np.nan, out)
            cleaned = np.where(np.isfinite(cleaned) & (cleaned < 0.0), 0.0, cleaned)
            return cleaned.astype(np.float32)
        if raw_param == "HZEROCL":
            fallback = np.maximum(0.0, hsurf_grid).astype(np.float32) if hsurf_grid is not None else np.float32(0.0)
            cleaned = np.where(np.isfinite(out) & (out < -500.0), fallback, out)
            cleaned = np.where(np.isfinite(cleaned) & (cleaned < 0.0), 0.0, cleaned)
            return cleaned.astype(np.float32)
        if raw_param in ("FRZ_RAIN", "SNOW_TOT", "TOT_PREC"):
            return np.where(np.isfinite(out) & (out < 0.0), 0.0, out).astype(np.float32)
        if raw_param in ("VMAX_10M", "VMAX_10M_1H", "VMAX_10M_6H", "VMAX_10M_24H"):
            cleaned = np.where(np.isfinite(out) & (out < 0.0), 0.0, out)
            return (cleaned * np.float32(3.6)).astype(np.float32)
        if raw_param == "CLCT":
            return np.clip(out, 0.0, 100.0).astype(np.float32)
        return out

    def _is_det_sun_1h_cached(self, run_id: str, sub_h: int, files_set: Optional[set] = None) -> bool:
        name = f"det_SUN_1H_h{int(sub_h):02d}.npy"
        if files_set is not None:
            return name in files_set
        return (self._run_dir(run_id) / name).exists()

    def _ensure_det_sun_1h_hours(
        self,
        run_id: str,
        sub_hours: Sequence[int],
        enforce_cache: bool = True,
        progress_cb: Optional[Any] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> Dict[int, np.ndarray]:
        req_hours = sorted({int(sh) for sh in sub_hours if int(sh) >= 1})
        out: Dict[int, np.ndarray] = {}
        missing: List[int] = []
        run_dir = self._run_dir(run_id)
        for sh in req_hours:
            mem = self._get_det_mem(run_id, "SUN_1H", sh)
            if mem is not None:
                out[sh] = mem
            else:
                path = run_dir / f"det_SUN_1H_h{sh:02d}.npy"
                if path.exists():
                    arr = _safe_load_npy(path)
                    if arr is not None:
                        self._put_det_mem(run_id, "SUN_1H", sh, arr)
                        out[sh] = arr
                    else:
                        missing.append(sh)
                else:
                    missing.append(sh)

        if not missing:
            return out

        lock = self._get_lock(f"sun1h:{run_id}")
        _acquire_lock_cancellable(lock, cancel_event)
        try:
            still_missing: List[int] = []
            for sh in missing:
                mem = self._get_det_mem(run_id, "SUN_1H", sh)
                if mem is not None:
                    out[sh] = mem
                else:
                    path = run_dir / f"det_SUN_1H_h{sh:02d}.npy"
                    if path.exists():
                        arr = _safe_load_npy(path)
                        if arr is not None:
                            self._put_det_mem(run_id, "SUN_1H", sh, arr)
                            out[sh] = arr
                        else:
                            still_missing.append(sh)
                    else:
                        still_missing.append(sh)

            if not still_missing:
                return out

            grid = self.ensure_grid_cache(run_id=run_id)
            valid_mask = grid["valid_mask"]
            idx_grid = grid["idx_grid"]
            hsurf_grid = grid["hsurf_grid"]
            lat2d, lon2d = np.meshgrid(LATS, LONS, indexing="ij")
            run_dt = parse_run_dt(run_id)

            solar_cache: Dict[int, Tuple[np.ndarray, np.ndarray]] = {}
            daylight_missing: List[int] = []
            zeros = np.where(valid_mask, 0.0, np.nan).astype(np.float32)

            for sh in still_missing:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("Preload abgebrochen")
                f_a, cs_h, max_elev = compute_solar_clearsky_hour(
                    lat2d, lon2d, hsurf_grid, run_dt + dt.timedelta(hours=sh)
                )
                if max_elev < 0.5:
                    path = run_dir / f"det_SUN_1H_h{sh:02d}.npy"
                    _atomic_save_npy(path, zeros)
                    self._put_det_mem(run_id, "SUN_1H", sh, zeros)
                    out[sh] = zeros
                    if progress_cb is not None:
                        progress_cb(sh)
                else:
                    solar_cache[sh] = (f_a, cs_h)
                    daylight_missing.append(sh)

            if daylight_missing:
                req_asw = sorted({sh for sh in daylight_missing} | {sh - 1 for sh in daylight_missing if sh > 1})
                asw_map: Dict[int, np.ndarray] = {0: zeros}
                to_fetch_asw: List[int] = []
                for k in req_asw:
                    hit = self._get_det_mem(run_id, "ASWDIR_S", k)
                    if hit is not None:
                        asw_map[k] = hit
                    else:
                        to_fetch_asw.append(k)

                if to_fetch_asw:
                    r_enc = urllib.parse.quote(run_id, safe="")

                    def _fetch_asw(k: int) -> Tuple[int, np.ndarray]:
                        if cancel_event is not None and cancel_event.is_set():
                            raise InterruptedError("Preload abgebrochen")
                        url = f"{DWD_NWP_BASE}/{self.model_slug_det}/p/ASWDIR_S/r/{r_enc}/s/PT{k:03d}H00M.grib2"
                        vals = decode_grib_message(
                            http_get_bytes(url, timeout=20, retries=3, cancel_event=cancel_event)
                        )
                        reg = np.where(valid_mask, vals[idx_grid], np.nan).astype(np.float32)
                        reg = np.where(np.isfinite(reg) & (reg < 0.0), 0.0, reg).astype(np.float32)
                        return k, reg

                    pool = concurrent.futures.ThreadPoolExecutor(
                        max_workers=min(DEFAULT_DOWNLOAD_WORKERS, len(to_fetch_asw))
                    )
                    cancelled = False
                    futs = [pool.submit(_fetch_asw, k) for k in to_fetch_asw]
                    try:
                        for fut in _iter_completed_cancellable(futs, cancel_event):
                            k, reg = fut.result()
                            asw_map[k] = reg
                            self._put_det_mem(run_id, "ASWDIR_S", k, reg)
                    except InterruptedError:
                        cancelled = True
                        for pending in futs:
                            pending.cancel()
                        raise
                    except Exception:
                        for pending in futs:
                            pending.cancel()
                        raise
                    finally:
                        _shutdown_pool(pool, cancel_event, cancelled)

                for sh in daylight_missing:
                    if cancel_event is not None and cancel_event.is_set():
                        raise InterruptedError("Preload abgebrochen")
                    f_a, cs_h = solar_cache[sh]
                    sun_1h = compute_sun_1h_from_aswdir(
                        asw_map[sh - 1], asw_map[sh], sh, valid_mask, f_a, cs_h
                    )
                    path = run_dir / f"det_SUN_1H_h{sh:02d}.npy"
                    _atomic_save_npy(path, sun_1h)
                    self._put_det_mem(run_id, "SUN_1H", sh, sun_1h)
                    out[sh] = sun_1h
                    if progress_cb is not None:
                        progress_cb(sh)

            if enforce_cache:
                self.enforce_cache_limit(keep_run_id=run_id)
        finally:
            lock.release()
        return out

    def _is_eps_sun_1h_cached(self, run_id: str, sub_h: int, files_set: Optional[set] = None) -> bool:
        return eps_cache_exists(self._run_dir(run_id), f"eps_SUN_1H_h{int(sub_h):02d}", files_set=files_set)

    def _ensure_eps_sun_1h_hours(
        self,
        run_id: str,
        sub_hours: Sequence[int],
        workers: Optional[int] = None,
        cancel_event: Optional[threading.Event] = None,
        progress_cb: Optional[Any] = None,
        hour_done_cb: Optional[Any] = None,
        enforce_cache: bool = True,
        return_arrays: bool = True,
    ) -> Dict[int, np.ndarray]:
        req_hours = sorted({int(sh) for sh in sub_hours if int(sh) >= 1})
        out: Dict[int, np.ndarray] = {}
        missing: List[int] = []
        run_dir = self._run_dir(run_id)
        for sh in req_hours:
            if not return_arrays and self._is_eps_sun_1h_cached(run_id, sh):
                continue
            mem = self._get_eps_raw_mem(run_id, "SUN_1H", sh)
            if mem is not None:
                if return_arrays:
                    out[sh] = mem
            else:
                cached = load_eps_stack(run_dir, f"eps_SUN_1H_h{sh:02d}")
                if cached is not None:
                    if return_arrays:
                        self._put_eps_raw_mem(run_id, "SUN_1H", sh, cached)
                        out[sh] = cached
                else:
                    missing.append(sh)

        if not missing:
            return out

        grid = self.ensure_grid_cache(run_id=run_id)
        valid_mask = grid["valid_mask"]
        idx_grid = grid["idx_grid"]
        hsurf_grid = grid["hsurf_grid"]
        lat2d, lon2d = np.meshgrid(LATS, LONS, indexing="ij")
        run_dt = parse_run_dt(run_id)

        solar_cache: Dict[int, Tuple[np.ndarray, np.ndarray]] = {}
        daylight_missing: List[int] = []
        zeros_3d = np.broadcast_to(
            np.where(valid_mask, 0.0, np.nan).astype(np.float32),
            (20, NY, NX),
        ).copy()

        saved_any = False
        try:
            for sh in missing:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("Preload abgebrochen")
                f_a, cs_h, max_elev = compute_solar_clearsky_hour(
                    lat2d, lon2d, hsurf_grid, run_dt + dt.timedelta(hours=sh)
                )
                if max_elev < 0.5:
                    h_lock = self._get_lock(f"eps_sun1h:{run_id}:{sh}")
                    _acquire_lock_cancellable(h_lock, cancel_event)
                    try:
                        cached = load_eps_stack(run_dir, f"eps_SUN_1H_h{sh:02d}")
                        if cached is not None:
                            sun_1h = cached
                        else:
                            save_eps_stack(run_dir, f"eps_SUN_1H_h{sh:02d}", zeros_3d)
                            saved_any = True
                            sun_1h = zeros_3d
                        if return_arrays:
                            self._put_eps_raw_mem(run_id, "SUN_1H", sh, sun_1h)
                            out[sh] = sun_1h
                    finally:
                        h_lock.release()
                    if hour_done_cb is not None:
                        hour_done_cb(sh)
                else:
                    solar_cache[sh] = (f_a, cs_h)
                    daylight_missing.append(sh)

            if daylight_missing:
                req_asw = sorted({sh for sh in daylight_missing} | {sh - 1 for sh in daylight_missing if sh > 1})
                asw_refcount: Dict[int, int] = {}
                for sh in daylight_missing:
                    asw_refcount[sh] = asw_refcount.get(sh, 0) + 1
                    if sh - 1 > 0:
                        asw_refcount[sh - 1] = asw_refcount.get(sh - 1, 0) + 1
                asw_map: Dict[int, np.ndarray] = {0: zeros_3d}
                to_fetch_asw: List[int] = []
                for k in req_asw:
                    hit = self._get_eps_asw_mem(run_id, k)
                    if hit is not None:
                        asw_map[k] = hit
                    else:
                        to_fetch_asw.append(k)

                remaining_daylight = list(daylight_missing)

                def _save_ready_hours() -> None:
                    nonlocal saved_any
                    still_pending: List[int] = []
                    for sh in remaining_daylight:
                        if (sh - 1) in asw_map and sh in asw_map:
                            if cancel_event is not None and cancel_event.is_set():
                                raise InterruptedError("Preload abgebrochen")
                            h_lock = self._get_lock(f"eps_sun1h:{run_id}:{sh}")
                            _acquire_lock_cancellable(h_lock, cancel_event)
                            try:
                                cached = load_eps_stack(run_dir, f"eps_SUN_1H_h{sh:02d}")
                                if cached is not None:
                                    sun_1h = cached
                                else:
                                    f_a, cs_h = solar_cache[sh]
                                    sun_1h = compute_sun_1h_from_aswdir(
                                        asw_map[sh - 1], asw_map[sh], sh, valid_mask, f_a, cs_h
                                    )
                                    save_eps_stack(run_dir, f"eps_SUN_1H_h{sh:02d}", sun_1h)
                                    saved_any = True
                                if return_arrays:
                                    self._put_eps_raw_mem(run_id, "SUN_1H", sh, sun_1h)
                                    out[sh] = sun_1h
                            finally:
                                h_lock.release()
                            for ref_k in (sh - 1, sh):
                                if ref_k > 0 and ref_k in asw_refcount:
                                    asw_refcount[ref_k] -= 1
                                    if asw_refcount[ref_k] <= 0:
                                        asw_map.pop(ref_k, None)
                            if hour_done_cb is not None:
                                hour_done_cb(sh)
                        else:
                            still_pending.append(sh)
                    remaining_daylight[:] = still_pending

                _save_ready_hours()

                if to_fetch_asw and remaining_daylight:
                    t0 = time.time()
                    r_enc = urllib.parse.quote(run_id, safe="")
                    asw_classic_urls = (
                        resolve_dwd_classic_eps_urls(
                            self.model_slug_eps, run_id, "ASWDIR_S", cancel_event=cancel_event
                        )
                        if self.use_classic_eps
                        else {}
                    )
                    has_classic_asw = any(k in asw_classic_urls for k in to_fetch_asw)
                    eff_workers = max(1, min(40, int(EPS_GUST_DOWNLOAD_WORKERS if workers is None else workers)))
                    total_jobs = len(to_fetch_asw) * 20
                    done_jobs = 0
                    classic_steps = 0
                    prog_lock = threading.Lock()
                    dl_pool = concurrent.futures.ThreadPoolExecutor(max_workers=eff_workers)
                    coord_w = min(4 if has_classic_asw else 2, len(to_fetch_asw))
                    coord = concurrent.futures.ThreadPoolExecutor(max_workers=coord_w)
                    cancelled = False
                    step_futs: List[concurrent.futures.Future[Any]] = []

                    def _fetch_eps_asw(m: int, k: int) -> Tuple[int, np.ndarray]:
                        if cancel_event is not None and cancel_event.is_set():
                            raise InterruptedError("Preload abgebrochen")
                        url = f"{DWD_NWP_BASE}/{self.model_slug_eps}/p/ASWDIR_S/r/{r_enc}/e/{m:02d}/s/PT{k:03d}H00M.grib2"
                        vals = decode_grib_message(
                            http_get_bytes(url, timeout=20, retries=3, cancel_event=cancel_event)
                        )
                        reg = np.where(valid_mask, vals[idx_grid], np.nan).astype(np.float32)
                        reg = np.where(np.isfinite(reg) & (reg < 0.0), 0.0, reg).astype(np.float32)
                        return m - 1, reg

                    def _fetch_asw_step(k: int) -> Tuple[int, np.ndarray]:
                        nonlocal done_jobs, classic_steps
                        asw_lock = self._get_lock(f"eps_asw:{run_id}:{k}")
                        _acquire_lock_cancellable(asw_lock, cancel_event)
                        try:
                            hit = self._get_eps_asw_mem(run_id, k)
                            if hit is not None:
                                with prog_lock:
                                    done_jobs += 20
                                    if progress_cb is not None:
                                        progress_cb(min(done_jobs, total_jobs), total_jobs)
                                return k, hit
                            # Fast-Path: alle 20 Member aus 1 .grib2.bz2-Datei (20x weniger HTTP-Requests)
                            if k in asw_classic_urls:
                                c_arr = fetch_dwd_classic_eps_step(
                                    self.model_slug_eps,
                                    run_id,
                                    "ASWDIR_S",
                                    k,
                                    idx_grid,
                                    valid_mask,
                                    expected_members=20,
                                    cancel_event=cancel_event,
                                    split_across_workers=(len(to_fetch_asw) <= 2),
                                )
                                if c_arr is not None:
                                    arr = np.where(np.isfinite(c_arr) & (c_arr < 0.0), 0.0, c_arr).astype(np.float32)
                                    self._put_eps_asw_mem(run_id, k, arr)
                                    with prog_lock:
                                        classic_steps += 1
                                        done_jobs += 20
                                        if progress_cb is not None:
                                            progress_cb(min(done_jobs, total_jobs), total_jobs)
                                    return k, arr
                            arr = np.full((20, NY, NX), np.nan, dtype=np.float32)
                            m_futs = [dl_pool.submit(_fetch_eps_asw, m, k) for m in range(1, 21)]
                            try:
                                for fut in _iter_completed_cancellable(m_futs, cancel_event):
                                    m_idx, reg = fut.result()
                                    arr[m_idx] = reg
                                    with prog_lock:
                                        done_jobs += 1
                                        if progress_cb is not None and (done_jobs % 10 == 0 or done_jobs == total_jobs):
                                            progress_cb(done_jobs, total_jobs)
                            except Exception:
                                for pending in m_futs:
                                    pending.cancel()
                                raise
                            if cancel_event is not None and cancel_event.is_set():
                                raise InterruptedError("Preload abgebrochen")
                            self._put_eps_asw_mem(run_id, k, arr)
                            return k, arr
                        finally:
                            asw_lock.release()

                    try:
                        step_futs = [coord.submit(_fetch_asw_step, k) for k in to_fetch_asw]
                        for fut in _iter_completed_cancellable(step_futs, cancel_event):
                            k, arr = fut.result()
                            asw_map[k] = arr
                            _save_ready_hours()
                        src_note = f" [{classic_steps}/{len(to_fetch_asw)} Multi-Member-Bündel]" if classic_steps else ""
                        print(
                            f"[{self.model_label_eps}] ASWDIR_S {len(to_fetch_asw)} Std.{src_note} geladen in {time.time() - t0:.1f} s",
                            flush=True,
                        )
                    except InterruptedError:
                        cancelled = True
                        for pending in step_futs:
                            pending.cancel()
                        raise
                    except Exception:
                        for pending in step_futs:
                            pending.cancel()
                        raise
                    finally:
                        _shutdown_pool(coord, cancel_event, cancelled)
                        _shutdown_pool(dl_pool, cancel_event, cancelled)
        finally:
            if saved_any:
                if enforce_cache and not (cancel_event is not None and cancel_event.is_set()):
                    self.enforce_cache_limit(keep_run_id=run_id)
        return out

    def _is_det_vmax_1h_cached(self, run_id: str, sub_h: int, files_set: Optional[set] = None) -> bool:
        name = f"det_VMAX_10M_1H_h{int(sub_h):02d}.npy"
        if files_set is not None:
            return name in files_set
        return (self._run_dir(run_id) / name).exists()

    def _get_det_vmax_1h(self, run_id: str, sub_h: int, enforce_cache: bool = True) -> np.ndarray:
        h = int(sub_h)
        mem = self._get_det_mem(run_id, "VMAX_10M_1H", h)
        if mem is not None:
            return mem
        path = self._run_dir(run_id) / f"det_VMAX_10M_1H_h{h:02d}.npy"
        if path.exists():
            arr = _safe_load_npy(path)
            if arr is not None:
                self._put_det_mem(run_id, "VMAX_10M_1H", h, arr)
                return arr
        lock = self._get_lock(f"det:{run_id}:VMAX_10M_1H:{h}")
        with lock:
            mem = self._get_det_mem(run_id, "VMAX_10M_1H", h)
            if mem is not None:
                return mem
            if path.exists():
                arr = _safe_load_npy(path)
                if arr is not None:
                    self._put_det_mem(run_id, "VMAX_10M_1H", h, arr)
                    return arr
            grid = self.ensure_grid_cache(run_id=run_id)
            r_enc = urllib.parse.quote(run_id, safe="")
            url = f"{DWD_NWP_BASE}/{self.model_slug_det}/p/VMAX_10M/r/{r_enc}/s/PT{h:03d}H00M.grib2"
            vals = decode_grib_message(http_get_bytes(url, timeout=15, retries=2))
            regridded = np.where(grid["valid_mask"], vals[grid["idx_grid"]], np.nan).astype(np.float32)
            conv = np.round(self._convert_raw_values("VMAX_10M_1H", regridded), 1).astype(np.float32)
            _atomic_save_npy(path, conv)
            self._put_det_mem(run_id, "VMAX_10M_1H", h, conv)
            if enforce_cache:
                self.enforce_cache_limit(keep_run_id=run_id)
            return conv

    def get_det_grid(self, run_id: str, raw_param: str, hour: int, enforce_cache: bool = True) -> np.ndarray:
        if raw_param == "SUN_1H":
            if int(hour) <= 0:
                return np.full((NY, NX), np.nan, dtype=np.float32)
            return self._ensure_det_sun_1h_hours(run_id, [int(hour)], enforce_cache=enforce_cache)[int(hour)]
        if raw_param in ("SUN_6H", "SUN_12H"):
            win_h = 6 if raw_param == "SUN_6H" else 12
            h = int(hour)
            if h <= 0:
                return np.full((NY, NX), np.nan, dtype=np.float32)
            mem = self._get_det_mem(run_id, raw_param, h)
            if mem is not None:
                return mem
            sub_hours = _window_sub_hours(h, win_h)
            sun_map = self._ensure_det_sun_1h_hours(run_id, sub_hours, enforce_cache=enforce_cache)
            stack = np.stack([sun_map[sh] for sh in sub_hours], axis=0)
            total = np.sum(stack, axis=0)
            max_h = np.float32(min(win_h, h))
            total = np.where(np.isfinite(total), np.clip(total, 0.0, max_h), np.nan).astype(np.float32)
            total = np.round(total, 1).astype(np.float32)
            self._put_det_mem(run_id, raw_param, h, total)
            return total
        if raw_param == "VMAX_10M_1H":
            if int(hour) <= 0:
                return np.full((NY, NX), np.nan, dtype=np.float32)
            return self._get_det_vmax_1h(run_id, hour, enforce_cache=enforce_cache)
        if raw_param in ("TMAX_2M_24H", "TMIN_2M_24H"):
            h = int(hour)
            if h <= 0:
                return np.full((NY, NX), np.nan, dtype=np.float32)
            mem = self._get_det_mem(run_id, raw_param, h)
            if mem is not None:
                return mem
            dwd_p = "TMAX_2M" if raw_param == "TMAX_2M_24H" else "TMIN_2M"
            sub_hours = _temp24h_sub_hours(h)
            lead_hours = _temp24h_leading_hours(h)
            missing = [k for k in sub_hours if not self.is_raw_det_cached(run_id, dwd_p, k)]
            missing_lead = [k for k in lead_hours if not self.is_raw_det_cached(run_id, "T_2M", k)]
            if missing or missing_lead:
                tasks = [(dwd_p, k) for k in missing] + [("T_2M", k) for k in missing_lead]
                if len(tasks) == 1:
                    self.get_det_grid(run_id, tasks[0][0], tasks[0][1], enforce_cache=False)
                else:
                    with concurrent.futures.ThreadPoolExecutor(
                        max_workers=min(DEFAULT_DOWNLOAD_WORKERS, len(tasks))
                    ) as pool:
                        for fut in [pool.submit(self.get_det_grid, run_id, tp, tk, False) for tp, tk in tasks]:
                            fut.result()
                if enforce_cache:
                    self.enforce_cache_limit(keep_run_id=run_id)
            arrs = [self.get_det_grid(run_id, dwd_p, k, enforce_cache=False) for k in sub_hours]
            arrs.extend(self.get_det_grid(run_id, "T_2M", k, enforce_cache=False) for k in lead_hours)
            combined = (np.fmax.reduce(arrs) if raw_param == "TMAX_2M_24H" else np.fmin.reduce(arrs)).astype(np.float32)
            self._put_det_mem(run_id, raw_param, h, combined)
            return combined
        if raw_param in ("VMAX_10M_6H", "VMAX_10M_24H"):
            if int(hour) <= 0:
                return np.full((NY, NX), np.nan, dtype=np.float32)
            mem = self._get_det_mem(run_id, raw_param, hour)
            if mem is not None:
                return mem
            sub_hours = _gust6h_sub_hours(hour) if raw_param == "VMAX_10M_6H" else _window_sub_hours(hour, 24)
            missing = [sh for sh in sub_hours if not self._is_det_vmax_1h_cached(run_id, sh)]
            if missing:
                if len(missing) == 1:
                    self._get_det_vmax_1h(run_id, missing[0], enforce_cache=False)
                else:
                    with concurrent.futures.ThreadPoolExecutor(
                        max_workers=min(DEFAULT_DOWNLOAD_WORKERS, len(missing))
                    ) as pool:
                        futs = [pool.submit(self._get_det_vmax_1h, run_id, sh, False) for sh in missing]
                        for fut in futs:
                            fut.result()
                if enforce_cache:
                    self.enforce_cache_limit(keep_run_id=run_id)
            arrs = [self._get_det_vmax_1h(run_id, sh, enforce_cache=False) for sh in sub_hours]
            combined = np.fmax.reduce(arrs).astype(np.float32)
            self._put_det_mem(run_id, raw_param, hour, combined)
            return combined

        mem = self._get_det_mem(run_id, raw_param, hour)
        if mem is not None:
            return mem

        path = self._run_dir(run_id) / f"det_{raw_param}_h{hour:02d}.npy"
        if path.exists():
            arr = _safe_load_npy(path)
            if arr is not None:
                self._put_det_mem(run_id, raw_param, hour, arr)
                return arr

        lock = self._get_lock(f"det:{run_id}:{raw_param}:{hour}")
        with lock:
            mem = self._get_det_mem(run_id, raw_param, hour)
            if mem is not None:
                return mem
            if path.exists():
                arr = _safe_load_npy(path)
                if arr is not None:
                    self._put_det_mem(run_id, raw_param, hour, arr)
                    return arr
            grid = self.ensure_grid_cache(run_id=run_id)

            # Akkumulierte Niederschlagsfelder bei +00h sind physikalisch immer 0.0 -> kein Download nötig
            if raw_param in ("TOT_PREC", "SNOW_TOT", "FRZ_RAIN") and hour == 0:
                zeros = np.where(grid["valid_mask"], 0.0, np.nan).astype(np.float32)
                _atomic_save_npy(path, zeros)
                self._put_det_mem(run_id, raw_param, hour, zeros)
                return zeros

            r_enc = urllib.parse.quote(run_id, safe="")
            if raw_param == "SNOW_TOT":
                u_gsp = f"{DWD_NWP_BASE}/{self.model_slug_det}/p/SNOW_GSP/r/{r_enc}/s/PT{hour:03d}H00M.grib2"
                u_con = f"{DWD_NWP_BASE}/{self.model_slug_det}/p/SNOW_CON/r/{r_enc}/s/PT{hour:03d}H00M.grib2"
                def _fg() -> np.ndarray:
                    return decode_grib_message_indexed(http_get_bytes(u_gsp, 15, 2), grid["idx_grid"], grid["valid_mask"])
                def _fc() -> np.ndarray:
                    return decode_grib_message_indexed(http_get_bytes(u_con, 15, 2), grid["idx_grid"], grid["valid_mask"])
                v_gsp = _fg()
                v_con = _fc()
                fin_g = np.isfinite(v_gsp)
                fin_c = np.isfinite(v_con)
                regridded = np.where(
                    fin_g | fin_c,
                    np.nan_to_num(v_gsp, nan=0.0) + np.nan_to_num(v_con, nan=0.0),
                    np.nan,
                ).astype(np.float32)
            else:
                url = f"{DWD_NWP_BASE}/{self.model_slug_det}/p/{raw_param}/r/{r_enc}/s/PT{hour:03d}H00M.grib2"
                raw = http_get_bytes(url, timeout=15, retries=2)
                regridded = decode_grib_message_indexed(raw, grid["idx_grid"], grid["valid_mask"])
            conv_raw = self._convert_raw_values(raw_param, regridded, hsurf_grid=grid["hsurf_grid"])
            decs = 1 if raw_param in ("SNOWLMT", "HZEROCL", "CLCT") else 2
            conv = np.round(conv_raw, decs).astype(np.float32)
            _atomic_save_npy(path, conv)
            self._put_det_mem(run_id, raw_param, hour, conv)
            if enforce_cache:
                self.enforce_cache_limit(keep_run_id=run_id)
            return conv

    def get_eps_grid(
        self,
        run_id: str,
        raw_param: str,
        hour: int,
        workers: Optional[int] = None,
        cancel_event: Optional[threading.Event] = None,
        progress_cb: Optional[Any] = None,
        pool: Optional[concurrent.futures.ThreadPoolExecutor] = None,
        submit_lock: Optional[threading.Lock] = None,
        enforce_cache: bool = True,
        gust_fast: bool = False,
        allow_fast_fallback: bool = True,
    ) -> np.ndarray:
        if raw_param == "SUN_1H":
            if int(hour) <= 0:
                return np.full((20, NY, NX), np.nan, dtype=np.float32)
            return self._ensure_eps_sun_1h_hours(
                run_id,
                [int(hour)],
                workers=workers,
                cancel_event=cancel_event,
                progress_cb=progress_cb,
                enforce_cache=enforce_cache,
            )[int(hour)]
        if raw_param in ("SUN_6H", "SUN_12H"):
            win_h = 6 if raw_param == "SUN_6H" else 12
            h = int(hour)
            if h <= 0:
                return np.full((20, NY, NX), np.nan, dtype=np.float32)
            mem = self._get_eps_raw_mem(run_id, raw_param, h)
            if mem is not None:
                return mem
            sub_hours = _window_sub_hours(h, win_h)
            sun_map = self._ensure_eps_sun_1h_hours(
                run_id,
                sub_hours,
                workers=workers,
                cancel_event=cancel_event,
                progress_cb=progress_cb,
                enforce_cache=enforce_cache,
            )
            stack = np.stack([sun_map[sh] for sh in sub_hours], axis=0)
            total = np.sum(stack, axis=0)
            max_h = np.float32(min(win_h, h))
            total = np.where(np.isfinite(total), np.clip(total, 0.0, max_h), np.nan).astype(np.float32)
            total = np.round(total, 1).astype(np.float32)
            self._put_eps_raw_mem(run_id, raw_param, h, total)
            return total
        if raw_param in ("TMAX_2M_24H", "TMIN_2M_24H"):
            h = int(hour)
            if h <= 0:
                return np.full((20, NY, NX), np.nan, dtype=np.float32)
            mem = self._get_eps_raw_mem(run_id, raw_param, h)
            if mem is not None:
                return mem
            dwd_p = "TMAX_2M" if raw_param == "TMAX_2M_24H" else "TMIN_2M"
            sub_hours = _temp24h_sub_hours(h)
            lead_hours = _temp24h_leading_hours(h)
            missing = [k for k in sub_hours if not self.is_raw_eps_cached(run_id, dwd_p, k)]
            missing_lead = [k for k in lead_hours if not self.is_raw_eps_cached(run_id, "T_2M", k)]
            for k in missing:
                self.get_eps_grid(
                    run_id,
                    dwd_p,
                    k,
                    workers=workers,
                    cancel_event=cancel_event,
                    progress_cb=progress_cb,
                    pool=pool,
                    submit_lock=submit_lock,
                    enforce_cache=False,
                )
            for k in missing_lead:
                self.get_eps_grid(
                    run_id,
                    "T_2M",
                    k,
                    workers=workers,
                    cancel_event=cancel_event,
                    progress_cb=progress_cb,
                    pool=pool,
                    submit_lock=submit_lock,
                    enforce_cache=False,
                )
            if (missing or missing_lead) and enforce_cache:
                self.enforce_cache_limit(keep_run_id=run_id)
            arrs = [self.get_eps_grid(run_id, dwd_p, k, enforce_cache=False) for k in sub_hours]
            arrs.extend(self.get_eps_grid(run_id, "T_2M", k, enforce_cache=False) for k in lead_hours)
            combined = (np.fmax.reduce(arrs) if raw_param == "TMAX_2M_24H" else np.fmin.reduce(arrs)).astype(np.float32)
            self._put_eps_raw_mem(run_id, raw_param, h, combined)
            return combined
        if raw_param == "VMAX_10M_24H":
            h = int(hour)
            if h <= 0:
                return np.full((20, NY, NX), np.nan, dtype=np.float32)
            sub_hours = _gust24h_eps_sub_hours(h)
            use_fast = bool(
                gust_fast and not all(self.is_raw_eps_cached(run_id, "VMAX_10M_6H", k, gust_fast=False, allow_fast_fallback=False) for k in sub_hours)
            )
            cache_rp = "VMAX_10M_24H_FAST" if use_fast else "VMAX_10M_24H"
            mem = self._get_eps_raw_mem(run_id, cache_rp, h)
            if mem is not None:
                return mem
            arrs = [
                self.get_eps_grid(
                    run_id,
                    "VMAX_10M_6H",
                    k,
                    workers=workers,
                    cancel_event=cancel_event,
                    progress_cb=progress_cb,
                    pool=pool,
                    submit_lock=submit_lock,
                    enforce_cache=False,
                    gust_fast=gust_fast,
                )
                for k in sub_hours
            ]
            if enforce_cache:
                self.enforce_cache_limit(keep_run_id=run_id)
            combined = np.fmax.reduce(arrs).astype(np.float32)
            self._put_eps_raw_mem(run_id, cache_rp, h, combined)
            return combined
        if raw_param in ("VMAX_10M_6H", "VMAX_10M_1H") and int(hour) <= 0:
            return np.full((20, NY, NX), np.nan, dtype=np.float32)

        use_fast_gust = bool(raw_param == "VMAX_10M_6H" and gust_fast)
        run_dir = self._run_dir(run_id)
        if raw_param == "VMAX_10M_6H":
            # Exakt gecachten 6h-Stack immer bevorzugen
            exact_mem = self._get_eps_raw_mem(run_id, raw_param, hour)
            if exact_mem is not None:
                return exact_mem
            exact_cached = load_eps_stack(run_dir, f"eps_{raw_param}_h{hour:02d}")
            if exact_cached is not None:
                self._put_eps_raw_mem(run_id, raw_param, hour, exact_cached)
                return exact_cached
            # Automatischer Fallback auf bereits gecachten 2h-Schnellmodus (z. B. aus Cloud-Cache)
            if not use_fast_gust and allow_fast_fallback:
                fast_mem = self._get_eps_raw_mem(run_id, "VMAX_10M_6H_FAST", hour)
                if fast_mem is not None:
                    return fast_mem
                fast_cached = load_eps_stack(run_dir, f"eps_VMAX_10M_6H_FAST_h{hour:02d}")
                if fast_cached is not None:
                    self._put_eps_raw_mem(run_id, "VMAX_10M_6H_FAST", hour, fast_cached)
                    return fast_cached

        cache_rp = "VMAX_10M_6H_FAST" if use_fast_gust else raw_param
        mem = self._get_eps_raw_mem(run_id, cache_rp, hour)
        if mem is not None:
            return mem

        stem = f"eps_{cache_rp}_h{hour:02d}"
        cached = load_eps_stack(run_dir, stem)
        if cached is not None:
            self._put_eps_raw_mem(run_id, cache_rp, hour, cached)
            return cached

        lock = self._get_lock(f"eps:{run_id}:{cache_rp}:{hour}")
        _acquire_lock_cancellable(lock, cancel_event)
        try:
            if use_fast_gust:
                exact_mem = self._get_eps_raw_mem(run_id, raw_param, hour)
                if exact_mem is not None:
                    return exact_mem
                exact_cached = load_eps_stack(run_dir, f"eps_{raw_param}_h{hour:02d}")
                if exact_cached is not None:
                    self._put_eps_raw_mem(run_id, raw_param, hour, exact_cached)
                    return exact_cached
            mem = self._get_eps_raw_mem(run_id, cache_rp, hour)
            if mem is not None:
                return mem
            cached = load_eps_stack(run_dir, stem)
            if cached is not None:
                self._put_eps_raw_mem(run_id, cache_rp, hour, cached)
                return cached
            grid = self.ensure_grid_cache(run_id=run_id)

            # Akkumulierte Felder bei +00h sind physikalisch immer 0.0 -> kein Download nötig
            if raw_param in ("TOT_PREC", "SNOW_TOT") and hour == 0:
                zeros = np.broadcast_to(
                    np.where(grid["valid_mask"], 0.0, np.nan).astype(np.float32),
                    (20, NY, NX),
                ).copy()
                save_eps_stack(run_dir, stem, zeros)
                self._put_eps_raw_mem(run_id, raw_param, hour, zeros)
                return zeros

            r_enc = urllib.parse.quote(run_id, safe="")
            idx_grid = grid["idx_grid"]
            valid_mask = grid["valid_mask"]
            default_w = EPS_GUST_DOWNLOAD_WORKERS if raw_param == "VMAX_10M_6H" else DEFAULT_DOWNLOAD_WORKERS
            eff_workers = max(1, min(40, int(default_w if workers is None else workers)))
            stack = np.full((20, NY, NX), np.nan, dtype=np.float32)
            t0 = time.time()

            own_pool = pool is None
            use_pool = concurrent.futures.ThreadPoolExecutor(max_workers=eff_workers) if own_pool else pool
            assert use_pool is not None

            def _submit_all(fn: Any, items: Sequence[Any]) -> List[concurrent.futures.Future[Any]]:
                if submit_lock is not None:
                    with submit_lock:
                        return [use_pool.submit(fn, *args) for args in items]
                return [use_pool.submit(fn, *args) for args in items]

            def _cancel_all(futs: Sequence[concurrent.futures.Future[Any]]) -> None:
                for pending in futs:
                    pending.cancel()

            futs: List[concurrent.futures.Future[Any]] = []
            cancelled = False
            used_classic = False
            try:
                if raw_param == "VMAX_10M_1H":
                    classic_raw = (
                        fetch_dwd_classic_eps_step(
                            self.model_slug_eps,
                            run_id,
                            "VMAX_10M",
                            hour,
                            idx_grid,
                            valid_mask,
                            expected_members=20,
                            cancel_event=cancel_event,
                            split_across_workers=own_pool,
                        )
                        if self.use_classic_eps
                        else None
                    )
                    if classic_raw is not None:
                        used_classic = True
                        stack = np.round(self._convert_raw_values(raw_param, classic_raw), 1).astype(np.float32)
                        stack[:, ~valid_mask] = np.nan
                    else:
                        def fetch_gust1h_member(m: int) -> Tuple[int, np.ndarray]:
                            if cancel_event is not None and cancel_event.is_set():
                                raise InterruptedError("Preload abgebrochen")
                            url = f"{DWD_NWP_BASE}/{self.model_slug_eps}/p/VMAX_10M/r/{r_enc}/e/{m:02d}/s/PT{hour:03d}H00M.grib2"
                            vals = decode_grib_message(
                                http_get_bytes(url, timeout=20, retries=3, cancel_event=cancel_event)
                            )
                            reg = np.where(valid_mask, vals[idx_grid], np.nan).astype(np.float32)
                            return m - 1, np.round(self._convert_raw_values(raw_param, reg), 1).astype(np.float32)

                        done_g1 = 0
                        futs = _submit_all(fetch_gust1h_member, [(m,) for m in range(1, 21)])
                        for fut in _iter_completed_cancellable(futs, cancel_event):
                            idx, arr = fut.result()
                            stack[idx] = arr
                            done_g1 += 1
                            if progress_cb is not None and (done_g1 % 5 == 0 or done_g1 == 20):
                                progress_cb(done_g1, 20)
                elif raw_param == "VMAX_10M_6H":
                    sub_hours = _gust6h_sub_hours(hour, fast=use_fast_gust)
                    # Fast-Path: 3 bzw. 6 Multi-Member-.grib2.bz2-Dateien statt 60 bzw. 120 Einzel-Requests
                    classic_map = (
                        fetch_dwd_classic_eps_steps_batch(
                            self.model_slug_eps,
                            run_id,
                            "VMAX_10M",
                            sub_hours,
                            idx_grid,
                            valid_mask,
                            expected_members=20,
                            cancel_event=cancel_event,
                            pool=use_pool,
                            progress_cb=progress_cb,
                        )
                        if self.use_classic_eps
                        else None
                    )
                    if classic_map is not None:
                        used_classic = True
                        stack = np.fmax.reduce([classic_map[sh] for sh in sub_hours]).astype(np.float32)
                        np.maximum(stack, 0.0, out=stack)
                        stack *= np.float32(3.6)
                        np.round(stack, 1, out=stack)
                        stack[:, ~valid_mask] = np.nan
                    else:
                        jobs = [(m, sh) for sh in sub_hours for m in range(1, 21)]
                        total_jobs = len(jobs)
                        done_jobs = 0

                        def fetch_gust_part(m: int, sh: int) -> Tuple[int, np.ndarray]:
                            if cancel_event is not None and cancel_event.is_set():
                                raise InterruptedError("Preload abgebrochen")
                            url = f"{DWD_NWP_BASE}/{self.model_slug_eps}/p/VMAX_10M/r/{r_enc}/e/{m:02d}/s/PT{sh:03d}H00M.grib2"
                            reg_ms = decode_grib_message_indexed(
                                http_get_bytes(url, timeout=20, retries=3, cancel_event=cancel_event),
                                idx_grid,
                                valid_mask,
                            )
                            return m - 1, reg_ms

                        futs = _submit_all(fetch_gust_part, jobs)
                        for fut in _iter_completed_cancellable(futs, cancel_event):
                            idx, arr = fut.result()
                            np.fmax(stack[idx], arr, out=stack[idx])
                            done_jobs += 1
                            if progress_cb is not None and (done_jobs % 10 == 0 or done_jobs == total_jobs):
                                progress_cb(done_jobs, total_jobs)
                        np.maximum(stack, 0.0, out=stack)
                        stack *= np.float32(3.6)
                        np.round(stack, 1, out=stack)
                        stack[:, ~valid_mask] = np.nan
                elif raw_param == "SNOW_TOT":
                    if self.use_classic_eps:
                        fg_u = use_pool.submit(resolve_dwd_classic_eps_urls, self.model_slug_eps, run_id, "SNOW_GSP", cancel_event, hour)
                        fc_u = use_pool.submit(resolve_dwd_classic_eps_urls, self.model_slug_eps, run_id, "SNOW_CON", cancel_event, hour)
                        gsp_urls, con_urls = fg_u.result(), fc_u.result()
                    else:
                        gsp_urls, con_urls = {}, {}
                    classic_snow_ok = False
                    if hour in gsp_urls and hour in con_urls:
                        f_gsp = use_pool.submit(
                            fetch_dwd_classic_eps_step,
                            self.model_slug_eps, run_id, "SNOW_GSP", hour, idx_grid, valid_mask, 20, 0, cancel_event, False,
                            str(self.grid_cache_path), "idx_grid", "valid_mask",
                        )
                        f_con = use_pool.submit(
                            fetch_dwd_classic_eps_step,
                            self.model_slug_eps, run_id, "SNOW_CON", hour, idx_grid, valid_mask, 20, 0, cancel_event, False,
                            str(self.grid_cache_path), "idx_grid", "valid_mask",
                        )
                        futs = [f_gsp, f_con]
                        done_snow = [fut.result() for fut in _iter_completed_cancellable(futs, cancel_event)]
                        gsp_arr, con_arr = f_gsp.result(), f_con.result()
                        futs = []
                        if gsp_arr is not None and con_arr is not None:
                            fin_g = np.isfinite(gsp_arr)
                            fin_c = np.isfinite(con_arr)
                            comb = np.where(
                                fin_g | fin_c,
                                np.nan_to_num(gsp_arr, nan=0.0) + np.nan_to_num(con_arr, nan=0.0),
                                np.nan,
                            ).astype(np.float32)
                            stack = np.round(self._convert_raw_values(raw_param, comb), 2).astype(np.float32)
                            stack[:, ~valid_mask] = np.nan
                            classic_snow_ok = True
                            used_classic = True
                    if not classic_snow_ok:
                        parts: Dict[Tuple[int, str], np.ndarray] = {}
                        snow_jobs = [(m, sp) for m in range(1, 21) for sp in ("SNOW_GSP", "SNOW_CON")]

                        def fetch_snow_part(m: int, sp: str) -> Tuple[int, str, np.ndarray]:
                            if cancel_event is not None and cancel_event.is_set():
                                raise InterruptedError("Preload abgebrochen")
                            url = f"{DWD_NWP_BASE}/{self.model_slug_eps}/p/{sp}/r/{r_enc}/e/{m:02d}/s/PT{hour:03d}H00M.grib2"
                            # Sofort auf Zielgitter slicen -> 30x weniger RAM!
                            reg_part = decode_grib_message_indexed(
                                http_get_bytes(url, timeout=20, retries=3, cancel_event=cancel_event),
                                idx_grid,
                                valid_mask,
                            )
                            return m, sp, reg_part

                        futs = _submit_all(fetch_snow_part, snow_jobs)
                        for fut in _iter_completed_cancellable(futs, cancel_event):
                            m, sp, reg_part = fut.result()
                            other_sp = "SNOW_CON" if sp == "SNOW_GSP" else "SNOW_GSP"
                            other = parts.pop((m, other_sp), None)
                            if other is None:
                                parts[(m, sp)] = reg_part
                            else:
                                fin_a = np.isfinite(reg_part)
                                fin_b = np.isfinite(other)
                                comb = np.where(
                                    fin_a | fin_b,
                                    np.nan_to_num(reg_part, nan=0.0) + np.nan_to_num(other, nan=0.0),
                                    np.nan,
                                ).astype(np.float32)
                                stack[m - 1] = np.round(self._convert_raw_values(raw_param, comb), 2).astype(np.float32)
                                stack[m - 1, ~valid_mask] = np.nan
                else:
                    # Fast-Path: alle 20 Member aus 1 .grib2.bz2-Datei (20x weniger HTTP-Requests)
                    classic_raw = (
                        fetch_dwd_classic_eps_step(
                            self.model_slug_eps,
                            run_id,
                            raw_param,
                            hour,
                            idx_grid,
                            valid_mask,
                            expected_members=20,
                            cancel_event=cancel_event,
                            split_across_workers=own_pool,
                        )
                        if self.use_classic_eps
                        else None
                    )
                    if classic_raw is not None:
                        used_classic = True
                        decs = 1 if raw_param == "CLCT" else 2
                        stack = np.round(self._convert_raw_values(raw_param, classic_raw), decs).astype(np.float32)
                        stack[:, ~valid_mask] = np.nan
                    else:
                        def fetch_member(m: int) -> Tuple[int, np.ndarray]:
                            if cancel_event is not None and cancel_event.is_set():
                                raise InterruptedError("Preload abgebrochen")
                            url = f"{DWD_NWP_BASE}/{self.model_slug_eps}/p/{raw_param}/r/{r_enc}/e/{m:02d}/s/PT{hour:03d}H00M.grib2"
                            raw = http_get_bytes(url, timeout=20, retries=3, cancel_event=cancel_event)
                            vals = decode_grib_message(raw)
                            reg = np.where(valid_mask, vals[idx_grid], np.nan).astype(np.float32)
                            decs = 1 if raw_param == "CLCT" else 2
                            return m - 1, np.round(self._convert_raw_values(raw_param, reg), decs).astype(np.float32)

                        futs = _submit_all(fetch_member, [(m,) for m in range(1, 21)])
                        for fut in _iter_completed_cancellable(futs, cancel_event):
                            idx, arr = fut.result()
                            stack[idx] = arr
            except InterruptedError:
                cancelled = True
                _cancel_all(futs)
                raise
            except Exception:
                _cancel_all(futs)
                raise
            finally:
                if own_pool:
                    _shutdown_pool(use_pool, cancel_event, cancelled)

            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("Preload abgebrochen")
            save_eps_stack(run_dir, stem, stack)
            direct_p = _EPS_RAW_TO_DIRECT_PARAM.get(cache_rp)
            if direct_p is not None:
                summary = compute_and_save_eps_summary(run_dir, f"{direct_p}_h{hour:02d}", stack)
                sum_param = "gust6h" if direct_p == "gust6h_fast" else direct_p
                self._put_eps_summary_mem((run_id, sum_param, int(hour), direct_p == "gust6h_fast"), summary)
            self._put_eps_raw_mem(run_id, cache_rp, hour, stack)
            if enforce_cache:
                self.enforce_cache_limit(keep_run_id=run_id)
            mode_note = " [2h-Schnellmodus]" if use_fast_gust else ""
            src_note = " [Multi-Member]" if used_classic else ""
            print(
                f"[{self.model_label_eps}] {raw_param}{mode_note}{src_note} +{hour:02d}h (20 Member) geladen in {time.time() - t0:.1f} s",
                flush=True,
            )
            return stack
        finally:
            lock.release()

    def is_raw_det_cached(self, run_id: str, raw_param: str, hour: int, files_set: Optional[set] = None) -> bool:
        if raw_param in ("SUN_1H", "VMAX_10M_1H"):
            if int(hour) <= 0:
                return True
            if raw_param == "SUN_1H":
                return self._is_det_sun_1h_cached(run_id, hour, files_set=files_set)
            return self._is_det_vmax_1h_cached(run_id, hour, files_set=files_set)
        if raw_param in ("SUN_6H", "SUN_12H"):
            if int(hour) <= 0:
                return True
            win_h = 6 if raw_param == "SUN_6H" else 12
            return all(self._is_det_sun_1h_cached(run_id, sh, files_set=files_set) for sh in _window_sub_hours(hour, win_h))
        if raw_param in ("TMAX_2M_24H", "TMIN_2M_24H"):
            if int(hour) <= 0:
                return True
            dwd_p = "TMAX_2M" if raw_param == "TMAX_2M_24H" else "TMIN_2M"
            return all(
                self.is_raw_det_cached(run_id, dwd_p, k, files_set=files_set) for k in _temp24h_sub_hours(hour)
            ) and all(
                self.is_raw_det_cached(run_id, "T_2M", k, files_set=files_set) for k in _temp24h_leading_hours(hour)
            )
        if raw_param == "VMAX_10M_6H":
            if int(hour) <= 0:
                return True
            return all(self._is_det_vmax_1h_cached(run_id, sh, files_set=files_set) for sh in _gust6h_sub_hours(hour))
        if raw_param == "VMAX_10M_24H":
            if int(hour) <= 0:
                return True
            return all(self._is_det_vmax_1h_cached(run_id, sh, files_set=files_set) for sh in _window_sub_hours(hour, 24))
        name = f"det_{raw_param}_h{hour:02d}.npy"
        if files_set is not None:
            return name in files_set
        return (self._run_dir(run_id) / name).exists()

    def is_raw_eps_cached(
        self,
        run_id: str,
        raw_param: str,
        hour: int,
        gust_fast: bool = False,
        allow_fast_fallback: bool = True,
        files_set: Optional[set] = None,
    ) -> bool:
        if raw_param == "SUN_1H":
            if int(hour) <= 0:
                return True
            return self._is_eps_sun_1h_cached(run_id, hour, files_set=files_set)
        if raw_param == "VMAX_10M_1H":
            if int(hour) <= 0:
                return True
            return eps_cache_exists(self._run_dir(run_id), f"eps_{raw_param}_h{hour:02d}", files_set=files_set)
        if raw_param in ("SUN_6H", "SUN_12H"):
            if int(hour) <= 0:
                return True
            win_h = 6 if raw_param == "SUN_6H" else 12
            return all(self._is_eps_sun_1h_cached(run_id, sh, files_set=files_set) for sh in _window_sub_hours(hour, win_h))
        if raw_param in ("TMAX_2M_24H", "TMIN_2M_24H"):
            if int(hour) <= 0:
                return True
            dwd_p = "TMAX_2M" if raw_param == "TMAX_2M_24H" else "TMIN_2M"
            return all(
                self.is_raw_eps_cached(run_id, dwd_p, k, files_set=files_set) for k in _temp24h_sub_hours(hour)
            ) and all(
                self.is_raw_eps_cached(run_id, "T_2M", k, files_set=files_set) for k in _temp24h_leading_hours(hour)
            )
        if raw_param == "VMAX_10M_24H":
            if int(hour) <= 0:
                return True
            return all(
                self.is_raw_eps_cached(
                    run_id,
                    "VMAX_10M_6H",
                    k,
                    gust_fast=gust_fast,
                    allow_fast_fallback=allow_fast_fallback,
                    files_set=files_set,
                )
                for k in _gust24h_eps_sub_hours(hour)
            )
        if raw_param == "VMAX_10M_6H":
            if int(hour) <= 0:
                return True
            run_dir = self._run_dir(run_id)
            if eps_cache_exists(run_dir, f"eps_{raw_param}_h{hour:02d}", files_set=files_set):
                return True
            return bool(
                (gust_fast or allow_fast_fallback)
                and eps_cache_exists(run_dir, f"eps_VMAX_10M_6H_FAST_h{hour:02d}", files_set=files_set)
            )
        return eps_cache_exists(self._run_dir(run_id), f"eps_{raw_param}_h{hour:02d}", files_set=files_set)

    def is_det_cached(self, run_id: str, param: str, hour: int, files_set: Optional[set] = None) -> bool:
        raw = self.param_config[param]["raw_param"]
        if param in ACCUM_INTERVAL_WINDOWS:
            h = int(hour)
            if h <= 0:
                return True
            prev_h = max(0, h - ACCUM_INTERVAL_WINDOWS[param])
            if prev_h == 0:
                return self.is_raw_det_cached(run_id, raw, h, files_set=files_set)
            return self.is_raw_det_cached(run_id, raw, h, files_set=files_set) and self.is_raw_det_cached(run_id, raw, prev_h, files_set=files_set)
        if param == "dh_snow":
            return self.is_raw_det_cached(run_id, raw, hour, files_set=files_set) and self.is_raw_det_cached(run_id, raw, 0, files_set=files_set)
        return self.is_raw_det_cached(run_id, raw, hour, files_set=files_set)

    def is_eps_cached(
        self,
        run_id: str,
        param: str,
        hour: int,
        gust_fast: bool = False,
        files_set: Optional[set] = None,
    ) -> bool:
        if not self.param_config[param].get("eps_supported", True):
            return False
        raw = self.param_config[param]["raw_param"]
        if param in ACCUM_INTERVAL_WINDOWS:
            h = int(hour)
            if h <= 0:
                return True
            prev_h = max(0, h - ACCUM_INTERVAL_WINDOWS[param])
            if prev_h == 0:
                return self.is_raw_eps_cached(run_id, raw, h, files_set=files_set)
            return self.is_raw_eps_cached(run_id, raw, h, files_set=files_set) and self.is_raw_eps_cached(run_id, raw, prev_h, files_set=files_set)
        if param == "dh_snow":
            return self.is_raw_eps_cached(run_id, raw, hour, files_set=files_set) and self.is_raw_eps_cached(run_id, raw, 0, files_set=files_set)
        return self.is_raw_eps_cached(run_id, raw, hour, gust_fast=gust_fast, files_set=files_set)

    def get_derived_det(self, run_id: str, param: str, hour: int) -> np.ndarray:
        raw = self.param_config[param]["raw_param"]
        if param in ACCUM_INTERVAL_WINDOWS:
            h = int(hour)
            if h <= 0:
                grid = self.ensure_grid_cache(run_id=run_id)
                return np.where(grid["valid_mask"], 0.0, np.nan).astype(np.float32)
            cur = self.get_det_grid(run_id, raw, h)
            prev_h = max(0, h - ACCUM_INTERVAL_WINDOWS[param])
            if prev_h == 0:
                return np.where(np.isfinite(cur), np.maximum(0.0, cur), np.nan).astype(np.float32)
            prev = self.get_det_grid(run_id, raw, prev_h)
            return np.where(np.isfinite(cur) & np.isfinite(prev), np.maximum(0.0, cur - prev), np.nan).astype(np.float32)
        cur = self.get_det_grid(run_id, raw, hour)
        if param == "dh_snow":
            if hour == 0:
                return np.where(np.isfinite(cur), 0.0, np.nan).astype(np.float32)
            base = self.get_det_grid(run_id, raw, 0)
            return (cur - base).astype(np.float32)
        return cur

    def get_derived_eps(self, run_id: str, param: str, hour: int, gust_fast: bool = False) -> np.ndarray:
        if not self.param_config[param].get("eps_supported", True):
            raise ValueError(f"{self.param_config[param]['label']} ist im {self.model_label_eps} nicht verfügbar (nur Hauptlauf).")
        raw = self.param_config[param]["raw_param"]
        if param in ACCUM_INTERVAL_WINDOWS:
            h = int(hour)
            if h <= 0:
                grid = self.ensure_grid_cache(run_id=run_id)
                z = np.where(grid["valid_mask"], 0.0, np.nan).astype(np.float32)
                return np.broadcast_to(z, (20, NY, NX)).copy()
            cur = self.get_eps_grid(run_id, raw, h)
            prev_h = max(0, h - ACCUM_INTERVAL_WINDOWS[param])
            if prev_h == 0:
                return np.where(np.isfinite(cur), np.maximum(0.0, cur), np.nan).astype(np.float32)
            prev = self.get_eps_grid(run_id, raw, prev_h)
            return np.where(np.isfinite(cur) & np.isfinite(prev), np.maximum(0.0, cur - prev), np.nan).astype(np.float32)
        cur = self.get_eps_grid(run_id, raw, hour, gust_fast=gust_fast)
        if param == "dh_snow":
            if hour == 0:
                return np.where(np.isfinite(cur), 0.0, np.nan).astype(np.float32)
            base = self.get_eps_grid(run_id, raw, 0)
            return (cur - base).astype(np.float32)
        return cur

    # ---------------- Layer-Berechnung & PNG-Rendering ----------------

    def compute_layer(
        self,
        run_id: str,
        param: str,
        hour: int,
        mode: str,
        threshold: Optional[float] = None,
        op: str = "ge",
        vmin: Optional[float] = None,
        vmax: Optional[float] = None,
        cutoff: Optional[float] = None,
        palette: str = "default",
        step: Optional[float] = None,
        gust_fast: bool = False,
    ) -> Tuple[np.ndarray, Dict[str, Any], Optional[float], Optional[List[Tuple[float, float, int, int, int, int]]]]:
        if param not in self.param_config:
            raise ValueError(f"Unbekannter Parameter: {param}")
        if mode not in VALID_MODES:
            raise ValueError(f"Unbekannter Modus: {mode}")
        cfg = self.param_config[param]
        if mode != "det" and not cfg.get("eps_supported", True):
            raise ValueError(f"{cfg['label']} ist im {self.model_label_eps} nicht verfügbar (nur Hauptlauf).")
        thr = cfg["default_threshold"] if threshold is None else float(threshold)
        op_norm = "le" if op == "le" else "ge"
        gust_fast_used = bool(
            gust_fast
            and param in ("gust6h", "gust24h")
            and mode != "det"
            and int(hour) > 0
            and not self.is_raw_eps_cached(run_id, cfg["raw_param"], hour, gust_fast=False, allow_fast_fallback=False)
        )

        if mode == "det":
            field = self.get_derived_det(run_id, param, hour)
        elif mode == "eps_prob":
            eps = self.get_derived_eps(run_id, param, hour, gust_fast=gust_fast)
            valid = np.isfinite(eps)
            denom = np.sum(valid, axis=0)
            hits = np.sum((eps <= thr) if op_norm == "le" else (eps >= thr), axis=0)
            field = np.where(denom > 0, (hits / np.maximum(denom, 1)) * 100.0, np.nan)
        else:
            s_mean, s_p10, s_p50, s_p90 = self._get_eps_summary(run_id, param, hour, gust_fast=gust_fast)
            if mode == "eps_mean":
                field = s_mean.astype(np.float32)
            elif mode == "eps_p50":
                field = s_p50.astype(np.float32)
            elif mode == "eps_p10":
                field = s_p10.astype(np.float32)
            elif mode == "eps_p90":
                field = s_p90.astype(np.float32)
            else:  # eps_spread
                field = s_p90.astype(np.float32) - s_p10.astype(np.float32)

        legend, eff_cutoff, bins = build_legend_payload(
            param=param,
            mode=mode,
            threshold=thr,
            op=op_norm,
            vmin=vmin,
            vmax=vmax,
            cutoff=cutoff,
            palette=palette,
            step=step,
            param_cfg=self.param_config,
        )
        if gust_fast_used:
            legend["title"] = f"{legend['title']} (2h-Schnellmodus)"
            legend["gust_fast_used"] = True
        return field.astype(np.float32), legend, eff_cutoff, bins

    def render_overlay_png(
        self,
        run_id: str,
        param: str,
        hour: int,
        mode: str,
        threshold: Optional[float] = None,
        op: str = "ge",
        vmin: Optional[float] = None,
        vmax: Optional[float] = None,
        cutoff: Optional[float] = None,
        palette: str = "default",
        step: Optional[float] = None,
        bbox: Optional[Tuple[float, float, float, float]] = None,
        out_w: int = 1000,
        gust_fast: bool = False,
    ) -> Tuple[bytes, Dict[str, Any]]:
        fx0, fy0, fx1, fy1, is_full = parse_bbox_fractions(bbox)
        rw, rh = compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if is_full else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        use_fast = bool(
            param in ("gust6h", "gust24h")
            and mode != "det"
            and int(hour) > 0
            and not self.is_raw_eps_cached(run_id, self.param_config[param]["raw_param"], hour, gust_fast=False, allow_fast_fallback=False)
            and (gust_fast or self.is_raw_eps_cached(run_id, self.param_config[param]["raw_param"], hour, gust_fast=True, allow_fast_fallback=True))
        ) if param in self.param_config else False
        thr_key = round(float(threshold), 3) if (mode == "eps_prob" and threshold is not None) else None
        op_key = ("le" if op == "le" else "ge") if mode == "eps_prob" else ""
        okey = (
            run_id,
            "base",
            param,
            int(hour),
            mode,
            thr_key,
            op_key,
            round(float(vmin), 3) if vmin is not None else None,
            round(float(vmax), 3) if vmax is not None else None,
            round(float(cutoff), 3) if cutoff is not None else None,
            palette or "default",
            round(float(step), 3) if step is not None else None,
            use_fast,
            bbox_key,
            rw,
            rh,
        )
        with self._mem_lock:
            hit = self._overlay_png_cache.get(okey)
            if hit is not None:
                self._overlay_png_cache.move_to_end(okey)
                return hit

        field, legend, eff_cutoff, bins = self.compute_layer(
            run_id=run_id,
            param=param,
            hour=hour,
            mode=mode,
            threshold=threshold,
            op=op,
            vmin=vmin,
            vmax=vmax,
            cutoff=cutoff,
            palette=palette,
            step=step,
            gust_fast=gust_fast,
        )
        if bins is not None:
            # Erst kontinuierliches Feld exakt auf den Ausschnitt hochskalieren, dann messerscharf klassifizieren
            is_dh_snow_scalar = param == "dh_snow" and mode not in ("eps_prob", "eps_spread")
            clamp_low = legend.get("palette", "default") != "prec_meteo" and mode != "eps_prob" and param not in ("gust1h", "gust6h", "gust24h", "sun1h", "sun6h", "sun12h")
            field_hi = resample_field_bbox(field, fx0, fy0, fx1, fy1, rw, rh)
            rgba_hi = apply_discrete_bins_rgba(
                field_hi,
                bins,
                cutoff=eff_cutoff,
                clamp_low=clamp_low,
                symmetric_cutoff=is_dh_snow_scalar,
            )
        else:
            symmetric = param == "dh_snow" and mode not in ("eps_prob", "eps_spread")
            rgba = apply_colormap_rgba(
                field,
                legend["stops"],
                cutoff=eff_cutoff,
                symmetric_cutoff=symmetric,
            )
            img_tmp = resample_rgba_bbox(rgba, fx0, fy0, fx1, fy1, rw, rh)
            need_ground = (param == "snowlmt" and mode == "det" and (eff_cutoff is None or eff_cutoff <= 0.0))
            if not need_ground:
                buf = io.BytesIO()
                img_tmp.save(buf, format="PNG", compress_level=1)
                result = (buf.getvalue(), legend)
                with self._mem_lock:
                    self._overlay_png_cache[okey] = result
                    self._overlay_png_cache.move_to_end(okey)
                    while len(self._overlay_png_cache) > 128:
                        self._overlay_png_cache.popitem(last=False)
                return result
            rgba_hi = np.asarray(img_tmp, dtype=np.uint8).copy()

        # SNOWLMT: Missing values innerhalb der Domain bedeuten "Schnee bis zum Boden" (<= HSURF).
        # Separat resamplen, damit keine falschen Bilinear-Regenbogen-Ringe um Berggipfel entstehen.
        if param == "snowlmt" and mode == "det":
            show_ground = eff_cutoff is None or eff_cutoff <= 0.0
            if show_ground:
                grid = self.ensure_grid_cache(run_id=run_id)
                ground_mask = (grid["valid_mask"] & (~np.isfinite(field))).astype(np.float32)
                if np.any(ground_mask > 0.5):
                    ground_hi = resample_field_bbox(ground_mask, fx0, fy0, fx1, fy1, rw, rh)
                    rgba_hi[ground_hi > 0.5] = SNOWLMT_GROUND_RGBA

        img = Image.fromarray(rgba_hi, mode="RGBA")
        buf = io.BytesIO()
        img.save(buf, format="PNG", compress_level=1)
        result = (buf.getvalue(), legend)
        with self._mem_lock:
            self._overlay_png_cache[okey] = result
            self._overlay_png_cache.move_to_end(okey)
            while len(self._overlay_png_cache) > 128:
                self._overlay_png_cache.popitem(last=False)
        return result

    def render_contours_png(
        self,
        run_id: str,
        param: str,
        hour: int,
        mode: str,
        bbox: Optional[Tuple[float, float, float, float]] = None,
        out_w: int = 1000,
        gust_fast: bool = False,
        scale: float = 1.0,
    ) -> bytes:
        """Rendert scharfe, transparente Isolinien für Vollansicht oder Zoom-Ausschnitt."""
        if param not in ("t2m", "tmax24h", "tmin24h", "tot_prec", "prec1h", "prec3h", "prec6h", "prec12h", "prec24h", "snowlmt", "hzerocl", "gust1h", "gust6h", "gust24h", "sun1h", "sun6h", "sun12h") or mode in ("eps_prob", "eps_spread"):
            return _EMPTY_PNG_1X1

        sc = max(0.5, min(2.5, float(scale)))
        fx0, fy0, fx1, fy1, is_full = parse_bbox_fractions(bbox)
        rw, rh = compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if is_full else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        use_fast = bool(
            param in ("gust6h", "gust24h")
            and mode != "det"
            and int(hour) > 0
            and not self.is_raw_eps_cached(run_id, self.param_config[param]["raw_param"], hour, gust_fast=False, allow_fast_fallback=False)
            and (gust_fast or self.is_raw_eps_cached(run_id, self.param_config[param]["raw_param"], hour, gust_fast=True, allow_fast_fallback=True))
        ) if param in self.param_config else False
        ckey = (run_id, param, int(hour), mode, use_fast, bbox_key, rw, rh, round(sc, 2))
        with self._mem_lock:
            hit = self._contour_png_cache.get(ckey)
            if hit is not None:
                self._contour_png_cache.move_to_end(ckey)
                return hit

        field, _legend, _cutoff, _bins = self.compute_layer(
            run_id=run_id,
            param=param,
            hour=hour,
            mode=mode,
            gust_fast=gust_fast,
        )
        png_out = render_scalar_contours_from_field(self._mpl_lock, field, param, fx0, fy0, fx1, fy1, rw, rh, sigma=1.5, scale=sc)
        with self._mem_lock:
            self._contour_png_cache[ckey] = png_out
            self._contour_png_cache.move_to_end(ckey)
            while len(self._contour_png_cache) > 32:
                self._contour_png_cache.popitem(last=False)
        return png_out

    # ---------------- Lauf-Differenz (Karten & Konturen) ----------------

    def _get_aligned_field(
        self,
        run_id: str,
        param: str,
        hour: int,
        mode: str,
        threshold: float,
        op_norm: str,
        gust_fast: bool = False,
        align_start_h: int = 0,
    ) -> np.ndarray:
        """Berechnet ein 2D-Feld für einen Lauf/Modus; bei akkumulierten Feldern optional ab `align_start_h`."""
        raw = self.param_config[param]["raw_param"]
        use_align = align_start_h > 0 and param in ("tot_prec", "snow_prec", "dh_snow")
        if mode == "det":
            if use_align:
                if param == "dh_snow":
                    return (self.get_det_grid(run_id, raw, hour) - self.get_det_grid(run_id, raw, align_start_h)).astype(np.float32)
                cur = self.get_det_grid(run_id, raw, hour)
                base = self.get_det_grid(run_id, raw, align_start_h)
                return np.where(np.isfinite(cur) & np.isfinite(base), np.maximum(0.0, cur - base), np.nan).astype(np.float32)
            return self.get_derived_det(run_id, param, hour)

        if use_align:
            if param == "dh_snow":
                stack = (self.get_eps_grid(run_id, raw, hour) - self.get_eps_grid(run_id, raw, align_start_h)).astype(np.float32)
            else:
                cur = self.get_eps_grid(run_id, raw, hour)
                base = self.get_eps_grid(run_id, raw, align_start_h)
                stack = np.where(np.isfinite(cur) & np.isfinite(base), np.maximum(0.0, cur - base), np.nan).astype(np.float32)
            if mode == "eps_prob":
                valid = np.isfinite(stack)
                denom = np.sum(valid, axis=0)
                hits = np.sum((stack <= threshold) if op_norm == "le" else (stack >= threshold), axis=0)
                return np.where(denom > 0, (hits / np.maximum(denom, 1)) * 100.0, np.nan).astype(np.float32)
            s_mean, s_p10, s_p50, s_p90 = fast_nan_stats(stack)
            if mode == "eps_mean":
                return s_mean.astype(np.float32)
            if mode == "eps_p50":
                return s_p50.astype(np.float32)
            if mode == "eps_p10":
                return s_p10.astype(np.float32)
            if mode == "eps_p90":
                return s_p90.astype(np.float32)
            return (s_p90 - s_p10).astype(np.float32)

        if mode == "eps_prob":
            eps = self.get_derived_eps(run_id, param, hour, gust_fast=gust_fast)
            valid = np.isfinite(eps)
            denom = np.sum(valid, axis=0)
            hits = np.sum((eps <= threshold) if op_norm == "le" else (eps >= threshold), axis=0)
            return np.where(denom > 0, (hits / np.maximum(denom, 1)) * 100.0, np.nan).astype(np.float32)
        s_mean, s_p10, s_p50, s_p90 = self._get_eps_summary(run_id, param, hour, gust_fast=gust_fast)
        if mode == "eps_mean":
            return s_mean.astype(np.float32)
        if mode == "eps_p50":
            return s_p50.astype(np.float32)
        if mode == "eps_p10":
            return s_p10.astype(np.float32)
        if mode == "eps_p90":
            return s_p90.astype(np.float32)
        return (s_p90.astype(np.float32) - s_p10.astype(np.float32))

    def compute_diff_layer(
        self,
        run_id: str,
        ref_run_id: str,
        param: str,
        hour: int,
        mode: str,
        threshold: Optional[float] = None,
        op: str = "ge",
        vmin: Optional[float] = None,
        vmax: Optional[float] = None,
        cutoff: Optional[float] = None,
        palette: str = "default",
        gust_fast: bool = False,
    ) -> Tuple[np.ndarray, Dict[str, Any], float]:
        if param not in self.param_config:
            raise ValueError(f"Unbekannter Parameter: {param}")
        if mode not in VALID_MODES:
            raise ValueError(f"Unbekannter Modus: {mode}")
        cfg = self.param_config[param]
        if mode != "det" and not cfg.get("eps_supported", True):
            raise ValueError(f"{cfg['label']} ist im {self.model_label_eps} nicht verfügbar (nur Hauptlauf).")
        ref_hour, delta_h = compute_ref_hour(run_id, ref_run_id, hour, self.max_hour)
        if ref_hour is None or (param in ("gust1h", "gust6h", "gust24h", "sun1h", "sun6h", "sun12h") and ref_hour <= 0):
            raise ValueError(
                f"Zielzeitpunkt +{hour}h liegt im Vergleichslauf {format_run_short(ref_run_id)} außerhalb des 0–{self.max_hour}h-Horizonts."
            )
        thr = cfg["default_threshold"] if threshold is None else float(threshold)
        op_norm = "le" if op == "le" else "ge"
        align_b = delta_h if (delta_h > 0 and param in ("tot_prec", "snow_prec", "dh_snow") and delta_h <= ref_hour) else 0
        align_a = (-delta_h) if (delta_h < 0 and param in ("tot_prec", "snow_prec", "dh_snow") and (-delta_h) <= hour) else 0
        field_a = self._get_aligned_field(run_id, param, hour, mode, thr, op_norm, gust_fast=gust_fast, align_start_h=align_a)
        field_b = self._get_aligned_field(ref_run_id, param, ref_hour, mode, thr, op_norm, gust_fast=gust_fast, align_start_h=align_b)
        diff = np.where(np.isfinite(field_a) & np.isfinite(field_b), field_a - field_b, np.nan).astype(np.float32)

        legend, eff_cut, _stops = build_diff_legend_payload(
            param=param,
            label=cfg["label"],
            unit=cfg["unit"],
            mode=mode,
            threshold=thr,
            op=op_norm,
            run_id=run_id,
            ref_run_id=ref_run_id,
            delta_h=delta_h,
            vmin=vmin,
            vmax=vmax,
            cutoff=cutoff,
            palette=palette,
            aligned_from_base=(align_b > 0),
        )
        legend["ref_hour"] = ref_hour
        return diff, legend, eff_cut

    def render_diff_overlay_png(
        self,
        run_id: str,
        ref_run_id: str,
        param: str,
        hour: int,
        mode: str,
        threshold: Optional[float] = None,
        op: str = "ge",
        vmin: Optional[float] = None,
        vmax: Optional[float] = None,
        cutoff: Optional[float] = None,
        palette: str = "default",
        bbox: Optional[Tuple[float, float, float, float]] = None,
        out_w: int = 1000,
        gust_fast: bool = False,
    ) -> Tuple[bytes, Dict[str, Any]]:
        fx0, fy0, fx1, fy1, is_full = parse_bbox_fractions(bbox)
        rw, rh = compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if is_full else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        thr_key = round(float(threshold), 3) if (mode == "eps_prob" and threshold is not None) else None
        op_key = ("le" if op == "le" else "ge") if mode == "eps_prob" else ""
        okey = (
            run_id,
            "diff",
            ref_run_id,
            param,
            int(hour),
            mode,
            thr_key,
            op_key,
            round(float(vmin), 3) if vmin is not None else None,
            round(float(vmax), 3) if vmax is not None else None,
            round(float(cutoff), 3) if cutoff is not None else None,
            palette or "default",
            bool(gust_fast and param in ("gust6h", "gust24h") and mode != "det"),
            bbox_key,
            rw,
            rh,
        )
        with self._mem_lock:
            hit = self._overlay_png_cache.get(okey)
            if hit is not None:
                self._overlay_png_cache.move_to_end(okey)
                return hit

        diff, legend, eff_cut = self.compute_diff_layer(
            run_id=run_id,
            ref_run_id=ref_run_id,
            param=param,
            hour=hour,
            mode=mode,
            threshold=threshold,
            op=op,
            vmin=vmin,
            vmax=vmax,
            cutoff=cutoff,
            palette=palette,
            gust_fast=gust_fast,
        )
        rgba = apply_colormap_rgba(
            diff,
            legend["stops"],
            cutoff=eff_cut,
            symmetric_cutoff=True,
        )
        img_tmp = resample_rgba_bbox(rgba, fx0, fy0, fx1, fy1, rw, rh)
        buf = io.BytesIO()
        img_tmp.save(buf, format="PNG", compress_level=1)
        result = (buf.getvalue(), legend)
        with self._mem_lock:
            self._overlay_png_cache[okey] = result
            self._overlay_png_cache.move_to_end(okey)
            while len(self._overlay_png_cache) > 48:
                self._overlay_png_cache.popitem(last=False)
        return result

    def render_diff_contours_png(
        self,
        run_id: str,
        ref_run_id: str,
        param: str,
        hour: int,
        mode: str,
        threshold: Optional[float] = None,
        op: str = "ge",
        bbox: Optional[Tuple[float, float, float, float]] = None,
        out_w: int = 1000,
        gust_fast: bool = False,
        scale: float = 1.0,
    ) -> bytes:
        sc = max(0.5, min(2.5, float(scale)))
        fx0, fy0, fx1, fy1, is_full = parse_bbox_fractions(bbox)
        rw, rh = compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if is_full else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        thr_key = round(float(threshold), 3) if (mode == "eps_prob" and threshold is not None) else None
        ckey = ("diff", run_id, ref_run_id, param, int(hour), mode, thr_key, op if mode == "eps_prob" else "", bool(gust_fast and param in ("gust6h", "gust24h")), bbox_key, rw, rh, round(sc, 2))
        with self._mem_lock:
            hit = self._contour_png_cache.get(ckey)
            if hit is not None:
                self._contour_png_cache.move_to_end(ckey)
                return hit

        diff, legend, _cut = self.compute_diff_layer(
            run_id=run_id,
            ref_run_id=ref_run_id,
            param=param,
            hour=hour,
            mode=mode,
            threshold=threshold,
            op=op,
            gust_fast=gust_fast,
        )
        diff_f = diff.astype(np.float32, copy=False)
        valid = np.isfinite(diff_f)
        if not np.any(valid):
            with self._mem_lock:
                self._contour_png_cache[ckey] = _EMPTY_PNG_1X1
                self._contour_png_cache.move_to_end(ckey)
                while len(self._contour_png_cache) > 128:
                    self._contour_png_cache.popitem(last=False)
            return _EMPTY_PNG_1X1

        if bool(valid.all()):
            sm = gaussian_filter(diff_f, sigma=1.5)
        else:
            w = gaussian_filter(valid.astype(np.float32), sigma=1.5)
            filled = np.where(valid, diff_f, 0.0).astype(np.float32)
            sm = np.where(w > 0.5, gaussian_filter(filled, sigma=1.5) / np.maximum(w, 1e-6), np.nan)
        fmin, fmax = float(np.nanmin(sm)), float(np.nanmax(sm))
        neg_lv, pos_lv = diff_contour_levels(param, mode, float(legend["vmax"]))
        act_neg = [lv for lv in neg_lv if fmin < lv < fmax]
        act_pos = [lv for lv in pos_lv if fmin < lv < fmax]
        if not act_neg and not act_pos:
            with self._mem_lock:
                self._contour_png_cache[ckey] = _EMPTY_PNG_1X1
                self._contour_png_cache.move_to_end(ckey)
                while len(self._contour_png_cache) > 128:
                    self._contour_png_cache.popitem(last=False)
            return _EMPTY_PNG_1X1

        ny, nx = sm.shape
        x_lo, x_hi = fx0 * (nx - 1), fx1 * (nx - 1)
        y_lo, y_hi = fy0 * (ny - 1), fy1 * (ny - 1)

        with self._mpl_lock:
            fig = Figure(figsize=(rw / 100.0, rh / 100.0), dpi=100)
            canvas = FigureCanvasAgg(fig)
            ax = fig.add_axes([0, 0, 1, 1])
            ax.set_xlim(x_lo, x_hi)
            ax.set_ylim(y_hi, y_lo)
            ax.axis("off")
            fig.patch.set_alpha(0.0)
            ax.patch.set_alpha(0.0)
            if act_neg:
                csn = ax.contour(sm, levels=act_neg, colors="#1e3a8a", linewidths=1.15 * sc, linestyles="dashed", alpha=0.88)
                for txt in ax.clabel(csn, inline=True, inline_spacing=4, fmt="%+g", fontsize=8.8 * sc, colors="#1e3a8a"):
                    txt.set_path_effects([pe.withStroke(linewidth=2.4 * sc, foreground="white", alpha=0.92)])
            if act_pos:
                csp = ax.contour(sm, levels=act_pos, colors="#991b1b", linewidths=1.2 * sc, alpha=0.9)
                for txt in ax.clabel(csp, inline=True, inline_spacing=4, fmt="%+g", fontsize=8.8 * sc, colors="#991b1b"):
                    txt.set_path_effects([pe.withStroke(linewidth=2.4 * sc, foreground="white", alpha=0.92)])
            canvas.draw()
            rgba_out = np.asarray(canvas.buffer_rgba()).copy()
        png_out = _encode_rgba_bytes_png(rgba_out)

        with self._mem_lock:
            self._contour_png_cache[ckey] = png_out
            self._contour_png_cache.move_to_end(ckey)
            while len(self._contour_png_cache) > 128:
                self._contour_png_cache.popitem(last=False)
        return png_out

    # ---------------- Laufübergreifendes Mittel (Multi-Run Mean) ----------------

    def compute_mean_layer(
        self,
        run_id: str,
        ref_run_ids: Sequence[str],
        param: str,
        hour: int,
        mode: str,
        threshold: Optional[float] = None,
        op: str = "ge",
        vmin: Optional[float] = None,
        vmax: Optional[float] = None,
        cutoff: Optional[float] = None,
        palette: str = "default",
        step: Optional[float] = None,
        gust_fast: bool = False,
    ) -> Tuple[np.ndarray, Dict[str, Any], Optional[float], Optional[List[Tuple[float, float, int, int, int, int]]]]:
        """Berechnet das laufübergreifende Mittel über `run_id` und `ref_run_ids` (Det oder EPS-Statistik)."""
        if param not in self.param_config:
            raise ValueError(f"Unbekannter Parameter: {param}")
        if mode not in VALID_MODES:
            raise ValueError(f"Unbekannter Modus: {mode}")
        cfg = self.param_config[param]
        if mode != "det" and not cfg.get("eps_supported", True):
            raise ValueError(f"{cfg['label']} ist im {self.model_label_eps} nicht verfügbar (nur Hauptlauf).")

        all_runs: List[str] = [run_id]
        for r in ref_run_ids:
            rs = str(r or "").strip()
            if rs and rs not in all_runs and len(all_runs) < 5:
                all_runs.append(rs)

        thr = cfg["default_threshold"] if threshold is None else float(threshold)
        op_norm = "le" if op == "le" else "ge"
        valid_entries: List[Tuple[str, int, dt.datetime]] = []
        skipped_runs: List[str] = []
        for rid in all_runs:
            rh, _dh = compute_ref_hour(run_id, rid, hour, self.max_hour)
            if rh is None or (param in ("gust1h", "gust6h", "gust24h", "sun1h", "sun6h", "sun12h") and rh <= 0):
                skipped_runs.append(rid)
                continue
            valid_entries.append((rid, rh, parse_run_dt(rid)))

        if not valid_entries:
            raise ValueError(f"Keiner der gewählten Läufe deckt den Zielzeitpunkt +{hour}h ab.")

        need_align = param in ("tot_prec", "snow_prec", "dh_snow") and len(valid_entries) > 1
        common_start_dt = max(e[2] for e in valid_entries)
        newest_rid = max(valid_entries, key=lambda e: e[2])[0]
        aligned_any = False

        fields: List[np.ndarray] = []
        used_runs: List[str] = []
        for rid, rh, r_dt in valid_entries:
            align_h = 0
            if need_align:
                cand = int(round((common_start_dt - r_dt).total_seconds() / 3600.0))
                if 0 < cand <= rh:
                    align_h = cand
                    aligned_any = True
            f = self._get_aligned_field(
                rid, param, rh, mode, thr, op_norm, gust_fast=gust_fast, align_start_h=align_h
            )
            fields.append(f)
            used_runs.append(rid)

        mean_field = compute_nanmean_fields(fields)
        legend, eff_cutoff, bins = build_legend_payload(
            param=param,
            mode=mode,
            threshold=thr,
            op=op_norm,
            vmin=vmin,
            vmax=vmax,
            cutoff=cutoff,
            palette=palette,
            step=step,
            param_cfg=self.param_config,
        )
        annotate_mean_legend(
            legend=legend,
            label=cfg["label"],
            unit=cfg["unit"],
            mode=mode,
            threshold=thr,
            op=op_norm,
            used_runs=used_runs,
            skipped_runs=skipped_runs,
            aligned_from_run=newest_rid if aligned_any else None,
        )
        return mean_field, legend, eff_cutoff, bins

    def render_mean_overlay_png(
        self,
        run_id: str,
        ref_run_ids: Sequence[str],
        param: str,
        hour: int,
        mode: str,
        threshold: Optional[float] = None,
        op: str = "ge",
        vmin: Optional[float] = None,
        vmax: Optional[float] = None,
        cutoff: Optional[float] = None,
        palette: str = "default",
        step: Optional[float] = None,
        bbox: Optional[Tuple[float, float, float, float]] = None,
        out_w: int = 1000,
        gust_fast: bool = False,
    ) -> Tuple[bytes, Dict[str, Any]]:
        fx0, fy0, fx1, fy1, is_full = parse_bbox_fractions(bbox)
        rw, rh = compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if is_full else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        runs_key = tuple(dict.fromkeys([run_id] + [str(r).strip() for r in ref_run_ids if str(r or "").strip()][:4]))
        thr_key = round(float(threshold), 3) if (mode == "eps_prob" and threshold is not None) else None
        op_key = ("le" if op == "le" else "ge") if mode == "eps_prob" else ""
        okey = (
            run_id,
            "mean",
            runs_key,
            param,
            int(hour),
            mode,
            thr_key,
            op_key,
            round(float(vmin), 3) if vmin is not None else None,
            round(float(vmax), 3) if vmax is not None else None,
            round(float(cutoff), 3) if cutoff is not None else None,
            palette or "default",
            round(float(step), 3) if step is not None else None,
            bool(gust_fast and param in ("gust6h", "gust24h") and mode != "det"),
            bbox_key,
            rw,
            rh,
        )
        with self._mem_lock:
            hit = self._overlay_png_cache.get(okey)
            if hit is not None:
                self._overlay_png_cache.move_to_end(okey)
                return hit

        field, legend, eff_cutoff, bins = self.compute_mean_layer(
            run_id=run_id,
            ref_run_ids=ref_run_ids,
            param=param,
            hour=hour,
            mode=mode,
            threshold=threshold,
            op=op,
            vmin=vmin,
            vmax=vmax,
            cutoff=cutoff,
            palette=palette,
            step=step,
            gust_fast=gust_fast,
        )
        if bins is not None:
            is_dh_snow_scalar = param == "dh_snow" and mode not in ("eps_prob", "eps_spread")
            clamp_low = legend.get("palette", "default") != "prec_meteo" and mode != "eps_prob" and param not in ("gust1h", "gust6h", "gust24h", "sun1h", "sun6h", "sun12h")
            field_hi = resample_field_bbox(field, fx0, fy0, fx1, fy1, rw, rh)
            rgba_hi = apply_discrete_bins_rgba(
                field_hi,
                bins,
                cutoff=eff_cutoff,
                clamp_low=clamp_low,
                symmetric_cutoff=is_dh_snow_scalar,
            )
        else:
            symmetric = param == "dh_snow" and mode not in ("eps_prob", "eps_spread")
            rgba = apply_colormap_rgba(
                field,
                legend["stops"],
                cutoff=eff_cutoff,
                symmetric_cutoff=symmetric,
            )
            img_tmp = resample_rgba_bbox(rgba, fx0, fy0, fx1, fy1, rw, rh)
            if not (param == "snowlmt" and mode == "det"):
                buf = io.BytesIO()
                img_tmp.save(buf, format="PNG", compress_level=1)
                result = (buf.getvalue(), legend)
                with self._mem_lock:
                    self._overlay_png_cache[okey] = result
                    self._overlay_png_cache.move_to_end(okey)
                    while len(self._overlay_png_cache) > 128:
                        self._overlay_png_cache.popitem(last=False)
                return result
            rgba_hi = np.asarray(img_tmp, dtype=np.uint8).copy()

        if param == "snowlmt" and mode == "det":
            show_ground = eff_cutoff is None or eff_cutoff <= 0.0
            if show_ground:
                grid = self.ensure_grid_cache(run_id=run_id)
                ground_mask = (grid["valid_mask"] & (~np.isfinite(field))).astype(np.float32)
                if np.any(ground_mask > 0.5):
                    ground_hi = resample_field_bbox(ground_mask, fx0, fy0, fx1, fy1, rw, rh)
                    rgba_hi[ground_hi > 0.5] = SNOWLMT_GROUND_RGBA

        img = Image.fromarray(rgba_hi, mode="RGBA")
        buf = io.BytesIO()
        img.save(buf, format="PNG", compress_level=1)
        result = (buf.getvalue(), legend)
        with self._mem_lock:
            self._overlay_png_cache[okey] = result
            self._overlay_png_cache.move_to_end(okey)
            while len(self._overlay_png_cache) > 128:
                self._overlay_png_cache.popitem(last=False)
        return result

    def render_mean_contours_png(
        self,
        run_id: str,
        ref_run_ids: Sequence[str],
        param: str,
        hour: int,
        mode: str,
        threshold: Optional[float] = None,
        op: str = "ge",
        bbox: Optional[Tuple[float, float, float, float]] = None,
        out_w: int = 1000,
        gust_fast: bool = False,
        scale: float = 1.0,
    ) -> bytes:
        if param not in ("t2m", "tmax24h", "tmin24h", "tot_prec", "prec1h", "prec3h", "prec6h", "prec12h", "prec24h", "snowlmt", "hzerocl", "gust1h", "gust6h", "gust24h", "sun1h", "sun6h", "sun12h") or mode in ("eps_prob", "eps_spread"):
            return _EMPTY_PNG_1X1
        sc = max(0.5, min(2.5, float(scale)))
        fx0, fy0, fx1, fy1, is_full = parse_bbox_fractions(bbox)
        rw, rh = compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if is_full else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        runs_key = tuple(dict.fromkeys([run_id] + [str(r).strip() for r in ref_run_ids if str(r or "").strip()][:4]))
        ckey = ("mean", runs_key, param, int(hour), mode, bool(gust_fast and param in ("gust6h", "gust24h")), bbox_key, rw, rh, round(sc, 2))
        with self._mem_lock:
            hit = self._contour_png_cache.get(ckey)
            if hit is not None:
                self._contour_png_cache.move_to_end(ckey)
                return hit

        field, _leg, _cut, _bins = self.compute_mean_layer(
            run_id=run_id,
            ref_run_ids=ref_run_ids,
            param=param,
            hour=hour,
            mode=mode,
            threshold=threshold,
            op=op,
            gust_fast=gust_fast,
        )
        png_out = render_scalar_contours_from_field(self._mpl_lock, field, param, fx0, fy0, fx1, fy1, rw, rh, sigma=1.5, scale=sc)
        with self._mem_lock:
            self._contour_png_cache[ckey] = png_out
            self._contour_png_cache.move_to_end(ckey)
            while len(self._contour_png_cache) > 32:
                self._contour_png_cache.popitem(last=False)
        return png_out

    # ---------------- Kombi-Lauf (Lagged Super-Ensemble) ----------------

    def _get_aligned_det(
        self,
        run_id: str,
        param: str,
        hour: int,
        align_start_h: int = 0,
    ) -> np.ndarray:
        raw = self.param_config[param]["raw_param"]
        if align_start_h > 0 and param in ("tot_prec", "snow_prec", "dh_snow"):
            cur = self.get_det_grid(run_id, raw, hour)
            if hour == align_start_h:
                return np.where(np.isfinite(cur), 0.0, np.nan).astype(np.float32)
            base = self.get_det_grid(run_id, raw, align_start_h)
            if param == "dh_snow":
                return (cur - base).astype(np.float32)
            return np.where(np.isfinite(cur) & np.isfinite(base), np.maximum(0.0, cur - base), np.nan).astype(np.float32)
        return self.get_derived_det(run_id, param, hour)

    def _get_aligned_eps_stack(
        self,
        run_id: str,
        param: str,
        hour: int,
        gust_fast: bool = False,
        align_start_h: int = 0,
    ) -> np.ndarray:
        raw = self.param_config[param]["raw_param"]
        if align_start_h > 0 and param in ("tot_prec", "snow_prec", "dh_snow"):
            cur = self.get_eps_grid(run_id, raw, hour)
            if hour == align_start_h:
                return np.where(np.isfinite(cur), 0.0, np.nan).astype(np.float32)
            base = self.get_eps_grid(run_id, raw, align_start_h)
            if param == "dh_snow":
                return (cur - base).astype(np.float32)
            return np.where(np.isfinite(cur) & np.isfinite(base), np.maximum(0.0, cur - base), np.nan).astype(np.float32)
        return self.get_derived_eps(run_id, param, hour, gust_fast=gust_fast)

    def get_merged_eps_stack(
        self,
        run_id: str,
        merge_run_ids: Sequence[str],
        param: str,
        hour: int,
        gust_fast: bool = False,
    ) -> Tuple[np.ndarray, Dict[str, Any]]:
        all_runs, common_start_dt, ov_min_h, ov_max_h = compute_merge_overlap(
            run_id, merge_run_ids, lambda _r: self.max_hour
        )
        if ov_max_h < ov_min_h:
            raise ValueError(f"Die gewählten {self.model_label}-Läufe haben keinen gemeinsamen Überlappungszeitraum.")
        if int(hour) < ov_min_h or int(hour) > ov_max_h:
            raise ValueError(
                f"Zielzeitpunkt +{hour}h liegt außerhalb des gemeinsamen Zeitfensters (+{ov_min_h}..+{ov_max_h}h)."
            )
        need_align = param in ("tot_prec", "snow_prec", "dh_snow") and len(all_runs) > 1
        newest_rid = max(all_runs, key=lambda r: parse_run_dt(r))
        aligned_any = False
        stacks: List[np.ndarray] = []
        for rid in all_runs:
            rh, _dh = compute_ref_hour(run_id, rid, hour, self.max_hour)
            if rh is None or (param in ("gust1h", "gust6h", "gust24h", "sun1h", "sun6h", "sun12h") and rh <= 0):
                raise ValueError(
                    f"Zielzeitpunkt +{hour}h ist im Lauf {format_run_short(rid)} für {self.param_config[param]['label']} nicht verfügbar."
                )
            align_h = 0
            if need_align:
                cand = int(round((common_start_dt - parse_run_dt(rid)).total_seconds() / 3600.0))
                if 0 < cand <= rh:
                    align_h = cand
                    aligned_any = True
            stacks.append(
                self._get_aligned_eps_stack(rid, param, rh, gust_fast=gust_fast, align_start_h=align_h)
            )
        pooled = np.concatenate(stacks, axis=0)
        meta = {
            "used_runs": all_runs,
            "det_count": len(all_runs),
            "eps_member_count": int(pooled.shape[0]),
            "overlap_min_h": ov_min_h,
            "overlap_max_h": ov_max_h,
            "aligned_from": newest_rid if aligned_any else None,
        }
        return pooled, meta

    def compute_merged_layer(
        self,
        run_id: str,
        merge_run_ids: Sequence[str],
        param: str,
        hour: int,
        mode: str,
        threshold: Optional[float] = None,
        op: str = "ge",
        vmin: Optional[float] = None,
        vmax: Optional[float] = None,
        cutoff: Optional[float] = None,
        palette: str = "default",
        step: Optional[float] = None,
        gust_fast: bool = False,
    ) -> Tuple[np.ndarray, Dict[str, Any], Optional[float], Optional[List[Tuple[float, float, int, int, int, int]]]]:
        if param not in self.param_config:
            raise ValueError(f"Unbekannter Parameter: {param}")
        if mode not in VALID_MODES:
            raise ValueError(f"Unbekannter Modus: {mode}")
        cfg = self.param_config[param]
        if mode != "det" and not cfg.get("eps_supported", True):
            raise ValueError(f"{cfg['label']} ist im {self.model_label_eps} nicht verfügbar (nur Hauptlauf).")

        all_runs, common_start_dt, ov_min_h, ov_max_h = compute_merge_overlap(
            run_id, merge_run_ids, lambda _r: self.max_hour
        )
        if ov_max_h < ov_min_h:
            raise ValueError(f"Die gewählten {self.model_label}-Läufe haben keinen gemeinsamen Überlappungszeitraum.")
        if int(hour) < ov_min_h or int(hour) > ov_max_h:
            raise ValueError(
                f"Zielzeitpunkt +{hour}h liegt außerhalb des gemeinsamen Zeitfensters (+{ov_min_h}..+{ov_max_h}h)."
            )

        thr = cfg["default_threshold"] if threshold is None else float(threshold)
        op_norm = "le" if op == "le" else "ge"
        need_align = param in ("tot_prec", "snow_prec", "dh_snow") and len(all_runs) > 1
        newest_rid = max(all_runs, key=lambda r: parse_run_dt(r))
        aligned_from: Optional[str] = None
        eps_member_count = 0

        if mode == "det":
            det_grids: List[np.ndarray] = []
            for rid in all_runs:
                rh, _dh = compute_ref_hour(run_id, rid, hour, self.max_hour)
                if rh is None or (param in ("gust1h", "gust6h", "gust24h", "sun1h", "sun6h", "sun12h") and rh <= 0):
                    raise ValueError(
                        f"Zielzeitpunkt +{hour}h ist im Lauf {format_run_short(rid)} für {cfg['label']} nicht verfügbar."
                    )
                align_h = 0
                if need_align:
                    cand = int(round((common_start_dt - parse_run_dt(rid)).total_seconds() / 3600.0))
                    if 0 < cand <= rh:
                        align_h = cand
                        aligned_from = newest_rid
                det_grids.append(self._get_aligned_det(rid, param, rh, align_start_h=align_h))
            field = compute_nanmean_fields(det_grids)
        else:
            pooled, m_meta = self.get_merged_eps_stack(
                run_id, merge_run_ids, param, hour, gust_fast=gust_fast
            )
            eps_member_count = m_meta["eps_member_count"]
            aligned_from = m_meta["aligned_from"]
            if mode == "eps_prob":
                valid = np.isfinite(pooled)
                denom = np.sum(valid, axis=0)
                hits = np.sum((pooled <= thr) if op_norm == "le" else (pooled >= thr), axis=0)
                field = np.where(denom > 0, (hits / np.maximum(denom, 1)) * 100.0, np.nan).astype(np.float32)
            else:
                s_mean, s_p10, s_p50, s_p90 = fast_nan_stats(pooled)
                if mode == "eps_mean":
                    field = s_mean.astype(np.float32)
                elif mode == "eps_p50":
                    field = s_p50.astype(np.float32)
                elif mode == "eps_p10":
                    field = s_p10.astype(np.float32)
                elif mode == "eps_p90":
                    field = s_p90.astype(np.float32)
                else:
                    field = (s_p90 - s_p10).astype(np.float32)

        legend, eff_cutoff, bins = build_legend_payload(
            param=param,
            mode=mode,
            threshold=thr,
            op=op_norm,
            vmin=vmin,
            vmax=vmax,
            cutoff=cutoff,
            palette=palette,
            step=step,
            param_cfg=self.param_config,
        )
        annotate_merged_legend(
            legend=legend,
            label=cfg["label"],
            unit=cfg["unit"],
            mode=mode,
            threshold=thr,
            op=op_norm,
            used_runs=all_runs,
            det_count=len(all_runs),
            eps_member_count=eps_member_count,
            overlap_min_h=ov_min_h,
            overlap_max_h=ov_max_h,
            aligned_from_run=aligned_from,
        )
        return field, legend, eff_cutoff, bins

    def render_merged_overlay_png(
        self,
        run_id: str,
        merge_run_ids: Sequence[str],
        param: str,
        hour: int,
        mode: str,
        threshold: Optional[float] = None,
        op: str = "ge",
        vmin: Optional[float] = None,
        vmax: Optional[float] = None,
        cutoff: Optional[float] = None,
        palette: str = "default",
        step: Optional[float] = None,
        bbox: Optional[Tuple[float, float, float, float]] = None,
        out_w: int = 1000,
        gust_fast: bool = False,
    ) -> Tuple[bytes, Dict[str, Any]]:
        fx0, fy0, fx1, fy1, is_full = parse_bbox_fractions(bbox)
        rw, rh = compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if is_full else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        runs_key = tuple(dict.fromkeys([run_id] + [str(r).strip() for r in merge_run_ids if str(r or "").strip()][:4]))
        thr_key = round(float(threshold), 3) if (mode == "eps_prob" and threshold is not None) else None
        op_key = ("le" if op == "le" else "ge") if mode == "eps_prob" else ""
        okey = (
            run_id,
            "merge",
            runs_key,
            param,
            int(hour),
            mode,
            thr_key,
            op_key,
            round(float(vmin), 3) if vmin is not None else None,
            round(float(vmax), 3) if vmax is not None else None,
            round(float(cutoff), 3) if cutoff is not None else None,
            palette or "default",
            round(float(step), 3) if step is not None else None,
            bool(gust_fast and param in ("gust6h", "gust24h") and mode != "det"),
            bbox_key,
            rw,
            rh,
        )
        with self._mem_lock:
            hit = self._overlay_png_cache.get(okey)
            if hit is not None:
                self._overlay_png_cache.move_to_end(okey)
                return hit

        field, legend, eff_cutoff, bins = self.compute_merged_layer(
            run_id=run_id,
            merge_run_ids=merge_run_ids,
            param=param,
            hour=hour,
            mode=mode,
            threshold=threshold,
            op=op,
            vmin=vmin,
            vmax=vmax,
            cutoff=cutoff,
            palette=palette,
            step=step,
            gust_fast=gust_fast,
        )
        if bins is not None:
            is_dh_snow_scalar = param == "dh_snow" and mode not in ("eps_prob", "eps_spread")
            clamp_low = legend.get("palette", "default") != "prec_meteo" and mode != "eps_prob" and param not in ("gust1h", "gust6h", "gust24h", "sun1h", "sun6h", "sun12h")
            field_hi = resample_field_bbox(field, fx0, fy0, fx1, fy1, rw, rh)
            rgba_hi = apply_discrete_bins_rgba(
                field_hi,
                bins,
                cutoff=eff_cutoff,
                clamp_low=clamp_low,
                symmetric_cutoff=is_dh_snow_scalar,
            )
        else:
            symmetric = param == "dh_snow" and mode not in ("eps_prob", "eps_spread")
            rgba = apply_colormap_rgba(
                field,
                legend["stops"],
                cutoff=eff_cutoff,
                symmetric_cutoff=symmetric,
            )
            img_tmp = resample_rgba_bbox(rgba, fx0, fy0, fx1, fy1, rw, rh)
            if not (param == "snowlmt" and mode == "det"):
                buf = io.BytesIO()
                img_tmp.save(buf, format="PNG", compress_level=1)
                result = (buf.getvalue(), legend)
                with self._mem_lock:
                    self._overlay_png_cache[okey] = result
                    self._overlay_png_cache.move_to_end(okey)
                    while len(self._overlay_png_cache) > 128:
                        self._overlay_png_cache.popitem(last=False)
                return result
            rgba_hi = np.asarray(img_tmp, dtype=np.uint8).copy()

        if param == "snowlmt" and mode == "det":
            show_ground = eff_cutoff is None or eff_cutoff <= 0.0
            if show_ground:
                grid = self.ensure_grid_cache(run_id=run_id)
                ground_mask = (grid["valid_mask"] & (~np.isfinite(field))).astype(np.float32)
                if np.any(ground_mask > 0.5):
                    ground_hi = resample_field_bbox(ground_mask, fx0, fy0, fx1, fy1, rw, rh)
                    rgba_hi[ground_hi > 0.5] = SNOWLMT_GROUND_RGBA

        img = Image.fromarray(rgba_hi, mode="RGBA")
        buf = io.BytesIO()
        img.save(buf, format="PNG", compress_level=1)
        result = (buf.getvalue(), legend)
        with self._mem_lock:
            self._overlay_png_cache[okey] = result
            self._overlay_png_cache.move_to_end(okey)
            while len(self._overlay_png_cache) > 128:
                self._overlay_png_cache.popitem(last=False)
        return result

    def render_merged_contours_png(
        self,
        run_id: str,
        merge_run_ids: Sequence[str],
        param: str,
        hour: int,
        mode: str,
        threshold: Optional[float] = None,
        op: str = "ge",
        bbox: Optional[Tuple[float, float, float, float]] = None,
        out_w: int = 1000,
        gust_fast: bool = False,
        scale: float = 1.0,
    ) -> bytes:
        if param not in ("t2m", "tmax24h", "tmin24h", "tot_prec", "prec1h", "prec3h", "prec6h", "prec12h", "prec24h", "snowlmt", "hzerocl", "gust1h", "gust6h", "gust24h", "sun1h", "sun6h", "sun12h") or mode in ("eps_prob", "eps_spread"):
            return _EMPTY_PNG_1X1
        sc = max(0.5, min(2.5, float(scale)))
        fx0, fy0, fx1, fy1, is_full = parse_bbox_fractions(bbox)
        rw, rh = compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if is_full else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        runs_key = tuple(dict.fromkeys([run_id] + [str(r).strip() for r in merge_run_ids if str(r or "").strip()][:4]))
        ckey = ("merge", runs_key, param, int(hour), mode, bool(gust_fast and param in ("gust6h", "gust24h")), bbox_key, rw, rh, round(sc, 2))
        with self._mem_lock:
            hit = self._contour_png_cache.get(ckey)
            if hit is not None:
                self._contour_png_cache.move_to_end(ckey)
                return hit

        field, _leg, _cut, _bins = self.compute_merged_layer(
            run_id=run_id,
            merge_run_ids=merge_run_ids,
            param=param,
            hour=hour,
            mode=mode,
            threshold=threshold,
            op=op,
            gust_fast=gust_fast,
        )
        png_out = render_scalar_contours_from_field(self._mpl_lock, field, param, fx0, fy0, fx1, fy1, rw, rh, sigma=1.5, scale=sc)
        with self._mem_lock:
            self._contour_png_cache[ckey] = png_out
            self._contour_png_cache.move_to_end(ckey)
            while len(self._contour_png_cache) > 32:
                self._contour_png_cache.popitem(last=False)
        return png_out

    # ---------------- Metadaten & Punkt-Abfrage ----------------

    def get_cache_summary(self, run_id: str, gust_fast: bool = False) -> Dict[str, Dict[str, List[int]]]:
        summary: Dict[str, Dict[str, List[int]]] = {}
        u00 = utc00_hours_for_run(run_id, self.max_hour)
        files_set = self._list_run_files(run_id)
        for p, cfg in self.param_config.items():
            hrs = u00 if p in PARAMS_24H else self.hours_1h
            det_h = [h for h in hrs if self.is_det_cached(run_id, p, h, files_set=files_set)]
            eps_h = (
                [h for h in hrs if self.is_eps_cached(run_id, p, h, gust_fast=gust_fast, files_set=files_set)]
                if cfg.get("eps_supported", True)
                else []
            )
            summary[p] = {"det": det_h, "eps": eps_h}
        return summary

    def get_meta(self, force_run_refresh: bool = False, run_id: Optional[str] = None, gust_fast: bool = False) -> Dict[str, Any]:
        avail = self.list_complete_runs(force=force_run_refresh, limit=self.max_available_runs)
        selected_run = run_id if (run_id and run_id in avail) else avail[0]
        self.ensure_grid_cache(run_id=selected_run)
        self.ensure_relief_png(run_id=selected_run)
        run_dt = parse_run_dt(selected_run)
        hours_meta = []
        for h in self.hours_1h:
            vdt = run_dt + dt.timedelta(hours=h)
            hours_meta.append(
                {
                    "hour": h,
                    "time_utc": vdt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "time_local": format_local_dt(vdt, short=False),
                    "time_short": format_local_dt(vdt, short=True),
                }
            )
        available_runs = []
        for i, r in enumerate(avail):
            dt_r = parse_run_dt(r)
            available_runs.append(
                {
                    "run_id": r,
                    "label": f"{dt_r.strftime('%d.%m. %H')}Z" + (" (aktuell)" if i == 0 else ""),
                    "run_local": format_local_dt(dt_r, short=False),
                    "is_latest": (i == 0),
                }
            )
        return {
            "model": self.model_slug_det,
            "model_label": self.model_label,
            "max_hour": self.max_hour,
            "run_id": selected_run,
            "run_local": format_local_dt(run_dt, short=False),
            "available_runs": available_runs,
            "bounds": {
                "lat_min": LAT_MIN,
                "lat_max": LAT_MAX,
                "lon_min": LON_MIN,
                "lon_max": LON_MAX,
            },
            "grid": {"ny": NY, "nx": NX, "res": RES, "aspect_ratio": round(ASPECT_RATIO, 5)},
            "hours": hours_meta,
            "utc00_hours": utc00_hours_for_run(selected_run, self.max_hour),
            "params_24h": [p for p in self.param_config if p in PARAMS_24H],
            "params": self.param_config,
            "palettes": [{"id": k, "label": v["label"]} for k, v in CUSTOM_PALETTES.items()],
            "cities": GERMAN_CITIES,
            "extra_cities": EXTRA_CITIES,
            "cached": self.get_cache_summary(selected_run, gust_fast=gust_fast),
            "cache_mb": self.get_cache_mb(),
            "max_cache_mb": MAX_CACHE_MB,
            "preload": self.get_preload_status(selected_run, gust_fast=gust_fast)["status"],
        }

    def query_point(
        self,
        run_id: str,
        param: str,
        hour: int,
        lat: float,
        lon: float,
        threshold: Optional[float] = None,
        op: str = "ge",
        include_radar: bool = False,
        include_members: bool = False,
        include_prob_ts: bool = False,
        gust_fast: bool = False,
        skip_ts: bool = False,
    ) -> Dict[str, Any]:
        if param not in self.param_config:
            raise ValueError(f"Unbekannter Parameter: {param}")
        cfg = self.param_config[param]
        eps_supported = bool(cfg.get("eps_supported", True))
        thr = cfg["default_threshold"] if threshold is None else float(threshold)
        op_norm = "le" if op == "le" else "ge"

        grid = self.ensure_grid_cache(run_id=run_id)
        r = int(np.clip(round((LAT_MAX - lat) / RES), 0, NY - 1))
        c = int(np.clip(round((lon - LON_MIN) / RES), 0, NX - 1))

        snap_lat = float(LATS[r])
        snap_lon = float(LONS[c])
        hsurf_val = grid["hsurf_grid"][r, c]
        fr_land_val = grid["fr_land_grid"][r, c]
        is_valid_cell = bool(grid["valid_mask"][r, c])

        nearest_city = None
        min_d2 = 1e9
        cos_lat = math.cos(math.radians(snap_lat))
        for city in GERMAN_CITIES:
            dlat = city["lat"] - snap_lat
            dlon = (city["lon"] - snap_lon) * cos_lat
            d2 = dlat * dlat + dlon * dlon
            if d2 < min_d2:
                min_d2 = d2
                nearest_city = (city["name"], math.sqrt(d2) * 111.32)

        decs = int(cfg.get("decimals", 1))

        def _fmt_num(v: Any, nd: int = 2) -> Optional[float]:
            if v is None:
                return None
            fv = float(v)
            if not math.isfinite(fv):
                return None
            return round(fv, nd)

        files_set = self._list_run_files(run_id)
        det_val = None
        det_cached_now = self.is_det_cached(run_id, param, hour, files_set=files_set)
        if det_cached_now:
            det_val = _fmt_num(self.get_derived_det(run_id, param, hour)[r, c], nd=1 if decs == 0 else 2)

        eps_avail = eps_supported and self.is_eps_cached(run_id, param, hour, gust_fast=gust_fast, files_set=files_set)
        eps_members: List[Optional[float]] = []
        eps_stats: Dict[str, Optional[float]] = {
            "mean": None,
            "p50": None,
            "p10": None,
            "p90": None,
            "min": None,
            "max": None,
            "spread": None,
            "prob": None,
        }
        if eps_avail:
            stack = self.get_derived_eps(run_id, param, hour, gust_fast=gust_fast)
            vec = stack[:, r, c].astype(np.float64)
            eps_members = [_fmt_num(x) for x in vec]
            valid = vec[np.isfinite(vec)]
            if valid.size:
                p10, p50, p90 = np.percentile(valid, [10, 50, 90])
                hits = np.sum((valid <= thr) if op_norm == "le" else (valid >= thr))
                eps_stats = {
                    "mean": _fmt_num(np.mean(valid)),
                    "p50": _fmt_num(p50),
                    "p10": _fmt_num(p10),
                    "p90": _fmt_num(p90),
                    "min": _fmt_num(np.min(valid)),
                    "max": _fmt_num(np.max(valid)),
                    "spread": _fmt_num(p90 - p10),
                    "prob": round(float(hits / valid.size * 100.0), 1),
                }

        height_analysis: Optional[Dict[str, Any]] = None
        if param in ("snowlmt", "hzerocl"):
            h_m = _fmt_num(hsurf_val, nd=0)
            at_ground = bool(param == "snowlmt" and det_cached_now and det_val is None and is_valid_cell)
            diff_m: Optional[int] = None
            phase_badge = "–"
            summary_txt = "Noch nicht im Cache"
            if at_ground:
                phase_badge = "❄️ Schnee bis zum Boden"
                summary_txt = "Unter / an Modellhöhe"
            elif det_val is not None and h_m is not None:
                diff_m = int(round(det_val - h_m))
                if param == "snowlmt":
                    if diff_m <= 150:
                        phase_badge = "❄️ Schnee" if diff_m <= 0 else "🌨️ Schnee / Schneeregen"
                    elif diff_m <= 350:
                        phase_badge = "🌨️ Übergangsbereich"
                    else:
                        phase_badge = "🌧️ Regen (bei NS)"
                else:
                    if diff_m <= 0:
                        phase_badge = "🧊 Frost-Niveau (≤ Boden)"
                    elif diff_m <= 300:
                        phase_badge = "🌡️ Knapp über 0 °C"
                    else:
                        phase_badge = "🌡️ Über 0 °C am Boden"
                summary_txt = f"+{diff_m} m über Ort" if diff_m >= 0 else f"{diff_m} m unter Ort"

            comp_param = "hzerocl" if param == "snowlmt" else "snowlmt"
            comp_label = "Nullgradgrenze" if comp_param == "hzerocl" else "Schneefallgrenze"
            comp_val: Optional[float] = None
            comp_at_ground = False
            comp_cached = self.is_det_cached(run_id, comp_param, hour, files_set=files_set)
            if comp_cached:
                comp_val = _fmt_num(self.get_derived_det(run_id, comp_param, hour)[r, c], nd=0)
                if comp_param == "snowlmt" and comp_val is None and is_valid_cell:
                    comp_at_ground = True

            height_analysis = {
                "hsurf_m": h_m,
                "at_ground": at_ground,
                "diff_m": diff_m,
                "phase_badge": phase_badge,
                "summary": summary_txt,
                "companion": {
                    "param": comp_param,
                    "label": comp_label,
                    "cached": comp_cached,
                    "value_m": comp_val,
                    "at_ground": comp_at_ground,
                },
            }

        timeseries: Optional[List[Dict[str, Any]]] = None
        if not skip_ts:
            run_dt = parse_run_dt(run_id)
            ts_hours = utc00_hours_for_run(run_id, self.max_hour) if param in PARAMS_24H else self.hours_1h
            timeseries = []
            for h in ts_hours:
                det_c = self.is_det_cached(run_id, param, h, files_set=files_set)
                eps_c = eps_supported and self.is_eps_cached(run_id, param, h, gust_fast=gust_fast, files_set=files_set)
                if param not in PARAMS_24H and not det_c and not eps_c and (h % 3 != 0):
                    continue
                vdt = run_dt + dt.timedelta(hours=h)
                d_pt = None
                d_at_ground = False
                if det_c:
                    d_pt = _fmt_num(self.get_derived_det(run_id, param, h)[r, c], nd=1 if decs == 0 else 2)
                    if param == "snowlmt" and d_pt is None and is_valid_cell:
                        d_at_ground = True
                e_mean = e_p10 = e_p50 = e_p90 = e_prob = None
                e_members: Optional[List[Optional[float]]] = None
                if eps_c:
                    s_mean, s_p10, s_p50, s_p90 = self._get_eps_summary(run_id, param, h, gust_fast=gust_fast)
                    e_mean = _fmt_num(s_mean[r, c])
                    e_p10 = _fmt_num(s_p10[r, c])
                    e_p50 = _fmt_num(s_p50[r, c])
                    e_p90 = _fmt_num(s_p90[r, c])
                    if include_members or include_prob_ts:
                        vec_h = self.get_derived_eps(run_id, param, h, gust_fast=gust_fast)[:, r, c].astype(np.float64)
                        if include_members:
                            e_members = [_fmt_num(x) for x in vec_h]
                        if include_prob_ts:
                            valid_h = vec_h[np.isfinite(vec_h)]
                            if valid_h.size:
                                hits_h = np.sum((valid_h <= thr) if op_norm == "le" else (valid_h >= thr))
                                e_prob = round(float(hits_h / valid_h.size * 100.0), 1)
                item: Dict[str, Any] = {
                    "hour": h,
                    "time_local": format_local_dt(vdt, short=False),
                    "time_short": format_local_dt(vdt, short=True),
                    "det": d_pt,
                    "eps_mean": e_mean,
                    "eps_p10": e_p10,
                    "eps_p50": e_p50,
                    "eps_p90": e_p90,
                }
                if include_prob_ts:
                    item["eps_prob"] = e_prob
                if include_members:
                    item["eps_members"] = e_members
                if param == "snowlmt":
                    item["det_at_ground"] = d_at_ground
                timeseries.append(item)

        radar_info: Optional[Dict[str, Any]] = None
        if include_radar or _SHARED_RADAR_CACHE is not None:
            try:
                rdata = self.get_radar_hymecng_data(force_refresh=False) if include_radar else _SHARED_RADAR_CACHE
                if rdata is not None:
                    code = int(rdata["grid_classes"][r, c])
                    if code in HYMECNG_CLASSES:
                        cinfo = HYMECNG_CLASSES[code]
                        rc, gc, bc, ac = cinfo["rgba"]
                        radar_info = {
                            "code": code,
                            "label": cinfo["label"],
                            "color": f"rgba({rc},{gc},{bc},{round(ac/255.0, 2)})" if ac > 0 else "transparent",
                            "time_local": rdata["time_local"],
                        }
            except Exception:
                radar_info = None

        return {
            "run_id": run_id,
            "param": param,
            "unit": cfg["unit"],
            "label": cfg["label"],
            "decimals": decs,
            "eps_supported": eps_supported,
            "hour": hour,
            "threshold": thr,
            "op": op_norm,
            "lat": round(snap_lat, 4),
            "lon": round(snap_lon, 4),
            "hsurf_m": _fmt_num(hsurf_val, nd=0 if decs == 0 else 2),
            "is_land": bool(fr_land_val >= 0.5),
            "nearest_city": nearest_city[0] if nearest_city else None,
            "nearest_km": round(nearest_city[1], 1) if nearest_city else None,
            "det": det_val,
            "eps_available": eps_avail,
            "eps_members": eps_members,
            "eps_stats": eps_stats,
            "height_analysis": height_analysis,
            "radar": radar_info,
            "timeseries": timeseries,
            "ts_skipped": bool(skip_ts),
        }

    def query_point_compare(
        self,
        run_id: str,
        compare_runs: Sequence[str],
        param: str,
        hour: int,
        lat: float,
        lon: float,
        threshold: Optional[float] = None,
        op: str = "ge",
        gust_fast: bool = False,
        include_prob: bool = True,
    ) -> Dict[str, Any]:
        """Liefert zeitlich (valid_utc) abgeglichene Standort-Zeitreihen für bis zu 4 Läufe (Det, EPS & Wahrsch.)."""
        if param not in self.param_config:
            raise ValueError(f"Unbekannter Parameter: {param}")
        cfg = self.param_config[param]
        eps_supported = bool(cfg.get("eps_supported", True))
        thr = cfg["default_threshold"] if threshold is None else float(threshold)
        op_norm = "le" if op == "le" else "ge"
        decs = int(cfg.get("decimals", 1))
        nd = 1 if decs == 0 else 2

        grid = self.ensure_grid_cache(run_id=run_id)
        r = int(np.clip(round((LAT_MAX - lat) / RES), 0, NY - 1))
        c = int(np.clip(round((lon - LON_MIN) / RES), 0, NX - 1))
        snap_lat = float(LATS[r])
        snap_lon = float(LONS[c])
        hsurf_val = grid["hsurf_grid"][r, c]

        nearest_city = None
        min_d2 = 1e9
        cos_lat = math.cos(math.radians(snap_lat))
        for city in GERMAN_CITIES:
            dlat = city["lat"] - snap_lat
            dlon = (city["lon"] - snap_lon) * cos_lat
            d2 = dlat * dlat + dlon * dlon
            if d2 < min_d2:
                min_d2 = d2
                nearest_city = (city["name"], math.sqrt(d2) * 111.32)

        def _fmt(v: Any, digits: int = nd) -> Optional[float]:
            if v is None:
                return None
            fv = float(v)
            return round(fv, digits) if math.isfinite(fv) else None

        base_dt = parse_run_dt(run_id)
        all_runs: List[str] = [run_id]
        for cr in compare_runs:
            crs = str(cr or "").strip()
            if crs and crs not in all_runs and len(all_runs) < 5:
                all_runs.append(crs)

        # Gemeinsame Zielzeit-Achse abgeleitet vom Basislauf (alle relevanten gecachten Stunden + 3h-Raster)
        files_by_run: Dict[str, set] = {rid_i: self._list_run_files(rid_i) for rid_i in all_runs}
        raw_hours = utc00_hours_for_run(run_id, self.max_hour) if param in PARAMS_24H else self.hours_1h
        ts_hours: List[int] = []
        for h in raw_hours:
            if param in PARAMS_24H or h % 3 == 0 or h == int(hour):
                ts_hours.append(h)
                continue
            any_cached = False
            for rid_i in all_runs:
                rh_i, _dh = compute_ref_hour(run_id, rid_i, h, self.max_hour)
                fs_i = files_by_run[rid_i]
                if rh_i is not None and (
                    self.is_det_cached(rid_i, param, rh_i, files_set=fs_i)
                    or (eps_supported and self.is_eps_cached(rid_i, param, rh_i, gust_fast=gust_fast, files_set=fs_i))
                ):
                    any_cached = True
                    break
            if any_cached:
                ts_hours.append(h)

        timeline = []
        for h in ts_hours:
            vdt = base_dt + dt.timedelta(hours=h)
            timeline.append(
                {
                    "hour": h,
                    "valid_utc": vdt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "time_short": format_local_dt(vdt, short=True),
                    "time_local": format_local_dt(vdt, short=False),
                }
            )

        raw_p = cfg["raw_param"]
        runs_payload: List[Dict[str, Any]] = []
        for idx_r, rid in enumerate(all_runs):
            fs_r = files_by_run[rid]
            delta_h = int(round((base_dt - parse_run_dt(rid)).total_seconds() / 3600.0))
            det_vals: List[Optional[float]] = []
            mean_vals: List[Optional[float]] = []
            p50_vals: List[Optional[float]] = []
            p10_vals: List[Optional[float]] = []
            p90_vals: List[Optional[float]] = []
            spread_vals: List[Optional[float]] = []
            prob_vals: List[Optional[float]] = []
            c_det = 0
            c_eps = 0

            need_align = delta_h > 0 and param in ("tot_prec", "snow_prec", "dh_snow")
            det_align_val: Optional[float] = None
            eps_align_vec: Optional[np.ndarray] = None
            if need_align and delta_h <= self.max_hour:
                if self.is_raw_det_cached(rid, raw_p, delta_h, files_set=fs_r):
                    det_align_val = float(self.get_det_grid(rid, raw_p, delta_h)[r, c])
                if eps_supported and self.is_raw_eps_cached(rid, raw_p, delta_h, files_set=fs_r):
                    eps_align_vec = self.get_eps_grid(rid, raw_p, delta_h)[:, r, c].astype(np.float64)

            for h in ts_hours:
                rh = h + delta_h
                in_range = 0 <= rh <= self.max_hour and not (param in ("gust1h", "gust6h", "gust24h", "sun1h", "sun6h", "sun12h") and rh <= 0)
                dv = None
                mv = p50v = p10v = p90v = spv = prv = None
                if in_range:
                    if self.is_det_cached(rid, param, rh, files_set=fs_r):
                        c_det += 1
                        if need_align and det_align_val is not None and math.isfinite(det_align_val):
                            raw_v = float(self.get_det_grid(rid, raw_p, rh)[r, c])
                            if math.isfinite(raw_v):
                                dv = _fmt(raw_v - det_align_val if param == "dh_snow" else max(0.0, raw_v - det_align_val))
                        else:
                            dv = _fmt(self.get_derived_det(rid, param, rh)[r, c])
                    if eps_supported and self.is_eps_cached(rid, param, rh, gust_fast=gust_fast, files_set=fs_r):
                        c_eps += 1
                        if not include_prob and not (need_align and eps_align_vec is not None):
                            s_mean, s_p10, s_p50, s_p90 = self._get_eps_summary(rid, param, rh, gust_fast=gust_fast)
                            mv = _fmt(s_mean[r, c])
                            p10_f = float(s_p10[r, c])
                            p90_f = float(s_p90[r, c])
                            p10v = _fmt(p10_f)
                            p50v = _fmt(s_p50[r, c])
                            p90v = _fmt(p90_f)
                            spv = _fmt(p90_f - p10_f) if (math.isfinite(p10_f) and math.isfinite(p90_f)) else None
                        else:
                            if need_align and eps_align_vec is not None:
                                vec = self.get_eps_grid(rid, raw_p, rh)[:, r, c].astype(np.float64)
                                vec = (vec - eps_align_vec) if param == "dh_snow" else np.maximum(0.0, vec - eps_align_vec)
                            else:
                                vec = self.get_derived_eps(rid, param, rh, gust_fast=gust_fast)[:, r, c].astype(np.float64)
                            valid_v = vec[np.isfinite(vec)]
                            if valid_v.size:
                                p10_x, p50_x, p90_x = np.percentile(valid_v, [10, 50, 90])
                                mv = _fmt(np.mean(valid_v))
                                p10v = _fmt(p10_x)
                                p50v = _fmt(p50_x)
                                p90v = _fmt(p90_x)
                                spv = _fmt(p90_x - p10_x)
                                if include_prob:
                                    hits = np.sum((valid_v <= thr) if op_norm == "le" else (valid_v >= thr))
                                    prv = round(float(hits / valid_v.size * 100.0), 1)
                det_vals.append(dv)
                mean_vals.append(mv)
                p50_vals.append(p50v)
                p10_vals.append(p10v)
                p90_vals.append(p90v)
                spread_vals.append(spv)
                prob_vals.append(prv)

            runs_payload.append(
                {
                    "run_id": rid,
                    "label": format_run_short(rid),
                    "delta_h": delta_h,
                    "is_base": (idx_r == 0),
                    "cached_det": c_det,
                    "cached_eps": c_eps,
                    "det": det_vals,
                    "eps_mean": mean_vals,
                    "eps_p50": p50_vals,
                    "eps_p10": p10_vals,
                    "eps_p90": p90_vals,
                    "eps_spread": spread_vals,
                    "eps_prob": prob_vals,
                }
            )

        return {
            "base_run": run_id,
            "param": param,
            "label": cfg["label"],
            "unit": cfg["unit"],
            "decimals": decs,
            "eps_supported": eps_supported,
            "hour": int(hour),
            "threshold": thr,
            "op": op_norm,
            "lat": round(snap_lat, 4),
            "lon": round(snap_lon, 4),
            "hsurf_m": _fmt(hsurf_val, digits=0),
            "nearest_city": nearest_city[0] if nearest_city else None,
            "nearest_km": round(nearest_city[1], 1) if nearest_city else None,
            "timeline": timeline,
            "runs": runs_payload,
            "mean_run": compute_run_compare_mean_series(runs_payload, len(ts_hours), digits=nd),
        }

    def query_point_merged(
        self,
        run_id: str,
        merge_run_ids: Sequence[str],
        param: str,
        hour: int,
        lat: float,
        lon: float,
        threshold: Optional[float] = None,
        op: str = "ge",
        include_radar: bool = False,
        include_members: bool = False,
        include_prob_ts: bool = False,
        gust_fast: bool = False,
        skip_ts: bool = False,
    ) -> Dict[str, Any]:
        if param not in self.param_config:
            raise ValueError(f"Unbekannter Parameter: {param}")
        cfg = self.param_config[param]
        eps_supported = bool(cfg.get("eps_supported", True))
        thr = cfg["default_threshold"] if threshold is None else float(threshold)
        op_norm = "le" if op == "le" else "ge"
        decs = int(cfg.get("decimals", 1))
        nd = 1 if decs == 0 else 2

        all_runs, common_start_dt, ov_min_h, ov_max_h = compute_merge_overlap(
            run_id, merge_run_ids, lambda _r: self.max_hour
        )
        if ov_max_h < ov_min_h:
            raise ValueError(f"Die gewählten {self.model_label}-Läufe haben keinen gemeinsamen Überlappungszeitraum.")
        eff_hour = max(ov_min_h, min(ov_max_h, int(hour)))

        grid = self.ensure_grid_cache(run_id=run_id)
        r = int(np.clip(round((LAT_MAX - lat) / RES), 0, NY - 1))
        c = int(np.clip(round((lon - LON_MIN) / RES), 0, NX - 1))
        snap_lat = float(LATS[r])
        snap_lon = float(LONS[c])
        hsurf_val = grid["hsurf_grid"][r, c]
        fr_land_val = grid["fr_land_grid"][r, c]

        nearest_city = None
        min_d2 = 1e9
        cos_lat = math.cos(math.radians(snap_lat))
        for city in GERMAN_CITIES:
            dlat = city["lat"] - snap_lat
            dlon = (city["lon"] - snap_lon) * cos_lat
            d2 = dlat * dlat + dlon * dlon
            if d2 < min_d2:
                min_d2 = d2
                nearest_city = (city["name"], math.sqrt(d2) * 111.32)

        def _fmt_num(v: Any, digits: int = nd) -> Optional[float]:
            if v is None:
                return None
            fv = float(v)
            return round(fv, digits) if math.isfinite(fv) else None

        raw_p = cfg["raw_param"]
        need_align = param in ("tot_prec", "snow_prec", "dh_snow") and len(all_runs) > 1
        newest_rid = max(all_runs, key=lambda x: parse_run_dt(x))
        align_hs = [
            int(round((common_start_dt - parse_run_dt(rid)).total_seconds() / 3600.0)) if need_align else 0
            for rid in all_runs
        ]
        aligned_from = newest_rid if any(a > 0 for a in align_hs) else None

        files_by_run = [self._list_run_files(rid) for rid in all_runs]

        # Preload alignment bases if cached
        det_bases: List[Optional[float]] = []
        eps_bases: List[Optional[np.ndarray]] = []
        for idx_r, (rid, ah) in enumerate(zip(all_runs, align_hs)):
            db: Optional[float] = None
            eb: Optional[np.ndarray] = None
            fs_r = files_by_run[idx_r]
            if ah > 0 and ah <= self.max_hour:
                if self.is_raw_det_cached(rid, raw_p, ah, files_set=fs_r):
                    db = float(self.get_det_grid(rid, raw_p, ah)[r, c])
                if eps_supported and self.is_raw_eps_cached(rid, raw_p, ah, files_set=fs_r):
                    eb = self.get_eps_grid(rid, raw_p, ah)[:, r, c].astype(np.float64)
            det_bases.append(db)
            eps_bases.append(eb)

        def _det_at(idx_r: int, rh: int) -> Optional[float]:
            rid = all_runs[idx_r]
            ah = align_hs[idx_r]
            if rh < 0 or rh > self.max_hour or (param in ("gust1h", "gust6h", "gust24h", "sun1h", "sun6h", "sun12h") and rh <= 0):
                return None
            if not self.is_det_cached(rid, param, rh, files_set=files_by_run[idx_r]):
                return None
            if ah > 0:
                if rh == ah:
                    return 0.0
                db = det_bases[idx_r]
                if db is None or not math.isfinite(db):
                    return None
                raw_v = float(self.get_det_grid(rid, raw_p, rh)[r, c])
                if not math.isfinite(raw_v):
                    return None
                return _fmt_num(raw_v - db if param == "dh_snow" else max(0.0, raw_v - db))
            return _fmt_num(self.get_derived_det(rid, param, rh)[r, c])

        def _eps_vec_at(idx_r: int, rh: int) -> Optional[np.ndarray]:
            if not eps_supported:
                return None
            rid = all_runs[idx_r]
            ah = align_hs[idx_r]
            if rh < 0 or rh > self.max_hour or (param in ("gust1h", "gust6h", "gust24h", "sun1h", "sun6h", "sun12h") and rh <= 0):
                return None
            if not self.is_eps_cached(rid, param, rh, gust_fast=gust_fast, files_set=files_by_run[idx_r]):
                return None
            if ah > 0:
                if rh == ah:
                    cur = self.get_eps_grid(rid, raw_p, rh)[:, r, c].astype(np.float64)
                    return np.where(np.isfinite(cur), 0.0, np.nan)
                eb = eps_bases[idx_r]
                if eb is None:
                    return None
                cur = self.get_eps_grid(rid, raw_p, rh)[:, r, c].astype(np.float64)
                return (cur - eb) if param == "dh_snow" else np.maximum(0.0, cur - eb)
            return self.get_derived_eps(rid, param, rh, gust_fast=gust_fast)[:, r, c].astype(np.float64)

        det_values: List[Dict[str, Any]] = []
        det_finite: List[float] = []
        eps_vecs: List[np.ndarray] = []
        eps_member_runs: List[int] = []
        eps_runs_used = 0
        for idx_r, rid in enumerate(all_runs):
            rh, _dh = compute_ref_hour(run_id, rid, eff_hour, self.max_hour)
            dv = _det_at(idx_r, rh) if rh is not None else None
            det_values.append({"run_id": rid, "label": format_run_short(rid), "value": dv})
            if dv is not None:
                det_finite.append(dv)
            if rh is not None:
                vec = _eps_vec_at(idx_r, rh)
                if vec is not None:
                    eps_vecs.append(vec)
                    eps_member_runs.extend([idx_r] * int(vec.size))
                    eps_runs_used += 1

        det_val = _fmt_num(sum(det_finite) / len(det_finite)) if det_finite else None
        eps_avail = len(eps_vecs) > 0
        eps_members: List[Optional[float]] = []
        eps_stats: Dict[str, Optional[float]] = {
            "mean": None, "p50": None, "p10": None, "p90": None,
            "min": None, "max": None, "spread": None, "prob": None,
        }
        if eps_avail:
            pooled_vec = np.concatenate(eps_vecs, axis=0)
            eps_members = [_fmt_num(x) for x in pooled_vec]
            valid = pooled_vec[np.isfinite(pooled_vec)]
            if valid.size:
                p10, p50, p90 = np.percentile(valid, [10, 50, 90])
                hits = np.sum((valid <= thr) if op_norm == "le" else (valid >= thr))
                eps_stats = {
                    "mean": _fmt_num(np.mean(valid)),
                    "p50": _fmt_num(p50),
                    "p10": _fmt_num(p10),
                    "p90": _fmt_num(p90),
                    "min": _fmt_num(np.min(valid)),
                    "max": _fmt_num(np.max(valid)),
                    "spread": _fmt_num(p90 - p10),
                    "prob": round(float(hits / valid.size * 100.0), 1),
                }

        timeseries: Optional[List[Dict[str, Any]]] = None
        if not skip_ts:
            run_dt = parse_run_dt(run_id)
            raw_ts = utc00_hours_for_run(run_id, self.max_hour) if param in PARAMS_24H else self.hours_1h
            ts_hours = [h for h in raw_ts if ov_min_h <= h <= ov_max_h]
            timeseries = []
            for h in ts_hours:
                vdt = run_dt + dt.timedelta(hours=h)
                det_runs_h: List[Optional[float]] = []
                det_fin_h: List[float] = []
                eps_vecs_h: List[np.ndarray] = []
                for idx_r, rid in enumerate(all_runs):
                    rh, _dh = compute_ref_hour(run_id, rid, h, self.max_hour)
                    dv = _det_at(idx_r, rh) if rh is not None else None
                    det_runs_h.append(dv)
                    if dv is not None:
                        det_fin_h.append(dv)
                    if rh is not None:
                        ev = _eps_vec_at(idx_r, rh)
                        if ev is not None:
                            eps_vecs_h.append(ev)
                d_pt = _fmt_num(sum(det_fin_h) / len(det_fin_h)) if det_fin_h else None
                e_mean = e_p10 = e_p50 = e_p90 = e_prob = None
                e_members: Optional[List[Optional[float]]] = None
                if eps_vecs_h:
                    pv = np.concatenate(eps_vecs_h, axis=0)
                    valid_h = pv[np.isfinite(pv)]
                    if valid_h.size:
                        p10_h, p50_h, p90_h = np.percentile(valid_h, [10, 50, 90])
                        e_mean = _fmt_num(np.mean(valid_h))
                        e_p10 = _fmt_num(p10_h)
                        e_p50 = _fmt_num(p50_h)
                        e_p90 = _fmt_num(p90_h)
                        if include_prob_ts:
                            hits_h = np.sum((valid_h <= thr) if op_norm == "le" else (valid_h >= thr))
                            e_prob = round(float(hits_h / valid_h.size * 100.0), 1)
                    if include_members:
                        e_members = [_fmt_num(x) for x in pv]
                item: Dict[str, Any] = {
                    "hour": h,
                    "time_local": format_local_dt(vdt, short=False),
                    "time_short": format_local_dt(vdt, short=True),
                    "det": d_pt,
                    "det_runs": det_runs_h,
                    "eps_mean": e_mean,
                    "eps_p10": e_p10,
                    "eps_p50": e_p50,
                    "eps_p90": e_p90,
                }
                if include_prob_ts:
                    item["eps_prob"] = e_prob
                if include_members:
                    item["eps_members"] = e_members
                timeseries.append(item)

        radar_info: Optional[Dict[str, Any]] = None
        if include_radar or _SHARED_RADAR_CACHE is not None:
            try:
                rdata = self.get_radar_hymecng_data(force_refresh=False) if include_radar else _SHARED_RADAR_CACHE
                if rdata is not None:
                    code = int(rdata["grid_classes"][r, c])
                    if code in HYMECNG_CLASSES:
                        cinfo = HYMECNG_CLASSES[code]
                        rc, gc, bc, ac = cinfo["rgba"]
                        radar_info = {
                            "code": code,
                            "label": cinfo["label"],
                            "color": f"rgba({rc},{gc},{bc},{round(ac/255.0, 2)})" if ac > 0 else "transparent",
                            "time_local": rdata["time_local"],
                        }
            except Exception:
                radar_info = None

        return {
            "run_id": run_id,
            "param": param,
            "unit": cfg["unit"],
            "label": cfg["label"],
            "decimals": decs,
            "eps_supported": eps_supported,
            "hour": eff_hour,
            "threshold": thr,
            "op": op_norm,
            "lat": round(snap_lat, 4),
            "lon": round(snap_lon, 4),
            "hsurf_m": _fmt_num(hsurf_val, digits=0 if decs == 0 else 2),
            "is_land": bool(fr_land_val >= 0.5),
            "nearest_city": nearest_city[0] if nearest_city else None,
            "nearest_km": round(nearest_city[1], 1) if nearest_city else None,
            "det": det_val,
            "eps_available": eps_avail,
            "eps_members": eps_members,
            "eps_stats": eps_stats,
            "height_analysis": None,
            "radar": radar_info,
            "timeseries": timeseries,
            "ts_skipped": bool(skip_ts),
            "merged_info": {
                "runs": [{"run_id": rid, "label": format_run_short(rid)} for rid in all_runs],
                "det_count": len(all_runs),
                "eps_member_count": len(eps_members),
                "eps_runs_used": eps_runs_used,
                "overlap_min_h": ov_min_h,
                "overlap_max_h": ov_max_h,
                "aligned_from": aligned_from,
                "det_values": det_values,
                "eps_member_runs": eps_member_runs,
            },
        }

    # ---------------- DWD Live-Radar (HymecNG ODIM_H5) ----------------

    def get_radar_hymecng_data(self, force_refresh: bool = False) -> Dict[str, Any]:
        """Lädt und dekodiert das aktuelle DWD-HymecNG-Radarkomposit (~75 KB) mit ETag/304 & globalem Lock.
        WICHTIG: NIEMALS /dataset1/data1/legend über netCDF4 lesen (Segfault in libnetcdf)!"""
        global _SHARED_RADAR_CACHE, _SHARED_RADAR_ETAG, _SHARED_RADAR_LAST_MOD
        if not _HAS_NETCDF4 or not _HAS_PYPROJ:
            raise RuntimeError("Für das DWD-Live-Radar werden 'netCDF4' und 'pyproj' benötigt.")
        with self._radar_lock:
            now = time.time()
            if (
                not force_refresh
                and _SHARED_RADAR_CACHE is not None
                and (now - _SHARED_RADAR_CACHE["fetched_at"]) < RADAR_CACHE_TTL_S
            ):
                return _SHARED_RADAR_CACHE

            self.radar_h5_path.parent.mkdir(parents=True, exist_ok=True)
            use_disk = (
                not force_refresh
                and self.radar_h5_path.exists()
                and (now - self.radar_h5_path.stat().st_mtime) < RADAR_CACHE_TTL_S
            )
            if not use_disk:
                not_modified = False
                if _HTTP_POOL is not None and urllib3 is not None and self.radar_h5_path.exists() and (_SHARED_RADAR_ETAG or _SHARED_RADAR_LAST_MOD):
                    cond_hdrs = {"User-Agent": USER_AGENT}
                    if _SHARED_RADAR_ETAG:
                        cond_hdrs["If-None-Match"] = _SHARED_RADAR_ETAG
                    if _SHARED_RADAR_LAST_MOD:
                        cond_hdrs["If-Modified-Since"] = _SHARED_RADAR_LAST_MOD
                    try:
                        resp = _HTTP_POOL.request("GET", DWD_RADAR_HYMECNG_URL, headers=cond_hdrs, timeout=urllib3.Timeout(connect=4.0, read=20.0))
                        if int(resp.status) == 304 and _SHARED_RADAR_CACHE is not None:
                            _SHARED_RADAR_CACHE["fetched_at"] = now
                            return _SHARED_RADAR_CACHE
                        if int(resp.status) == 200:
                            raw = bytes(resp.data)
                            _SHARED_RADAR_ETAG = str(resp.headers.get("ETag") or "")
                            _SHARED_RADAR_LAST_MOD = str(resp.headers.get("Last-Modified") or "")
                            tmp = self.radar_h5_path.parent / f"{self.radar_h5_path.stem}.{os.getpid()}.{threading.get_ident()}.tmp.h5"
                            try:
                                tmp.write_bytes(raw)
                                os.replace(tmp, self.radar_h5_path)
                            except Exception:
                                tmp.unlink(missing_ok=True)
                                raise
                            not_modified = True
                    except Exception:
                        pass
                if not not_modified:
                    raw = http_get_bytes(DWD_RADAR_HYMECNG_URL, timeout=20, retries=3)
                    tmp = self.radar_h5_path.parent / f"{self.radar_h5_path.stem}.{os.getpid()}.{threading.get_ident()}.tmp.h5"
                    try:
                        tmp.write_bytes(raw)
                        os.replace(tmp, self.radar_h5_path)
                    except Exception:
                        tmp.unlink(missing_ok=True)
                        raise

            ds = netCDF4.Dataset(str(self.radar_h5_path), mode="r")
            try:
                what_g = ds.groups["what"]
                date_s = str(what_g.getncattr("date"))
                time_s = str(what_g.getncattr("time"))
                where_g = ds.groups["where"]
                projdef = str(where_g.getncattr("projdef"))
                xsize = int(where_g.getncattr("xsize"))
                ysize = int(where_g.getncattr("ysize"))
                xscale = float(where_g.getncattr("xscale"))
                yscale = float(where_g.getncattr("yscale"))
                # Nur /dataset1/data1/data lesen (legend NIEMALS anfassen!)
                arr = np.asarray(ds.groups["dataset1"].groups["data1"].variables["data"][:], dtype=np.uint8)
            finally:
                ds.close()

            try:
                obs_dt = dt.datetime.strptime(f"{date_s}{time_s}", "%Y%m%d%H%M%S").replace(tzinfo=dt.timezone.utc)
                time_utc = obs_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
                time_local = format_local_dt(obs_dt, short=False)
            except Exception:
                time_utc = f"{date_s}T{time_s}Z"
                time_local = time_utc

            global _SHARED_RADAR_D2_LUT
            grid = self.ensure_grid_cache()
            # Gecachte Nearest-Neighbor-LUT vom Radar-Raster auf das ICON-D2-Gitter
            if (
                _SHARED_RADAR_D2_LUT is None
                or _SHARED_RADAR_D2_LUT[3:] != (projdef, xsize, ysize, xscale, yscale)
            ):
                tr = _PYPROJ_TRANSFORMER_CACHE.get(projdef)
                if tr is None:
                    tr = Transformer.from_crs("EPSG:4326", projdef, always_xy=True)
                    _PYPROJ_TRANSFORMER_CACHE[projdef] = tr
                lat2d, lon2d = np.meshgrid(LATS, LONS, indexing="ij")
                gx, gy = tr.transform(lon2d, lat2d)
                col = np.rint(gx / xscale).astype(np.int32)
                row = np.rint(-gy / yscale).astype(np.int32)
                ok = (row >= 0) & (row < ysize) & (col >= 0) & (col < xsize)
                _SHARED_RADAR_D2_LUT = (row, col, ok, projdef, xsize, ysize, xscale, yscale)
            r_d2, c_d2, ok_d2 = _SHARED_RADAR_D2_LUT[:3]
            grid_classes = np.full((NY, NX), 255, dtype=np.uint8)
            grid_classes[ok_d2] = arr[r_d2[ok_d2], c_d2[ok_d2]]

            # Live-Höhenstatistik anhand HSURF ableiten
            hsurf = grid["hsurf_grid"]
            valid_h = np.isfinite(hsurf)
            counts: Dict[str, int] = {}
            for code in range(1, 11):
                cnt = int(np.sum(grid_classes == code))
                if cnt > 0:
                    counts[str(code)] = cnt

            observed_snowline: Dict[str, Any] = {}
            m_sr = (grid_classes == 6) & valid_h
            if int(np.sum(m_sr)) >= 5:
                q25, q50, q75 = np.percentile(hsurf[m_sr], [25, 50, 75])
                observed_snowline["snow_rain"] = {
                    "count": int(np.sum(m_sr)),
                    "p25": int(round(float(q25))),
                    "p50": int(round(float(q50))),
                    "p75": int(round(float(q75))),
                }
            m_sn = (grid_classes == 7) & valid_h
            if int(np.sum(m_sn)) >= 10:
                q10, q50, q90 = np.percentile(hsurf[m_sn], [10, 50, 90])
                observed_snowline["snow"] = {
                    "count": int(np.sum(m_sn)),
                    "p10": int(round(float(q10))),
                    "p50": int(round(float(q50))),
                    "p90": int(round(float(q90))),
                }
            m_rn = (grid_classes == 3) & valid_h
            if int(np.sum(m_rn)) >= 10:
                q50, q90 = np.percentile(hsurf[m_rn], [50, 90])
                observed_snowline["rain"] = {
                    "count": int(np.sum(m_rn)),
                    "p50": int(round(float(q50))),
                    "p90": int(round(float(q90))),
                }
            fz_cnt = int(np.sum((grid_classes == 4) | (grid_classes == 5)))
            if fz_cnt > 0:
                observed_snowline["freezing"] = {"count": fz_cnt}

            _SHARED_RADAR_CACHE = {
                "fetched_at": now,
                "time_utc": time_utc,
                "time_local": time_local,
                "projdef": projdef,
                "xsize": xsize,
                "ysize": ysize,
                "xscale": xscale,
                "yscale": yscale,
                "arr": arr,
                "grid_classes": grid_classes,
                "counts": counts,
                "observed_snowline": observed_snowline,
            }
            return _SHARED_RADAR_CACHE

    def get_radar_hymecng_meta(self, force_refresh: bool = False) -> Dict[str, Any]:
        rdata = self.get_radar_hymecng_data(force_refresh=force_refresh)
        classes_list = []
        for code in range(1, 11):
            cinfo = HYMECNG_CLASSES[code]
            rc, gc, bc, ac = cinfo["rgba"]
            classes_list.append({
                "code": code,
                "key": cinfo["key"],
                "label": cinfo["label"],
                "color": f"rgba({rc},{gc},{bc},{round(ac/255.0, 2)})",
                "count": rdata["counts"].get(str(code), 0),
            })
        return {
            "ok": True,
            "product": "DWD HymecNG (ODIM_H5)",
            "time_utc": rdata["time_utc"],
            "time_local": rdata["time_local"],
            "classes": classes_list,
            "counts": rdata["counts"],
            "observed_snowline": rdata["observed_snowline"],
            "cache_mb": self.get_cache_mb(),
            "max_cache_mb": MAX_CACHE_MB,
        }

    def render_radar_hymecng_png(
        self,
        bbox: Optional[Tuple[float, float, float, float]] = None,
        out_w: int = 1000,
        force_refresh: bool = False,
    ) -> Tuple[bytes, Dict[str, Any]]:
        global _SHARED_RADAR_FULL_LUT, _HYMECNG_LUT_RGBA
        rdata = self.get_radar_hymecng_data(force_refresh=force_refresh)
        arr = rdata["arr"]
        projdef = rdata["projdef"]
        xsize = rdata["xsize"]
        ysize = rdata["ysize"]
        xscale = rdata["xscale"]
        yscale = rdata["yscale"]

        fx0, fy0, fx1, fy1, is_full = parse_bbox_fractions(bbox)
        rw, rh = compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if (is_full and out_w == 1000) else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        png_ck = (rdata["time_utc"], bbox_key, rw, rh)
        meta_hdr = {
            "time_utc": rdata["time_utc"],
            "time_local": rdata["time_local"],
            "observed_snowline": rdata["observed_snowline"],
            "counts": rdata["counts"],
        }
        with self._radar_lock:
            hit = _SHARED_RADAR_PNG_CACHE.get(png_ck)
            if hit is not None:
                _SHARED_RADAR_PNG_CACHE.move_to_end(png_ck)
                return hit, meta_hdr

            sw = rw if (is_full and out_w == 1000) else min(rw, 800)
            sh = rh if (sw == rw) else max(160, int(round(rh * (sw / rw))))

            tr = _PYPROJ_TRANSFORMER_CACHE.get(projdef)
            if tr is None:
                tr = Transformer.from_crs("EPSG:4326", projdef, always_xy=True)
                _PYPROJ_TRANSFORMER_CACHE[projdef] = tr

            sig = (projdef, xsize, ysize, xscale, yscale)
            if is_full and out_w == 1000:
                if _SHARED_RADAR_FULL_LUT is None or _SHARED_RADAR_FULL_LUT[:2] != (sh, sw) or _SHARED_RADAR_FULL_LUT[5:] != sig:
                    lats_1d = np.linspace(LAT_MAX, LAT_MIN, sh, dtype=np.float64)
                    lons_1d = np.linspace(LON_MIN, LON_MAX, sw, dtype=np.float64)
                    lat2d, lon2d = np.meshgrid(lats_1d, lons_1d, indexing="ij")
                    gx, gy = tr.transform(lon2d, lat2d)
                    col = np.rint(gx / xscale).astype(np.int32)
                    row = np.rint(-gy / yscale).astype(np.int32)
                    ok = (row >= 0) & (row < ysize) & (col >= 0) & (col < xsize)
                    _SHARED_RADAR_FULL_LUT = (sh, sw, row, col, ok, projdef, xsize, ysize, xscale, yscale)
                row, col, ok = _SHARED_RADAR_FULL_LUT[2:5]
            else:
                lat_hi = LAT_MAX - fy0 * (LAT_MAX - LAT_MIN)
                lat_lo = LAT_MAX - fy1 * (LAT_MAX - LAT_MIN)
                lon_lo = LON_MIN + fx0 * (LON_MAX - LON_MIN)
                lon_hi = LON_MIN + fx1 * (LON_MAX - LON_MIN)
                lats_1d = np.linspace(lat_hi, lat_lo, sh, dtype=np.float64)
                lons_1d = np.linspace(lon_lo, lon_hi, sw, dtype=np.float64)
                lat2d, lon2d = np.meshgrid(lats_1d, lons_1d, indexing="ij")
                gx, gy = tr.transform(lon2d, lat2d)
                col = np.rint(gx / xscale).astype(np.int32)
                row = np.rint(-gy / yscale).astype(np.int32)
                ok = (row >= 0) & (row < ysize) & (col >= 0) & (col < xsize)

            if _HYMECNG_LUT_RGBA is None:
                lut = np.zeros((256, 4), dtype=np.uint8)
                for code, cinfo in HYMECNG_CLASSES.items():
                    lut[code] = cinfo["rgba"]
                _HYMECNG_LUT_RGBA = lut
            lut = _HYMECNG_LUT_RGBA

            sampled = np.full((sh, sw), 255, dtype=np.uint8)
            sampled[ok] = arr[row[ok], col[ok]]
            rgba = lut[sampled]

        img = Image.fromarray(rgba, mode="RGBA")
        if (sw, sh) != (rw, rh):
            img = img.resize((rw, rh), Image.Resampling.NEAREST)
        buf = io.BytesIO()
        img.save(buf, format="PNG", compress_level=1)
        png_bytes = buf.getvalue()
        with self._radar_lock:
            _SHARED_RADAR_PNG_CACHE[png_ck] = png_bytes
            _SHARED_RADAR_PNG_CACHE.move_to_end(png_ck)
            while len(_SHARED_RADAR_PNG_CACHE) > 24:
                _SHARED_RADAR_PNG_CACHE.popitem(last=False)
        return png_bytes, meta_hdr

    # ---------------- Non-blocking Hintergrund-Preloader ----------------

    def _build_preload_tasks(
        self,
        run_id: str,
        scope: str,
        param: Optional[str],
        custom_det: Optional[Sequence[str]] = None,
        custom_eps: Optional[Sequence[str]] = None,
        det_step_h: int = 3,
        eps_step_h: int = 6,
    ) -> Tuple[str, List[Tuple[str, str, int]]]:
        u00_hours = utc00_hours_for_run(run_id, 48)

        def _expand_det(raw_params: Sequence[str], hours: Sequence[int]) -> List[Tuple[str, str, int]]:
            out: List[Tuple[str, str, int]] = []
            sun_added = False
            for rp in raw_params:
                if rp in ("VMAX_10M_6H", "VMAX_10M_24H"):
                    out += [("det", "VMAX_10M_1H", h) for h in range(1, 49)]
                elif rp in ("SUN_6H", "SUN_12H"):
                    if not sun_added:
                        out += [("det", "SUN_1H", h) for h in range(1, 49)]
                        sun_added = True
                elif rp in ("TMAX_2M_24H", "TMIN_2M_24H"):
                    dwd_p = "TMAX_2M" if rp == "TMAX_2M_24H" else "TMIN_2M"
                    blks = sorted({sh for h in u00_hours for sh in _temp24h_sub_hours(h)})
                    leads = sorted({sh for h in u00_hours for sh in _temp24h_leading_hours(h)})
                    out += [("det", dwd_p, k) for k in blks]
                    out += [("det", "T_2M", k) for k in leads]
                else:
                    out += [("det", rp, h) for h in hours]
            return out

        if scope == "custom":
            d_step = det_step_h if det_step_h in (1, 3, 6) else 3
            e_step = eps_step_h if eps_step_h in (1, 3, 6) else 6
            det_hours = list(range(0, 49, d_step))
            eps_hours = list(range(0, 49, e_step))
            det_rps = [PARAM_CONFIG[p]["raw_param"] for p in (custom_det or []) if p in PARAM_CONFIG]
            tasks: List[Tuple[str, str, int]] = _expand_det(det_rps, det_hours)
            eps_sun_added = False
            for p in (custom_eps or []):
                if p not in PARAM_CONFIG or not PARAM_CONFIG[p].get("eps_supported", True):
                    continue
                rp = PARAM_CONFIG[p]["raw_param"]
                if rp in ("SUN_6H", "SUN_12H"):
                    if not eps_sun_added:
                        tasks += [("eps", "SUN_1H", h) for h in range(1, 49)]
                        eps_sun_added = True
                elif rp in ("TMAX_2M_24H", "TMIN_2M_24H"):
                    dwd_p = "TMAX_2M" if rp == "TMAX_2M_24H" else "TMIN_2M"
                    blks = sorted({sh for h in u00_hours for sh in _temp24h_sub_hours(h)})
                    leads = sorted({sh for h in u00_hours for sh in _temp24h_leading_hours(h)})
                    tasks += [("eps", dwd_p, k) for k in blks]
                    tasks += [("eps", "T_2M", k) for k in leads]
                elif rp in ("VMAX_10M_6H", "VMAX_10M_24H"):
                    gust_step = max(6, e_step)
                    tasks += [("eps", "VMAX_10M_6H", h) for h in range(gust_step, 49, gust_step)]
                elif rp == "SNOW_TOT":
                    snow_step = max(3, e_step)
                    tasks += [("eps", rp, h) for h in range(0, 49, snow_step)]
                else:
                    tasks += [("eps", rp, h) for h in eps_hours]
            deduped = list(dict.fromkeys(tasks))
            if not deduped:
                raise ValueError("Keine ICON-D2-Parameter für das Vorladen ausgewählt.")
            return f"ICON-D2 (Det {d_step}h / EPS {e_step}h)", deduped

        if scope == "all_det":
            return "Alle Hauptläufe (0–48h, 3h + Böen/Sonne 1h)", _expand_det(RAW_PARAMS_ORDERED, HOURS_3H)
        if scope == "all_det_1h":
            return "Alle Hauptläufe (0–48h, 1h)", _expand_det(RAW_PARAMS_ORDERED, HOURS_1H)
        if scope == "all_fast":
            tasks = _expand_det(RAW_PARAMS_ORDERED, HOURS_3H)
            for rp in EPS_RAW_PARAMS_ORDERED:
                if rp == "VMAX_10M_6H":
                    continue
                if rp in ("TMAX_2M_24H", "TMIN_2M_24H"):
                    dwd_p = "TMAX_2M" if rp == "TMAX_2M_24H" else "TMIN_2M"
                    blks = sorted({sh for h in u00_hours for sh in _temp24h_sub_hours(h)})
                    tasks += [("eps", dwd_p, k) for k in blks]
                else:
                    tasks += [("eps", rp, h) for h in HOURS_EPS_PRELOAD]
            return "Alle Parameter (Det 3h + EPS 6h, ohne Böen-/Sonne-EPS)", list(dict.fromkeys(tasks))
        if scope == "all_full":
            tasks = _expand_det(RAW_PARAMS_ORDERED, HOURS_3H)
            for rp in EPS_RAW_PARAMS_ORDERED:
                if rp == "VMAX_10M_6H":
                    tasks += [("eps", rp, h) for h in range(6, 49, 6)]
                elif rp in ("TMAX_2M_24H", "TMIN_2M_24H"):
                    dwd_p = "TMAX_2M" if rp == "TMAX_2M_24H" else "TMIN_2M"
                    blks = sorted({sh for h in u00_hours for sh in _temp24h_sub_hours(h)})
                    leads = sorted({sh for h in u00_hours for sh in _temp24h_leading_hours(h)})
                    tasks += [("eps", dwd_p, k) for k in blks]
                    tasks += [("eps", "T_2M", k) for k in leads]
                else:
                    tasks += [("eps", rp, h) for h in HOURS_3H]
            return "Alle Parameter komplett (Det + EPS 3h, Böen-EPS 6h)", list(dict.fromkeys(tasks))
        if scope in ("param_det", "det"):
            p = param if param in PARAM_CONFIG else "t2m"
            rp = PARAM_CONFIG[p]["raw_param"]
            if p == "prec1h":
                return f"Hauptlauf {PARAM_CONFIG[p]['label']} (0–48h, 1h)", [("det", "TOT_PREC", h) for h in HOURS_1H]
            if rp in ("TMAX_2M_24H", "TMIN_2M_24H"):
                return f"Hauptlauf {PARAM_CONFIG[p]['label']} (00 UTC)", _expand_det([rp], u00_hours)
            if rp in ("VMAX_10M_6H", "VMAX_10M_24H", "SUN_6H", "SUN_12H"):
                return f"Hauptlauf {PARAM_CONFIG[p]['label']} (1–48h)", _expand_det([rp], HOURS_1H)
            return f"Hauptlauf {PARAM_CONFIG[p]['label']} (0–48h, 3h)", [("det", rp, h) for h in HOURS_3H]
        if scope == "param_det_1h":
            p = param if param in PARAM_CONFIG else "t2m"
            rp = PARAM_CONFIG[p]["raw_param"]
            if rp in ("TMAX_2M_24H", "TMIN_2M_24H"):
                return f"Hauptlauf {PARAM_CONFIG[p]['label']} (00 UTC)", _expand_det([rp], u00_hours)
            if rp in ("VMAX_10M_6H", "VMAX_10M_24H", "SUN_6H", "SUN_12H"):
                return f"Hauptlauf {PARAM_CONFIG[p]['label']} (1–48h)", _expand_det([rp], HOURS_1H)
            return f"Hauptlauf {PARAM_CONFIG[p]['label']} (0–48h, 1h)", [("det", rp, h) for h in HOURS_1H]
        if scope in ("param_eps", "eps"):
            p = param if param in PARAM_CONFIG else "t2m"
            if not PARAM_CONFIG[p].get("eps_supported", True):
                raise ValueError(
                    f"{PARAM_CONFIG[p]['label']} ist im ICON-D2-EPS nicht verfügbar (nur Hauptlauf)."
                )
            rp = PARAM_CONFIG[p]["raw_param"]
            if p == "prec3h":
                return f"Ensemble {PARAM_CONFIG[p]['label']} (3h)", [("eps", "TOT_PREC", h) for h in HOURS_3H]
            if p == "snow3h":
                return f"Ensemble {PARAM_CONFIG[p]['label']} (3h)", [("eps", "SNOW_TOT", h) for h in HOURS_3H]
            if rp in ("SUN_6H", "SUN_12H"):
                return f"Ensemble {PARAM_CONFIG[p]['label']} (1–48h, 20 Member)", [("eps", "SUN_1H", h) for h in range(1, 49)]
            if rp in ("TMAX_2M_24H", "TMIN_2M_24H"):
                dwd_p = "TMAX_2M" if rp == "TMAX_2M_24H" else "TMIN_2M"
                blks = sorted({sh for h in u00_hours for sh in _temp24h_sub_hours(h)})
                return f"Ensemble {PARAM_CONFIG[p]['label']} (00 UTC, 20 Member)", [("eps", dwd_p, k) for k in blks]
            if rp in ("VMAX_10M_6H", "VMAX_10M_24H"):
                hrs = list(range(6, 49, 6))
                rp = "VMAX_10M_6H"
            else:
                hrs = list(HOURS_EPS_PRELOAD)
                if p == "dh_snow" and 0 not in hrs:
                    hrs = [0] + hrs
            return f"Ensemble {PARAM_CONFIG[p]['label']} (6h)", [("eps", rp, h) for h in hrs]
        raise ValueError(f"Unbekannter Preload-Umfang: {scope}")

    def start_preload_job(
        self,
        run_id: str,
        scope: str = "all_det",
        param: Optional[str] = None,
        custom_det: Optional[Sequence[str]] = None,
        custom_eps: Optional[Sequence[str]] = None,
        det_step_h: int = 3,
        eps_step_h: int = 6,
        gust_fast: bool = False,
    ) -> Dict[str, Any]:
        if not self._preload_lock.acquire(blocking=False):
            return {
                "ok": False,
                "error": "Es läuft bereits ein Preload.",
                "status": dict(self.preload_status),
            }

        try:
            label, tasks = self._build_preload_tasks(
                run_id,
                scope,
                param,
                custom_det=custom_det,
                custom_eps=custom_eps,
                det_step_h=det_step_h,
                eps_step_h=eps_step_h,
            )
        except Exception:
            self._preload_lock.release()
            raise

        if gust_fast and any(k == "eps" and rp == "VMAX_10M_6H" for k, rp, _h in tasks):
            label = f"{label} · Böen 2h-Schnell"

        cancel_event = threading.Event()
        self._preload_cancel = cancel_event
        self.preload_status = {
            "running": True,
            "cancelled": False,
            "finished_ok": False,
            "scope": scope,
            "label": label,
            "current_item": "Starte…",
            "done": 0,
            "total": len(tasks),
            "skipped": 0,
            "elapsed_s": 0.0,
            "cache_mb": self.get_cache_mb(),
            "max_cache_mb": MAX_CACHE_MB,
            "error": "",
        }

        def worker() -> None:
            t0 = time.time()
            try:
                # 1. Zuerst alle Det-Aufgaben parallel (sehr schnell!)
                det_tasks = [t for t in tasks if t[0] == "det"]
                eps_tasks = [t for t in tasks if t[0] == "eps"]
                done = 0
                skipped = 0

                if det_tasks:
                    to_fetch_det = []
                    for kind, rp, h in det_tasks:
                        if self.is_raw_det_cached(run_id, rp, h):
                            done += 1
                            skipped += 1
                        else:
                            to_fetch_det.append((kind, rp, h))
                    self.preload_status["done"] = done
                    self.preload_status["skipped"] = skipped
                    self.preload_status["elapsed_s"] = round(time.time() - t0, 1)

                    if to_fetch_det and not cancel_event.is_set():
                        sun_hours = [h for _k, rp, h in to_fetch_det if rp == "SUN_1H"]
                        other_det = [(k, rp, h) for k, rp, h in to_fetch_det if rp != "SUN_1H"]

                        if sun_hours and not cancel_event.is_set():
                            self.preload_status["current_item"] = f"Sonnenschein ({len(sun_hours)} Std.)…"

                            def _sun_cb(sh: int) -> None:
                                nonlocal done
                                done += 1
                                self.preload_status["done"] = done
                                self.preload_status["current_item"] = f"Det SUN_1H +{sh:02d}h"
                                self.preload_status["elapsed_s"] = round(time.time() - t0, 1)
                                self.preload_status["cache_mb"] = self.get_cache_mb()

                            self._ensure_det_sun_1h_hours(
                                run_id,
                                sun_hours,
                                enforce_cache=False,
                                progress_cb=_sun_cb,
                                cancel_event=cancel_event,
                            )
                            self.enforce_cache_limit(keep_run_id=run_id)

                        if other_det and not cancel_event.is_set():
                            self.preload_status["current_item"] = f"Hauptläufe ({len(other_det)} Felder)…"
                            fetched_det = 0
                            det_pool = concurrent.futures.ThreadPoolExecutor(max_workers=DEFAULT_DOWNLOAD_WORKERS)
                            det_cancelled = False
                            futs = {
                                det_pool.submit(self.get_det_grid, run_id, rp, h, False): (rp, h)
                                for _k, rp, h in other_det
                            }
                            try:
                                for fut in _iter_completed_cancellable(list(futs.keys()), cancel_event):
                                    rp, h = futs[fut]
                                    fut.result()
                                    done += 1
                                    fetched_det += 1
                                    if fetched_det % 15 == 0:
                                        self.enforce_cache_limit(keep_run_id=run_id)
                                    self.preload_status["done"] = done
                                    self.preload_status["current_item"] = f"Det {rp} +{h:02d}h"
                                    self.preload_status["elapsed_s"] = round(time.time() - t0, 1)
                                    self.preload_status["cache_mb"] = self.get_cache_mb()
                            except InterruptedError:
                                det_cancelled = True
                                for pending in futs:
                                    pending.cancel()
                                raise
                            except Exception:
                                for pending in futs:
                                    pending.cancel()
                                raise
                            finally:
                                _shutdown_pool(det_pool, cancel_event, det_cancelled)
                            self.enforce_cache_limit(keep_run_id=run_id)

                # 2. Danach EPS-Aufgaben mit 2-Schritt-Pipelining über einen gemeinsamen HTTP-Pool
                to_fetch_eps: List[Tuple[str, int]] = []
                for _k, rp, h in eps_tasks:
                    if self.is_raw_eps_cached(run_id, rp, h, gust_fast=gust_fast, allow_fast_fallback=False):
                        done += 1
                        skipped += 1
                    else:
                        to_fetch_eps.append((rp, h))
                self.preload_status["done"] = done
                self.preload_status["skipped"] = skipped
                self.preload_status["elapsed_s"] = round(time.time() - t0, 1)

                if to_fetch_eps and not cancel_event.is_set():
                    sun_eps_hours = [h for rp, h in to_fetch_eps if rp == "SUN_1H"]
                    other_eps = [(rp, h) for rp, h in to_fetch_eps if rp != "SUN_1H"]
                    status_lock = threading.Lock()

                    if sun_eps_hours and not cancel_event.is_set():
                        self.preload_status["current_item"] = f"EPS Sonnenschein ({len(sun_eps_hours)} Std., 20 Member)…"

                        def _eps_sun_prog(cur_n: int, tot_n: int) -> None:
                            with status_lock:
                                self.preload_status["current_item"] = f"EPS ASWDIR_S ({cur_n}/{tot_n})…"
                                self.preload_status["elapsed_s"] = round(time.time() - t0, 1)

                        def _eps_sun_hour_done(sh: int) -> None:
                            nonlocal done
                            with status_lock:
                                done += 1
                                self.preload_status["done"] = done
                                self.preload_status["current_item"] = f"EPS SUN_1H +{sh:02d}h"
                                self.preload_status["elapsed_s"] = round(time.time() - t0, 1)
                                self.preload_status["cache_mb"] = self.get_cache_mb()

                        self._ensure_eps_sun_1h_hours(
                            run_id,
                            sun_eps_hours,
                            cancel_event=cancel_event,
                            progress_cb=_eps_sun_prog,
                            hour_done_cb=_eps_sun_hour_done,
                            enforce_cache=False,
                            return_arrays=False,
                        )
                        self.enforce_cache_limit(keep_run_id=run_id)

                    if other_eps and not cancel_event.is_set():
                        has_gust_eps = any(rp == "VMAX_10M_6H" for rp, _h in other_eps)
                        eps_workers = EPS_GUST_DOWNLOAD_WORKERS if has_gust_eps else DEFAULT_DOWNLOAD_WORKERS
                        submit_lock = threading.Lock()
                        dl_pool = concurrent.futures.ThreadPoolExecutor(max_workers=eps_workers)
                        coord_max = 2 if has_gust_eps else 4
                        coord = concurrent.futures.ThreadPoolExecutor(max_workers=min(coord_max, len(other_eps)))
                        eps_cancelled = False
                        step_futs: List[concurrent.futures.Future[Any]] = []

                        def _run_eps_step(rp: str, h: int) -> None:
                            if cancel_event.is_set():
                                raise InterruptedError("Preload abgebrochen")
                            with status_lock:
                                self.preload_status["current_item"] = f"EPS {rp} +{h:02d}h (20 Member)…"
                                self.preload_status["elapsed_s"] = round(time.time() - t0, 1)

                            def _eps_cb(cur_n: int, tot_n: int, _rp: str = rp, _h: int = h) -> None:
                                with status_lock:
                                    self.preload_status["current_item"] = f"EPS {_rp} +{_h:02d}h ({cur_n}/{tot_n})…"
                                    self.preload_status["elapsed_s"] = round(time.time() - t0, 1)

                            self.get_eps_grid(
                                run_id,
                                rp,
                                h,
                                workers=eps_workers,
                                cancel_event=cancel_event,
                                progress_cb=_eps_cb,
                                pool=dl_pool,
                                submit_lock=submit_lock,
                                enforce_cache=False,
                                gust_fast=gust_fast,
                                allow_fast_fallback=False,
                            )

                        fetched_eps = 0
                        try:
                            step_futs = [coord.submit(_run_eps_step, rp, h) for rp, h in other_eps]
                            for fut in _iter_completed_cancellable(step_futs, cancel_event):
                                fut.result()
                                done += 1
                                fetched_eps += 1
                                if fetched_eps % 10 == 0:
                                    self.enforce_cache_limit(keep_run_id=run_id)
                                with status_lock:
                                    self.preload_status["done"] = done
                                    self.preload_status["elapsed_s"] = round(time.time() - t0, 1)
                                    self.preload_status["cache_mb"] = self.get_cache_mb()
                        except InterruptedError:
                            eps_cancelled = True
                            for pending in step_futs:
                                pending.cancel()
                            raise
                        except Exception:
                            for pending in step_futs:
                                pending.cancel()
                            raise
                        finally:
                            _shutdown_pool(coord, cancel_event, eps_cancelled)
                            _shutdown_pool(dl_pool, cancel_event, eps_cancelled)

                if cancel_event.is_set():
                    self.preload_status["cancelled"] = True
                    self.preload_status["current_item"] = "Abgebrochen"
                else:
                    self.preload_status["finished_ok"] = True
                    self.preload_status["current_item"] = "Fertig"
            except InterruptedError:
                self.preload_status["cancelled"] = True
                self.preload_status["current_item"] = "Abgebrochen"
            except Exception as exc:
                self.preload_status["error"] = str(exc)
                self.preload_status["current_item"] = f"Fehler: {exc}"
                print(f"[{self.model_label} Preload] Fehler: {exc}", flush=True)
            finally:
                unregister_protected_run(self.cache_dir.name, run_to_slug(run_id))
                with self._status_lock:
                    self.preload_status["elapsed_s"] = round(time.time() - t0, 1)
                    self.preload_status["cache_mb"] = self.enforce_cache_limit(keep_run_id=run_id)
                    self.preload_status["running"] = False
                self._preload_lock.release()

        register_protected_run(self.cache_dir.name, run_to_slug(run_id))
        threading.Thread(target=worker, daemon=True).start()
        return {"ok": True, "status": self._get_status_snapshot()}

    def cancel_preload_job(self) -> Dict[str, Any]:
        self._preload_cancel.set()
        return {"ok": True, "status": self._get_status_snapshot()}

    def get_preload_status(self, run_id: str, gust_fast: bool = False) -> Dict[str, Any]:
        st = self._get_status_snapshot()
        cache_mb = self.get_cache_mb()
        st["cache_mb"] = cache_mb
        st["max_cache_mb"] = MAX_CACHE_MB
        return {
            "ok": True,
            "status": st,
            "cached": self.get_cache_summary(run_id, gust_fast=gust_fast),
            "cache_mb": cache_mb,
            "max_cache_mb": MAX_CACHE_MB,
        }


if __name__ == "__main__":
    base = pathlib.Path(__file__).resolve().parent
    eng = IconD2Engine(base)
    meta = eng.get_meta(force_run_refresh=False)
    print(f"Meta OK: run={meta['run_id']}, cache={meta['cache_mb']}/{meta['max_cache_mb']} MB, palettes={len(meta['palettes'])}")
