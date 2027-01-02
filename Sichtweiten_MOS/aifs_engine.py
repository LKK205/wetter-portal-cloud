#!/usr/bin/env python3
"""
ECMWF AIFS Engine für Europa (Hauptlauf aifs-single & 50-Member-Ensemble aifs-ens, 6h bis +180h).

Exakt gleicher Europa-Ausschnitt wie ICON-EU:
  - Norden: Norddänemark (57.8°N)
  - Süden : ca. Rom (41.5°N)
  - Westen: Atlantikküste (-5.0°E)
  - Osten : Warschau (22.0°E)

Datenquelle:
  - Primär   : Google Cloud Public Mirror (https://storage.googleapis.com/ecmwf-open-data/)
  - Fallback : Offizieller ECMWF Open-Data-Server (https://data.ecmwf.int/forecasts/)
  Abruf gezielt per HTTP-Range-Request anhand der .index-Dateien (schnell & datensparsam).

Parameter (alle für Hauptlauf 6h & 50-Member-Ensemble 6h bis +180h):
  - t2m       : Temperatur 2 m (°C, nativ 2t)
  - tmax24h   : Höchsttemp. 24h (°C, 00 UTC, abgeleitet als Maximum aus 6h-2t)
  - tmin24h   : Tiefsttemp. 24h (°C, 00 UTC, abgeleitet als Minimum aus 6h-2t)
  - tot_prec  : Akk. Niederschlag (mm, nativ tp)
  - prec6h / prec12h / prec24h / prec48h : Intervall-Niederschlag (lokal aus tp)
  - snow_prec : Akk. Schneefallmenge (mm WÄ, nativ sf)
  - snow24h   : 24h-Schneefallmenge (mm WÄ, lokal aus sf)
  - gust      : Windböen (km/h, physikalisch abgeleitet aus 10u/10v + 100u/100v)
  - wind10m   : 10-m-Mittelwind (km/h, nativ 10u/10v)
  - clct      : Gesamtbedeckungsgrad (%, nativ tcc)
  - sun12h    : 12h Sonnenscheindauer (h, abgeleitet aus 6h-ssrd vs. Clear-Sky-GHI)
  - sun24h    : 24h Sonnenscheindauer (h, 00 UTC, abgeleitet aus 6h-ssrd vs. Clear-Sky-GHI)

Teilt sich das strikte 5-GB-Cache-Limit mit ICON-D2 und ICON-EU über den gemeinsamen cache/-Ordner.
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
import shutil
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import eccodes
import ecmwf_http
import grib_mp_worker
import matplotlib.patheffects as pe
import numpy as np
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from PIL import Image
from scipy.ndimage import gaussian_filter

import icon_d2_engine as base_mod
import icon_eu_engine as eu_mod

AIFS_MIRRORS: Tuple[str, ...] = (
    "https://storage.googleapis.com/ecmwf-open-data/",
    "https://ecmwf-forecasts.s3.eu-central-1.amazonaws.com/",
    "https://data.ecmwf.int/forecasts/",
)

MAX_CACHE_BYTES = base_mod.MAX_CACHE_BYTES
SOFT_CACHE_BYTES = base_mod.SOFT_CACHE_BYTES
MAX_CACHE_MB = base_mod.MAX_CACHE_MB
SHARED_CACHE_LOCK = base_mod.SHARED_CACHE_LOCK
PROTECTED_CACHE_FILES = base_mod.PROTECTED_CACHE_FILES

AIFS_MAX_HOUR = 180
AIFS_HOURS = list(range(0, AIFS_MAX_HOUR + 1, 6))  # 31 Schritte (0, 6, ..., 180h)
AIFS_EPS_MEMBERS = 50
AIFS_MAX_AVAILABLE_RUNS = 6
AIFS_DOWNLOAD_WORKERS = 16
AIFS_USER_AGENT = "WetterPortal-AIFS/1.0"

_AIFS_CLIENT = ecmwf_http.EcmwfMirrorClient(
    AIFS_MIRRORS,
    user_agent=AIFS_USER_AGENT,
    label="ECMWF AIFS",
    maxsize=36,
)
_SOLAR_CS_6H_CACHE: "OrderedDict[Tuple[int, int, int, int, int], Tuple[np.ndarray, np.ndarray, float]]" = OrderedDict()
_SOLAR_CS_6H_LOCK = threading.Lock()

# Exakt gleicher Europa-Ausschnitt wie ICON-EU (Zeile 0 = Nord / EU_LAT_MAX)
EU_LAT_MIN = eu_mod.EU_LAT_MIN
EU_LAT_MAX = eu_mod.EU_LAT_MAX
EU_LON_MIN = eu_mod.EU_LON_MIN
EU_LON_MAX = eu_mod.EU_LON_MAX
EU_REF_LAT = eu_mod.EU_REF_LAT
EU_ASPECT_RATIO = eu_mod.EU_ASPECT_RATIO

# Natives 0.25°-AIFS-Gitter exakt auf den ICON-EU-Grenzen ausgerichtet
AIFS_NY = 66
AIFS_NX = 109
AIFS_LATS = np.linspace(EU_LAT_MAX, EU_LAT_MIN, AIFS_NY, dtype=np.float64)
AIFS_LONS = np.linspace(EU_LON_MIN, EU_LON_MAX, AIFS_NX, dtype=np.float64)
AIFS_DLAT = (EU_LAT_MAX - EU_LAT_MIN) / (AIFS_NY - 1)
AIFS_DLON = (EU_LON_MAX - EU_LON_MIN) / (AIFS_NX - 1)  # exakt 0.25°

AIFS_PREC_WINDOWS: Dict[str, int] = {
    "prec6h": 6,
    "prec12h": 12,
    "prec24h": 24,
    "prec48h": 48,
}
AIFS_SNOW_WINDOWS: Dict[str, int] = {
    "snow6h": 6,
    "snow12h": 12,
    "snow24h": 24,
    "snow48h": 48,
}

WIND10M_BINS: List[Tuple[float, float, int, int, int, int]] = [
    (10.0, 20.0, 162, 214, 248, 150),
    (20.0, 30.0, 96, 196, 186, 180),
    (30.0, 40.0, 116, 212, 108, 196),
    (40.0, 50.0, 208, 228, 72, 206),
    (50.0, 60.0, 252, 214, 52, 216),
    (60.0, 75.0, 252, 154, 38, 224),
    (75.0, 90.0, 244, 92, 34, 232),
    (90.0, 110.0, 214, 36, 46, 238),
    (110.0, 9999.0, 154, 20, 118, 244),
]
WIND10M_CONTOUR_LEVELS = [20, 30, 40, 50, 60, 75, 90, 110]

AIFS_PARAM_CONFIG: Dict[str, Dict[str, Any]] = {
    "t2m": {
        "label": "Temperatur (2 m)",
        "unit": "°C",
        "cache_key": "T_2M",
        "eps_supported": True,
        "decimals": 1,
        "default_threshold": 0.0,
        "default_op": "le",
        "default_min": -20.0,
        "default_max": 36.0,
        "default_cutoff": None,
        "presets": [
            {"label": "≤ 0 °C (Frost)", "value": 0.0, "op": "le"},
            {"label": "≤ −5 °C", "value": -5.0, "op": "le"},
            {"label": "≤ −10 °C", "value": -10.0, "op": "le"},
            {"label": "≥ 10 °C", "value": 10.0, "op": "ge"},
            {"label": "≥ 20 °C", "value": 20.0, "op": "ge"},
        ],
    },
    "tmax24h": {
        "label": "Höchsttemp. (24h, aus 6h)",
        "unit": "°C",
        "cache_key": "T_2M",
        "derived_from": "t2m",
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
        "label": "Tiefsttemp. (24h, aus 6h)",
        "unit": "°C",
        "cache_key": "T_2M",
        "derived_from": "t2m",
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
        "cache_key": "TOT_PREC",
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
    "prec6h": {
        "label": "Niederschlag (6h)",
        "unit": "mm",
        "cache_key": "TOT_PREC",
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
        "cache_key": "TOT_PREC",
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
        "cache_key": "TOT_PREC",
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
    "prec48h": {
        "label": "Niederschlag (48h)",
        "unit": "mm",
        "cache_key": "TOT_PREC",
        "derived_from": "tot_prec",
        "eps_supported": True,
        "decimals": 1,
        "default_threshold": 20.0,
        "default_op": "ge",
        "default_min": 0.0,
        "default_max": 80.0,
        "default_cutoff": 0.1,
        "presets": [
            {"label": "≥ 5 mm", "value": 5.0, "op": "ge"},
            {"label": "≥ 10 mm", "value": 10.0, "op": "ge"},
            {"label": "≥ 25 mm", "value": 25.0, "op": "ge"},
            {"label": "≥ 50 mm", "value": 50.0, "op": "ge"},
            {"label": "≥ 80 mm", "value": 80.0, "op": "ge"},
        ],
    },
    "snow_prec": {
        "label": "Schneefall Akk. (mm WÄ)",
        "unit": "mm",
        "cache_key": "SNOW_TOT",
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
    "snow6h": {
        "label": "Schneefall 6h (mm WÄ)",
        "unit": "mm",
        "cache_key": "SNOW_TOT",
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
        "cache_key": "SNOW_TOT",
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
        "cache_key": "SNOW_TOT",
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
        "cache_key": "SNOW_TOT",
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
    "gust": {
        "label": "Windböen (abgel.)",
        "unit": "km/h",
        "cache_key": "GUST_10M",
        "eps_supported": False,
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
        "label": "Windböen 24h (abgel.)",
        "unit": "km/h",
        "cache_key": "GUST_10M",
        "derived_from": "gust",
        "eps_supported": False,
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
    "wind10m": {
        "label": "Wind 10 m (Mittel)",
        "unit": "km/h",
        "cache_key": "WIND_10M",
        "eps_supported": True,
        "decimals": 1,
        "default_threshold": 40.0,
        "default_op": "ge",
        "default_min": 10.0,
        "default_max": 110.0,
        "default_cutoff": 10.0,
        "presets": [
            {"label": "≥ 20 km/h (Bft 4)", "value": 20.0, "op": "ge"},
            {"label": "≥ 30 km/h (Bft 5)", "value": 30.0, "op": "ge"},
            {"label": "≥ 40 km/h (Bft 6)", "value": 40.0, "op": "ge"},
            {"label": "≥ 50 km/h (Bft 7)", "value": 50.0, "op": "ge"},
            {"label": "≥ 65 km/h (Bft 8)", "value": 65.0, "op": "ge"},
        ],
    },
    "clct": {
        "label": "Bedeckungsgrad",
        "unit": "%",
        "cache_key": "CLCT",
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
    "sun12h": {
        "label": "Sonnenschein (12h, abgel.)",
        "unit": "h",
        "cache_key": "SUN_12H",
        "derived_from": "sun24h",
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
    "sun24h": {
        "label": "Sonnenschein (24h, abgel.)",
        "unit": "h",
        "cache_key": "SUN_24H",
        "eps_supported": True,
        "decimals": 1,
        "default_threshold": 6.0,
        "default_op": "ge",
        "default_min": 0.0,
        "default_max": 16.0,
        "default_cutoff": 0.1,
        "presets": [
            {"label": "≥ 1 h", "value": 1.0, "op": "ge"},
            {"label": "≥ 3 h", "value": 3.0, "op": "ge"},
            {"label": "≥ 6 h", "value": 6.0, "op": "ge"},
            {"label": "≥ 8 h", "value": 8.0, "op": "ge"},
            {"label": "≥ 12 h", "value": 12.0, "op": "ge"},
        ],
    },
}


def _atomic_save_npy(path: pathlib.Path, arr: np.ndarray) -> None:
    base_mod._atomic_save_npy(path, arr)


def _decode_aifs_europe(raw_bytes: bytes, return_units: bool = False) -> Any:
    """Dekodiert eine globale 0.25°-ECMWF-AIFS-GRIB2-Nachricht auf das exakte Europa-Gitter (66x109).

    Schneidet zuerst die benötigten Europa-Zeilen/-Spalten aus, bevor float32/NaN-Maskierung erfolgt.
    """
    gid = eccodes.codes_new_from_message(raw_bytes)
    try:
        ni = int(eccodes.codes_get_long(gid, "Ni"))
        nj = int(eccodes.codes_get_long(gid, "Nj"))
        lat0 = float(eccodes.codes_get_double(gid, "latitudeOfFirstGridPointInDegrees"))
        lat1 = float(eccodes.codes_get_double(gid, "latitudeOfLastGridPointInDegrees"))
        lon0 = float(eccodes.codes_get_double(gid, "longitudeOfFirstGridPointInDegrees"))
        dlat = float(eccodes.codes_get_double(gid, "jDirectionIncrementInDegrees"))
        dlon = float(eccodes.codes_get_double(gid, "iDirectionIncrementInDegrees"))
        units = ""
        if return_units:
            try:
                units = str(eccodes.codes_get_string(gid, "units") or "").strip().lower()
            except Exception:
                units = ""
        has_bitmap = False
        missing_val = 9999.0
        try:
            has_bitmap = eccodes.codes_get_long(gid, "bitmapPresent") != 0
            if has_bitmap:
                missing_val = float(eccodes.codes_get_double(gid, "missingValue"))
        except Exception:
            has_bitmap = False

        if lat0 >= lat1:
            r_frac = (lat0 - AIFS_LATS) / dlat
        else:
            r_frac = (AIFS_LATS - lat0) / dlat
        r_frac = np.clip(r_frac, 0.0, float(nj - 1))
        r_lo = np.floor(r_frac).astype(np.int32)
        r_hi = np.minimum(nj - 1, r_lo + 1)
        w_hi = (r_frac - r_lo).astype(np.float32)[:, None]
        w_lo = np.float32(1.0) - w_hi

        c_frac = ((AIFS_LONS - lon0) % 360.0) / dlon
        c_idx = np.round(c_frac).astype(np.int32) % ni

        arr2d = eccodes.codes_get_values(gid).reshape(nj, ni)
        row_lo = arr2d[r_lo][:, c_idx].astype(np.float32, copy=True)
        row_hi = arr2d[r_hi][:, c_idx].astype(np.float32, copy=True)
        if has_bitmap:
            mv = np.float32(missing_val)
            row_lo[row_lo == mv] = np.nan
            row_hi[row_hi == mv] = np.nan
        out = (w_lo * row_lo + w_hi * row_hi).astype(np.float32)
        if return_units:
            return out, units
        return out
    finally:
        eccodes.codes_release(gid)


def _normalize_grib_units(arr: np.ndarray, kind: str, units: str) -> np.ndarray:
    u = (units or "").strip().lower()
    if kind in ("tp", "sf"):
        if u in ("m", "m of water equivalent"):
            return (arr * np.float32(1000.0)).astype(np.float32)
        return arr
    if kind == "tcc":
        if u in ("(0 - 1)", "0-1", "proportion", "1"):
            return (arr * np.float32(100.0)).astype(np.float32)
        if u == "" and np.any(np.isfinite(arr)):
            mx = float(np.nanmax(arr))
            if 0.0 < mx <= 1.05:
                return (arr * np.float32(100.0)).astype(np.float32)
        return arr
    return arr


def _compute_solar_clearsky_6h(
    lats_2d: np.ndarray,
    lons_2d: np.ndarray,
    hsurf_2d: np.ndarray,
    utc_end_dt: dt.datetime,
    n_sub: int = 18,
) -> Tuple[np.ndarray, np.ndarray, float]:
    """Berechnet für den 6h-Block (utc_end_dt - 6h, utc_end_dt]:
    (astro_hours [h mit WMO-Clear-Sky DNI >= 120 W/m²], ghi_cs_mean [W/m² Haurwitz], max_elev_deg)."""
    ckey = (utc_end_dt.month, utc_end_dt.day, utc_end_dt.hour, lats_2d.shape[0], lats_2d.shape[1])
    with _SOLAR_CS_6H_LOCK:
        hit = _SOLAR_CS_6H_CACHE.get(ckey)
        if hit is not None:
            _SOLAR_CS_6H_CACHE.move_to_end(ckey)
            return hit
    corners_lat = np.array([lats_2d[0, 0], lats_2d[0, -1], lats_2d[-1, 0], lats_2d[-1, -1]], dtype=np.float32)
    corners_lon = np.array([lons_2d[0, 0], lons_2d[0, -1], lons_2d[-1, 0], lons_2d[-1, -1]], dtype=np.float32)
    c_sin_lat = np.sin(np.deg2rad(corners_lat))
    c_cos_lat = np.cos(np.deg2rad(corners_lat))

    sub_params: List[Tuple[int, float, float, float]] = []
    any_daylight = False
    for k in range(n_sub):
        frac = (k + 0.5) / n_sub
        t = utc_end_dt - dt.timedelta(hours=6.0 * (1.0 - frac))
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

    zeros = np.zeros_like(lats_2d, dtype=np.float32)
    if not any_daylight:
        res = (zeros, zeros, 0.0)
        with _SOLAR_CS_6H_LOCK:
            _SOLAR_CS_6H_CACHE[ckey] = res
            while len(_SOLAR_CS_6H_CACHE) > 256:
                _SOLAR_CS_6H_CACHE.popitem(last=False)
        return res

    p_ratio = np.exp(-np.clip(np.where(np.isfinite(hsurf_2d), hsurf_2d, 0.0), 0.0, 5000.0) / np.float32(8434.0)).astype(np.float32)
    lats_f = lats_2d.astype(np.float32, copy=False)
    lons_f = lons_2d.astype(np.float32, copy=False)
    lat_r = np.deg2rad(lats_f)
    sin_lat = np.sin(lat_r)
    cos_lat = np.cos(lat_r)
    astro_h = np.zeros_like(lats_f, dtype=np.float32)
    ghi_cs_sum = np.zeros_like(lats_f, dtype=np.float32)
    max_sin = 0.0
    dt_h = np.float32(6.0 / n_sub)
    inv_n = np.float32(1.0 / n_sub)

    for doy, hour_utc, eqtime, decl in sub_params:
        tst = np.float32(hour_utc * 60.0 + eqtime) + np.float32(4.0) * lons_f
        ha = np.deg2rad(tst * np.float32(0.25) - np.float32(180.0))
        sin_a = sin_lat * np.float32(math.sin(decl)) + cos_lat * np.float32(math.cos(decl)) * np.cos(ha)
        cur_max = float(np.nanmax(sin_a))
        if cur_max > max_sin:
            max_sin = cur_max
        up = sin_a > np.float32(0.010)
        if not np.any(up):
            continue
        sa_u = sin_a[up]
        elev_deg = np.rad2deg(np.arcsin(np.clip(sa_u, np.float32(0.010), np.float32(1.0))))
        am = p_ratio[up] / (sa_u + np.float32(0.50572) * np.power(elev_deg + np.float32(6.07995), np.float32(-1.6364)))
        ecc = np.float32(1.0 + 0.033 * math.cos(2.0 * math.pi * doy / 365.0))
        dni_cs = (np.float32(1361.0) * ecc) * np.power(np.float32(0.7), np.power(np.clip(am, np.float32(0.5), np.float32(38.0)), np.float32(0.678)))
        astro_h[up] += (dni_cs >= np.float32(120.0)).astype(np.float32) * dt_h
        ghi_cs_inst = (np.float32(1098.0) * ecc) * sa_u * np.exp(np.float32(-0.059) / np.maximum(sa_u, np.float32(0.02)))
        ghi_cs_sum[up] += ghi_cs_inst * inv_n

    res = (astro_h, ghi_cs_sum, math.degrees(math.asin(max(0.0, min(1.0, max_sin)))))
    with _SOLAR_CS_6H_LOCK:
        _SOLAR_CS_6H_CACHE[ckey] = res
        while len(_SOLAR_CS_6H_CACHE) > 256:
            _SOLAR_CS_6H_CACHE.popitem(last=False)
    return res


def _sun_6h_from_ssrd(
    ssrd_prev: np.ndarray,
    ssrd_curr: np.ndarray,
    astro_h: np.ndarray,
    ghi_cs_mean: np.ndarray,
) -> np.ndarray:
    """Leitet die 6h-Sonnenscheindauer (0..6 h) aus akkumuliertem ssrd (J/m²) und Clear-Sky-GHI ab."""
    ghi_6h = np.maximum(np.float32(0.0), (ssrd_curr - ssrd_prev) / np.float32(6.0 * 3600.0))
    ratio = np.divide(
        ghi_6h,
        ghi_cs_mean,
        out=np.zeros_like(ghi_6h, dtype=np.float32),
        where=ghi_cs_mean > np.float32(4.0),
    )
    # Kalibriert auf ECMWF-AIFS-ssrd vs. TCC: komplett bedeckt (TCC>95%) ~0,37–0,42 (diffuse GHI), klar ~0,95–1,00
    lin = np.clip((ratio - np.float32(0.40)) / np.float32(0.55), np.float32(0.0), np.float32(1.0))
    frac = np.power(lin, np.float32(1.2))
    out = np.where(np.isfinite(ssrd_curr) & np.isfinite(ssrd_prev), astro_h * frac, np.nan).astype(np.float32)
    return np.round(out, 2).astype(np.float32)


def _derive_gust_kmh(
    u10: np.ndarray,
    v10: np.ndarray,
    u100: np.ndarray,
    v100: np.ndarray,
    is_land_mask: np.ndarray,
) -> Tuple[np.ndarray, np.ndarray]:
    """Berechnet (gust_kmh, wind10m_kmh) aus 10m- und 100m-Windkomponenten (m/s)."""
    ff10 = np.hypot(u10, v10).astype(np.float32)
    ff100 = np.hypot(u100, v100).astype(np.float32)
    shear = np.maximum(np.float32(0.0), ff100 - ff10)
    # Über Land stärkere mechanische Turbulenz & Impulsmischung aus 100 m als über glatter See
    gust_land = np.maximum(ff10 * np.float32(1.75), ff10 + np.float32(0.90) * shear + np.float32(0.35) * ff10)
    gust_sea = np.maximum(ff10 * np.float32(1.48), ff10 + np.float32(0.72) * shear + np.float32(0.24) * ff10)
    gust_ms = np.where(is_land_mask, gust_land, gust_sea)
    return (gust_ms * np.float32(3.6)).astype(np.float32), (ff10 * np.float32(3.6)).astype(np.float32)


def _build_legend_and_bins(
    param: str,
    mode: str,
    threshold: float,
    op: str,
    vmin: Optional[float],
    vmax: Optional[float],
    cutoff: Optional[float],
    palette: str,
    step: Optional[float],
) -> Tuple[Dict[str, Any], Optional[float], Optional[List[Tuple[float, float, int, int, int, int]]]]:
    cfg = AIFS_PARAM_CONFIG[param]
    if mode == "eps_prob":
        sym = "≥" if op == "ge" else "≤"
        title = f"Wahrsch. {cfg['label']} {sym} {threshold:g} {cfg['unit']} (%)"
        unit = "%"
    elif mode == "eps_spread":
        title = f"Ensemble-Spread P90−P10 ({cfg['label']}, {cfg['unit']})"
        unit = cfg["unit"]
    else:
        mode_labels = {
            "det": "Hauptlauf (AIFS)",
            "eps_mean": f"EPS Mittel ({AIFS_EPS_MEMBERS})",
            "eps_p50": "EPS Median (P50)",
            "eps_p10": "EPS P10",
            "eps_p90": "EPS P90",
        }
        title = f"{cfg['label']} · {mode_labels.get(mode, mode)} ({cfg['unit']})"
        unit = cfg["unit"]

    pal_key = palette if palette in base_mod.CUSTOM_PALETTES else "default"
    eff_cutoff: Optional[float] = float(cutoff) if (cutoff is not None and math.isfinite(cutoff)) else None

    if pal_key == "prec_meteo":
        bins = base_mod.build_prec_meteo_bins(vmin=vmin, vmax=vmax, param=param)
        ticks = [base_mod._fmt_tick_num(b[0]) for b in bins]
        if bins[-1][1] < 9000:
            ticks.append(base_mod._fmt_tick_num(bins[-1][1]))
        return (
            {
                "title": title,
                "unit": unit,
                "discrete": True,
                "step": None,
                "bins": [
                    {
                        "lo": base_mod._fmt_tick_num(b[0]),
                        "hi": None if b[1] >= 9000 else base_mod._fmt_tick_num(b[1]),
                        "color": f"rgba({b[2]},{b[3]},{b[4]},{round(max(0.22, b[5]/255.0), 2)})",
                    }
                    for b in bins
                ],
                "stops": [[base_mod._fmt_tick_num(b[0]), b[2], b[3], b[4], b[5]] for b in bins],
                "ticks": ticks,
                "tickPositions": base_mod.build_bin_tick_positions(bins),
                "vmin": base_mod._fmt_tick_num(bins[0][0]),
                "vmax": base_mod._fmt_tick_num(bins[-1][1] if bins[-1][1] < 9000 else bins[-1][0]),
                "cutoff": eff_cutoff,
                "palette": pal_key,
                "custom": True,
            },
            eff_cutoff,
            bins,
        )

    if mode == "eps_prob" and pal_key == "default":
        bins = base_mod.build_eps_prob_bins(vmin=vmin, vmax=vmax)
        ticks = [base_mod._fmt_tick_num(b[0]) for b in bins] + [base_mod._fmt_tick_num(bins[-1][1])]
        return (
            {
                "title": title,
                "unit": unit,
                "discrete": True,
                "step": None,
                "bins": [
                    {
                        "lo": base_mod._fmt_tick_num(b[0]),
                        "hi": base_mod._fmt_tick_num(b[1]),
                        "color": f"rgba({b[2]},{b[3]},{b[4]},{round(max(0.28, b[5]/255.0), 2)})",
                    }
                    for b in bins
                ],
                "stops": [[base_mod._fmt_tick_num(b[0]), b[2], b[3], b[4], b[5]] for b in bins],
                "ticks": ticks,
                "tickPositions": base_mod.build_bin_tick_positions(bins),
                "vmin": base_mod._fmt_tick_num(bins[0][0]),
                "vmax": base_mod._fmt_tick_num(bins[-1][1]),
                "cutoff": eff_cutoff,
                "palette": pal_key,
                "custom": (vmin is not None or vmax is not None or cutoff is not None),
            },
            eff_cutoff,
            bins,
        )

    # Diskrete Windböen-Bins
    if param in ("gust", "gust24h") and mode not in ("eps_prob", "eps_spread") and pal_key == "default" and (step is None or not math.isfinite(step) or step <= 0):
        bins = base_mod.build_gust_bins(vmin=vmin, vmax=vmax)
        ticks = [base_mod._fmt_tick_num(b[0]) for b in bins]
        if bins[-1][1] < 9000:
            ticks.append(base_mod._fmt_tick_num(bins[-1][1]))
        return (
            {
                "title": title,
                "unit": unit,
                "discrete": True,
                "step": None,
                "bins": [
                    {
                        "lo": base_mod._fmt_tick_num(b[0]),
                        "hi": None if b[1] >= 9000 else base_mod._fmt_tick_num(b[1]),
                        "color": f"rgba({b[2]},{b[3]},{b[4]},{round(max(0.28, b[5]/255.0), 2)})",
                    }
                    for b in bins
                ],
                "stops": [[base_mod._fmt_tick_num(b[0]), b[2], b[3], b[4], b[5]] for b in bins],
                "ticks": ticks,
                "tickPositions": base_mod.build_bin_tick_positions(bins),
                "vmin": base_mod._fmt_tick_num(bins[0][0]),
                "vmax": base_mod._fmt_tick_num(bins[-1][1] if bins[-1][1] < 9000 else base_mod.GUST_BINS[-2][1]),
                "cutoff": eff_cutoff,
                "palette": pal_key,
                "custom": (vmin is not None or vmax is not None or cutoff is not None),
            },
            eff_cutoff,
            bins,
        )

    # Diskrete 10m-Mittelwind-Bins
    if param == "wind10m" and mode not in ("eps_prob", "eps_spread") and pal_key == "default" and (step is None or not math.isfinite(step) or step <= 0):
        if vmin is None and vmax is None:
            bins = list(WIND10M_BINS)
        else:
            bins = base_mod.build_height_bins(WIND10M_BINS, vmin=vmin, vmax=vmax)
        ticks = [base_mod._fmt_tick_num(b[0]) for b in bins]
        if bins[-1][1] < 9000:
            ticks.append(base_mod._fmt_tick_num(bins[-1][1]))
        return (
            {
                "title": title,
                "unit": unit,
                "discrete": True,
                "step": None,
                "bins": [
                    {
                        "lo": base_mod._fmt_tick_num(b[0]),
                        "hi": None if b[1] >= 9000 else base_mod._fmt_tick_num(b[1]),
                        "color": f"rgba({b[2]},{b[3]},{b[4]},{round(max(0.28, b[5]/255.0), 2)})",
                    }
                    for b in bins
                ],
                "stops": [[base_mod._fmt_tick_num(b[0]), b[2], b[3], b[4], b[5]] for b in bins],
                "ticks": ticks,
                "tickPositions": base_mod.build_bin_tick_positions(bins),
                "vmin": base_mod._fmt_tick_num(bins[0][0]),
                "vmax": base_mod._fmt_tick_num(bins[-1][1] if bins[-1][1] < 9000 else WIND10M_BINS[-2][1]),
                "cutoff": eff_cutoff,
                "palette": pal_key,
                "custom": (vmin is not None or vmax is not None or cutoff is not None),
            },
            eff_cutoff,
            bins,
        )

    # Diskrete 12h-/24h-Sonnenscheindauer-Bins
    if param in ("sun12h", "sun24h") and mode not in ("eps_prob", "eps_spread") and pal_key == "default" and (step is None or not math.isfinite(step) or step <= 0):
        base_bins = base_mod.SUN12H_BINS if param == "sun12h" else base_mod.SUN24H_BINS
        bins = base_mod.build_sun_bins(base_bins, vmin=vmin, vmax=vmax)
        ticks = [base_mod._fmt_tick_num(b[0]) for b in bins] + [base_mod._fmt_tick_num(bins[-1][1])]
        return (
            {
                "title": title,
                "unit": unit,
                "discrete": True,
                "step": None,
                "bins": [
                    {
                        "lo": base_mod._fmt_tick_num(b[0]),
                        "hi": base_mod._fmt_tick_num(b[1]),
                        "color": f"rgba({b[2]},{b[3]},{b[4]},{round(max(0.28, b[5]/255.0), 2)})",
                    }
                    for b in bins
                ],
                "stops": [[base_mod._fmt_tick_num(b[0]), b[2], b[3], b[4], b[5]] for b in bins],
                "ticks": ticks,
                "tickPositions": base_mod.build_bin_tick_positions(bins),
                "vmin": base_mod._fmt_tick_num(bins[0][0]),
                "vmax": base_mod._fmt_tick_num(bins[-1][1]),
                "cutoff": eff_cutoff,
                "palette": pal_key,
                "custom": (vmin is not None or vmax is not None or cutoff is not None),
            },
            eff_cutoff,
            bins,
        )

    if mode == "eps_prob":
        base_stops = list(base_mod.COLOR_STOPS["eps_prob"])
    elif mode == "eps_spread":
        base_stops = list(base_mod.SPREAD_STOPS_BY_PARAM[param])
    else:
        base_stops = list(base_mod.COLOR_STOPS[param])

    old_min = base_stops[0][0]
    old_max = base_stops[-1][0]
    is_custom_range = vmin is not None or vmax is not None
    new_min = old_min if vmin is None or not math.isfinite(vmin) else float(vmin)
    new_max = old_max if vmax is None or not math.isfinite(vmax) else float(vmax)
    if new_max <= new_min:
        new_max = new_min + 1.0

    if pal_key != "default":
        norm_stops = base_mod.CUSTOM_PALETTES[pal_key]["stops"]
        stops = [(new_min + f * (new_max - new_min), r, g, b, a) for f, r, g, b, a in norm_stops]
    elif is_custom_range:
        span_old = max(1e-6, old_max - old_min)
        stops = [
            (new_min + ((v - old_min) / span_old) * (new_max - new_min), r, g, b, a)
            for v, r, g, b, a in base_stops
        ]
    else:
        stops = base_stops

    if not is_custom_range:
        if mode == "eps_prob":
            ticks = [0, 15, 30, 50, 70, 85, 100]
        elif mode == "eps_spread":
            ticks = [s[0] for s in base_stops]
        else:
            ticks_map = {
                "t2m": [-20, -10, -5, 0, 5, 10, 15, 20, 25, 30, 35],
                "tmax24h": [-20, -10, -5, 0, 5, 10, 15, 20, 25, 30, 35],
                "tmin24h": [-20, -10, -5, 0, 5, 10, 15, 20, 25, 30, 35],
                "tot_prec": [0, 0.5, 2, 5, 10, 20, 35, 55],
                "prec6h": [0, 0.5, 2, 5, 10, 20, 30, 40],
                "prec12h": [0, 0.5, 2, 5, 10, 20, 35, 50],
                "prec24h": [0, 0.5, 2, 5, 10, 20, 35, 60],
                "prec48h": [0, 1, 5, 10, 20, 40, 60, 80],
                "snow_prec": [0, 0.5, 1, 3, 6, 12, 20, 32, 45],
                "snow6h": [0, 0.2, 0.5, 1.5, 3, 6, 10, 15, 20],
                "snow12h": [0, 0.2, 1, 2, 5, 10, 15, 22, 30],
                "snow24h": [0, 0.5, 1, 2.5, 5, 10, 18, 28, 40],
                "snow48h": [0, 0.5, 1, 3, 8, 15, 25, 40, 60],
                "gust": [20, 30, 40, 50, 60, 70, 80, 90, 100, 115, 130, 150],
                "gust24h": [20, 30, 40, 50, 60, 70, 80, 90, 100, 115, 130, 150],
                "wind10m": [10, 20, 30, 40, 50, 60, 75, 90, 110],
                "clct": [0, 10, 25, 50, 75, 90, 100],
                "sun12h": [0, 1, 2, 4, 6, 8, 10, 12],
                "sun24h": [0, 1, 2, 4, 6, 8, 10, 12, 14, 16],
            }
            ticks = ticks_map[param]
    else:
        ticks = base_mod.build_nice_ticks(new_min, new_max, count=7)

    eff_step = float(step) if (step is not None and math.isfinite(step) and step > 0) else None
    if eff_step is not None and mode not in ("eps_prob", "eps_spread"):
        s_min = float(stops[0][0])
        s_max = float(stops[-1][0])
        if param in ("t2m", "tmax24h", "tmin24h") and vmin is None and vmax is None:
            s_min, s_max = -16.0, 22.0 if eff_step <= 1.0 else 28.0
        bins = base_mod.build_step_bins(stops, eff_step, s_min, s_max)
        if bins:
            b_lo, b_hi = bins[0][0], bins[-1][1]
            if len(bins) <= 14:
                step_ticks = [base_mod._fmt_tick_num(b[0]) for b in bins] + [base_mod._fmt_tick_num(b_hi)]
            else:
                stride = 2 if len(bins) <= 24 else 4
                step_ticks = [base_mod._fmt_tick_num(bins[i][0]) for i in range(0, len(bins), stride)]
                if step_ticks[-1] != base_mod._fmt_tick_num(b_hi):
                    step_ticks.append(base_mod._fmt_tick_num(b_hi))
            return (
                {
                    "title": f"{title} · {int(eff_step) if eff_step.is_integer() else eff_step} {unit}-Stufen",
                    "unit": unit,
                    "discrete": True,
                    "step": eff_step,
                    "bins": [
                        {
                            "lo": base_mod._fmt_tick_num(b[0]),
                            "hi": base_mod._fmt_tick_num(b[1]),
                            "color": f"rgba({b[2]},{b[3]},{b[4]},{round(max(0.22, b[5]/255.0), 2)})",
                        }
                        for b in bins
                    ],
                    "stops": [[round(float(s[0]), 2), s[1], s[2], s[3], s[4]] for s in stops],
                    "ticks": step_ticks,
                    "tickPositions": base_mod.build_bin_tick_positions(bins),
                    "vmin": base_mod._fmt_tick_num(b_lo),
                    "vmax": base_mod._fmt_tick_num(b_hi),
                    "cutoff": eff_cutoff,
                    "palette": pal_key,
                    "custom": (vmin is not None or vmax is not None or cutoff is not None or pal_key != "default"),
                },
                eff_cutoff,
                bins,
            )

    return (
        {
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
        },
        eff_cutoff,
        None,
    )


class AifsEngine:
    def __init__(
        self,
        base_dir: pathlib.Path,
        eu_engine: Optional[eu_mod.IconEuEngine] = None,
        skip_init_cache_check: bool = False,
    ) -> None:
        import weakref

        self.base_dir = base_dir.resolve()
        self.data_dir = self.base_dir / "data"
        self.cache_dir = self.base_dir / "cache" / "aifs"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)

        self._eu_engine = eu_engine
        self._eu_lock = threading.Lock()
        self.borders_path = self.data_dir / "europe_borders.geo.json"
        self.de_states_path = self.data_dir / "bundeslaender_de.geo.json"
        self._eu_grid_cache_path = self.data_dir / "icon_eu_grid_cache.npz"

        self._topo_lock = threading.Lock()
        self._hsurf_aifs: Optional[np.ndarray] = None
        self._land_aifs: Optional[np.ndarray] = None
        self._hsurf_hires: Optional[np.ndarray] = None
        self._land_hires: Optional[np.ndarray] = None
        self._topo_from_fallback: bool = False

        self._preferred_mirror_idx = 0
        self._key_locks_guard = threading.Lock()
        self._key_locks: "weakref.WeakValueDictionary[str, threading.Lock]" = weakref.WeakValueDictionary()
        self._run_lock = threading.Lock()
        self._active_run: Optional[str] = None
        self._available_runs: List[str] = []
        self._active_run_checked_at: float = 0.0

        self._cache_guard = SHARED_CACHE_LOCK
        self._mem_lock = threading.Lock()
        self._index_cache: "OrderedDict[Tuple[str, str, int], Dict[Tuple[str, str], List[Tuple[int, int, int]]]]" = OrderedDict()
        self._det_mem_cache: "OrderedDict[Tuple[str, str, int], np.ndarray]" = OrderedDict()
        self._det_ssrd_cache: "OrderedDict[Tuple[str, int], np.ndarray]" = OrderedDict()
        self._eps_raw_cache: "OrderedDict[Tuple[str, str, int], np.ndarray]" = OrderedDict()
        self._eps_ssrd_cache: "OrderedDict[Tuple[str, int], np.ndarray]" = OrderedDict()
        self._eps_summary_cache: "OrderedDict[Tuple[str, str, int], Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]]" = OrderedDict()
        self._contour_png_cache: "OrderedDict[Tuple[Any, ...], bytes]" = OrderedDict()
        self._overlay_png_cache: "OrderedDict[Tuple[Any, ...], Tuple[bytes, Dict[str, Any]]]" = OrderedDict()
        self._mpl_lock = threading.Lock()
        self._preload_lock = threading.Lock()
        self._status_lock = threading.Lock()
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

    def _get_eu_engine(self) -> eu_mod.IconEuEngine:
        with self._eu_lock:
            if self._eu_engine is None:
                self._eu_engine = eu_mod.IconEuEngine(self.base_dir, skip_init_cache_check=True)
            return self._eu_engine

    def _get_status_snapshot(self) -> Dict[str, Any]:
        with self._status_lock:
            return dict(self.preload_status)

    def _update_status(self, **kwargs: Any) -> None:
        with self._status_lock:
            self.preload_status.update(kwargs)

    def _get_lock(self, key: str) -> threading.Lock:
        with self._key_locks_guard:
            lock = self._key_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._key_locks[key] = lock
            return lock

    # ---------------- Topographie & Relief (gemeinsam mit ICON-EU) ----------------

    def _ensure_topo(self) -> Tuple[np.ndarray, np.ndarray]:
        with self._topo_lock:
            if (
                self._hsurf_aifs is not None
                and self._land_aifs is not None
                and (not self._topo_from_fallback or not self._eu_grid_cache_path.exists())
            ):
                return self._hsurf_aifs, self._land_aifs

            hsurf_hi: Optional[np.ndarray] = None
            land_hi: Optional[np.ndarray] = None
            if self._eu_grid_cache_path.exists():
                try:
                    with np.load(self._eu_grid_cache_path) as z:
                        hsurf_hi = z["hsurf_grid"].astype(np.float32)
                        land_hi = z["fr_land_grid"].astype(np.float32)
                except Exception:
                    hsurf_hi = None
            if hsurf_hi is None and self._eu_engine is not None:
                try:
                    g = self._eu_engine.ensure_grid_cache()
                    hsurf_hi = g["hsurf_grid"].astype(np.float32)
                    land_hi = g["fr_land_grid"].astype(np.float32)
                except Exception:
                    hsurf_hi = None

            if hsurf_hi is not None and land_hi is not None:
                self._hsurf_hires = hsurf_hi
                self._land_hires = land_hi
                ny_hi, nx_hi = hsurf_hi.shape
                r_idx = np.clip(np.round((EU_LAT_MAX - AIFS_LATS) / (EU_LAT_MAX - EU_LAT_MIN) * (ny_hi - 1)), 0, ny_hi - 1).astype(np.int32)
                c_idx = np.clip(np.round((AIFS_LONS - EU_LON_MIN) / (EU_LON_MAX - EU_LON_MIN) * (nx_hi - 1)), 0, nx_hi - 1).astype(np.int32)
                self._hsurf_aifs = np.where(np.isfinite(hsurf_hi[np.ix_(r_idx, c_idx)]), hsurf_hi[np.ix_(r_idx, c_idx)], 0.0).astype(np.float32)
                self._land_aifs = (land_hi[np.ix_(r_idx, c_idx)] >= 0.5)
                self._topo_from_fallback = False
            else:
                self._hsurf_aifs = np.zeros((AIFS_NY, AIFS_NX), dtype=np.float32)
                self._land_aifs = np.ones((AIFS_NY, AIFS_NX), dtype=bool)
                self._topo_from_fallback = True
            return self._hsurf_aifs, self._land_aifs

    def _lookup_point_topo(self, lat: float, lon: float) -> Tuple[Optional[float], bool]:
        self._ensure_topo()
        if self._hsurf_hires is not None and self._land_hires is not None:
            ny, nx = self._hsurf_hires.shape
            r = int(np.clip(round((EU_LAT_MAX - lat) / (EU_LAT_MAX - EU_LAT_MIN) * (ny - 1)), 0, ny - 1))
            c = int(np.clip(round((lon - EU_LON_MIN) / (EU_LON_MAX - EU_LON_MIN) * (nx - 1)), 0, nx - 1))
            hv = float(self._hsurf_hires[r, c])
            lv = bool(self._land_hires[r, c] >= 0.5)
            return (round(hv, 1) if math.isfinite(hv) else None), lv
        r = int(np.clip(round((EU_LAT_MAX - lat) / AIFS_DLAT), 0, AIFS_NY - 1))
        c = int(np.clip(round((lon - EU_LON_MIN) / AIFS_DLON), 0, AIFS_NX - 1))
        hv = float(self._hsurf_aifs[r, c]) if self._hsurf_aifs is not None else 0.0
        lv = bool(self._land_aifs[r, c]) if self._land_aifs is not None else True
        return (round(hv, 1) if math.isfinite(hv) else None), lv

    def render_relief_png(
        self,
        bbox: Optional[Tuple[float, float, float, float]] = None,
        out_w: int = 1000,
    ) -> bytes:
        return self._get_eu_engine().render_relief_png(bbox=bbox, out_w=out_w)

    def relief_etag(
        self,
        bbox: Optional[Tuple[float, float, float, float]] = None,
        out_w: int = 1000,
    ) -> str:
        return self._get_eu_engine().relief_etag(bbox=bbox, out_w=out_w)

    def render_relief_png_with_etag(
        self,
        bbox: Optional[Tuple[float, float, float, float]] = None,
        out_w: int = 1000,
    ) -> Tuple[bytes, str]:
        return self._get_eu_engine().render_relief_png_with_etag(bbox=bbox, out_w=out_w)

    # ---------------- Gemeinsames 12-GB-Cache-Limit ----------------

    def get_cache_size_bytes(self, use_cache: bool = True) -> int:
        return base_mod.get_dir_cache_size_bytes(self.base_dir / "cache", use_cache=use_cache)

    def get_cache_mb(self) -> float:
        return round(self.get_cache_size_bytes() / (1024 * 1024), 1)

    def enforce_cache_limit(self, keep_run_id: Optional[str] = None) -> float:
        with self._cache_guard:
            keep_slug = base_mod.run_to_slug(keep_run_id) if keep_run_id else ""
            base_mod.prune_old_runs_if_enabled(self.base_dir, keep_model=self.cache_dir.name, keep_slug=keep_slug or None)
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
                        or base_mod._is_run_protected(model_dir.name, run_dir.name)
                    )
                    bucket = keep_files if is_keep else other_files
                    for f in run_dir.iterdir():
                        if f.is_file() and f.name not in PROTECTED_CACHE_FILES and not f.name.endswith(base_mod._TEMP_CACHE_SUFFIXES):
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

            base_mod.invalidate_cache_size(root_cache)
            return round(total / (1024 * 1024), 1)

    def _clear_mem_caches(self, keep_run_id: Optional[str] = None) -> None:
        with self._mem_lock:
            if not keep_run_id:
                self._index_cache.clear()
                self._det_mem_cache.clear()
                self._det_ssrd_cache.clear()
                self._eps_raw_cache.clear()
                self._eps_ssrd_cache.clear()
                self._eps_summary_cache.clear()
                self._contour_png_cache.clear()
                self._overlay_png_cache.clear()
            else:
                for cache in (
                    self._index_cache,
                    self._det_mem_cache,
                    self._det_ssrd_cache,
                    self._eps_raw_cache,
                    self._eps_ssrd_cache,
                    self._eps_summary_cache,
                ):
                    for k in [k for k in cache if k[0] != keep_run_id]:
                        del cache[k]
                for cache in (self._contour_png_cache, self._overlay_png_cache):
                    for k in list(cache.keys()):
                        drop = False
                        if isinstance(k, tuple) and k:
                            if k[0] == "std" and len(k) > 1:
                                drop = (k[1] != keep_run_id)
                            elif k[0] in ("mean", "merge") and len(k) > 1 and isinstance(k[1], tuple):
                                drop = any(r != keep_run_id for r in k[1])
                            elif k[0] == "diff" and len(k) > 2:
                                drop = (k[1] != keep_run_id or k[2] != keep_run_id)
                            elif k[0] != keep_run_id:
                                drop = True
                        if drop:
                            del cache[k]

    def _put_det_mem(self, run_id: str, param: str, hour: int, arr: np.ndarray) -> None:
        key = (run_id, param, int(hour))
        with self._mem_lock:
            self._det_mem_cache[key] = arr
            self._det_mem_cache.move_to_end(key)
            while len(self._det_mem_cache) > 160:
                self._det_mem_cache.popitem(last=False)

    def _get_det_mem(self, run_id: str, param: str, hour: int) -> Optional[np.ndarray]:
        key = (run_id, param, int(hour))
        with self._mem_lock:
            arr = self._det_mem_cache.get(key)
            if arr is not None:
                self._det_mem_cache.move_to_end(key)
            return arr

    def _put_eps_raw_mem(self, run_id: str, param: str, hour: int, arr: np.ndarray) -> None:
        key = (run_id, param, int(hour))
        stored = arr.astype(np.float16, copy=False) if arr.dtype != np.float16 else arr
        with self._mem_lock:
            self._eps_raw_cache[key] = stored
            self._eps_raw_cache.move_to_end(key)
            while len(self._eps_raw_cache) > 96:
                self._eps_raw_cache.popitem(last=False)

    def _get_eps_raw_mem(self, run_id: str, param: str, hour: int) -> Optional[np.ndarray]:
        key = (run_id, param, int(hour))
        with self._mem_lock:
            arr = self._eps_raw_cache.get(key)
            if arr is not None:
                self._eps_raw_cache.move_to_end(key)
        return arr.astype(np.float32) if arr is not None else None

    def _put_eps_summary_mem(
        self,
        key: Tuple[str, str, int],
        summary: Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray],
    ) -> None:
        with self._mem_lock:
            self._eps_summary_cache[key] = summary
            self._eps_summary_cache.move_to_end(key)
            while len(self._eps_summary_cache) > 192:
                self._eps_summary_cache.popitem(last=False)

    def _get_eps_summary(
        self,
        run_id: str,
        param: str,
        hour: int,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """Gecachte float16-(mean, p10, p50, p90)-Zusammenfassungen (RAM-LRU + persistenter Disk-Cache)."""
        key = (run_id, param, int(hour))
        with self._mem_lock:
            hit = self._eps_summary_cache.get(key)
            if hit is not None:
                self._eps_summary_cache.move_to_end(key)
                return hit

        lock = self._get_lock(f"aifs:epssum:{run_id}:{param}:{int(hour)}")
        with lock:
            with self._mem_lock:
                hit = self._eps_summary_cache.get(key)
                if hit is not None:
                    self._eps_summary_cache.move_to_end(key)
                    return hit
            run_dir = self._run_dir(run_id, create=False)
            sum_stem = f"{param}_h{int(hour):03d}"
            disk_hit = base_mod.load_eps_summary(run_dir, sum_stem)
            if disk_hit is not None:
                self._put_eps_summary_mem(key, disk_hit)
                return disk_hit

            stack = self.get_eps_grid(run_id, param, hour)
            if int(hour) == 0 and param in ("tot_prec", "snow_prec", "sun6h", "sun12h", "sun24h"):
                summary = base_mod.fast_nan_stats(stack)
                summary = tuple(a.astype(np.float16) for a in summary)  # type: ignore[assignment]
            else:
                summary = base_mod.compute_and_save_eps_summary(self._run_dir(run_id), sum_stem, stack)
            self._put_eps_summary_mem(key, summary)
            return summary

    def get_cache_inventory(self) -> Dict[str, Any]:
        current_slug = base_mod.run_to_slug(self._active_run) if self._active_run else None
        return base_mod.scan_model_cache_inventory(self.cache_dir, current_slug)

    def clear_cache(
        self,
        include_current: bool = False,
        keep_run_id: Optional[str] = None,
        only_slugs: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        removed = 0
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
                            removed += 1
                elif include_current:
                    for p in dirs:
                        shutil.rmtree(p, ignore_errors=True)
                        removed += 1
                else:
                    if keep_run_id:
                        keep_slug = base_mod.run_to_slug(keep_run_id)
                    elif self._active_run:
                        keep_slug = base_mod.run_to_slug(self._active_run)
                    else:
                        keep_slug = dirs[0].name if dirs else None
                    for p in dirs:
                        if p.name != keep_slug:
                            shutil.rmtree(p, ignore_errors=True)
                            removed += 1
            base_mod.invalidate_cache_size(self.base_dir / "cache")
        mem_keep = None if (include_current or safe_only is not None) else keep_run_id
        self._clear_mem_caches(keep_run_id=mem_keep)
        return {
            "ok": True,
            "removed_runs": removed,
            "cache_mb": self.get_cache_mb(),
            "max_cache_mb": MAX_CACHE_MB,
        }

    def clear_old_runs(self, keep_run_id: str) -> Dict[str, Any]:
        return self.clear_cache(include_current=False, keep_run_id=keep_run_id)

    # ---------------- ECMWF Open Data HTTP / .index / Range-Requests ----------------

    def _ordered_mirrors(self) -> List[Tuple[int, str]]:
        idx = self._preferred_mirror_idx % len(AIFS_MIRRORS)
        order = [(idx, AIFS_MIRRORS[idx])]
        for i, m in enumerate(AIFS_MIRRORS):
            if i != idx:
                order.append((i, m))
        return order

    def _http_fetch(
        self,
        rel_path: str,
        byte_range: Optional[Tuple[int, int]] = None,
        timeout: int = 30,
        retries: int = 3,
        cancel_event: Optional[threading.Event] = None,
    ) -> bytes:
        return _AIFS_CLIENT.fetch(
            rel_path,
            byte_range=byte_range,
            timeout=timeout,
            retries=retries,
            cancel_event=cancel_event,
        )

    def _http_exists_rel(self, rel_path: str, timeout: int = 6, fast_404: bool = True) -> bool:
        return _AIFS_CLIENT.exists_rel(rel_path, timeout=timeout, fast_404=fast_404)

    @staticmethod
    def _rel_path(run_id: str, kind: str, step: int, ext: str) -> str:
        run_dt = base_mod.parse_run_dt(run_id)
        ymd = run_dt.strftime("%Y%m%d")
        hh = run_dt.strftime("%H")
        h = int(step)
        if kind == "oper":
            return f"{ymd}/{hh}z/aifs-single/0p25/oper/{ymd}{hh}0000-{h}h-oper-fc.{ext}"
        return f"{ymd}/{hh}z/aifs-ens/0p25/enfo/{ymd}{hh}0000-{h}h-enfo-pf.{ext}"

    def _get_index_map(
        self,
        run_id: str,
        kind: str,
        step: int,
        cancel_event: Optional[threading.Event] = None,
    ) -> Dict[Tuple[str, str], List[Tuple[int, int, int]]]:
        key = (run_id, kind, int(step))
        with self._mem_lock:
            hit = self._index_cache.get(key)
            if hit is not None:
                self._index_cache.move_to_end(key)
                return hit

        lock = self._get_lock(f"aifs:idx:{run_id}:{kind}:{int(step)}")
        base_mod._acquire_lock_cancellable(lock, cancel_event)
        try:
            with self._mem_lock:
                hit = self._index_cache.get(key)
                if hit is not None:
                    self._index_cache.move_to_end(key)
                    return hit

            rel = self._rel_path(run_id, kind, step, "index")
            raw = self._http_fetch(rel, timeout=25, retries=3, cancel_event=cancel_event)
            idx_map: Dict[Tuple[str, str], List[Tuple[int, int, int]]] = {}
            for line in raw.decode("utf-8", "replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                lt = str(rec.get("levtype") or "")
                pm = str(rec.get("param") or "")
                off = int(rec.get("_offset", 0))
                ln = int(rec.get("_length", 0))
                num_raw = rec.get("number")
                num = int(num_raw) if num_raw is not None and str(num_raw).isdigit() else 0
                idx_map.setdefault((lt, pm), []).append((num, off, ln))
            for lst in idx_map.values():
                lst.sort(key=lambda t: t[0])

            with self._mem_lock:
                self._index_cache[key] = idx_map
                self._index_cache.move_to_end(key)
                while len(self._index_cache) > 180:
                    self._index_cache.popitem(last=False)
            return idx_map
        finally:
            lock.release()

    def _fetch_det_var(
        self,
        run_id: str,
        step: int,
        param_code: str,
        levtype: str = "sfc",
        cancel_event: Optional[threading.Event] = None,
    ) -> np.ndarray:
        idx_map = self._get_index_map(run_id, "oper", step, cancel_event=cancel_event)
        entries = idx_map.get((levtype, param_code))
        if not entries:
            raise RuntimeError(f"ECMWF AIFS Feld '{param_code}' (levtype={levtype}) fehlt in {run_id} +{step}h (oper).")
        _num, off, ln = entries[0]
        rel_grib = self._rel_path(run_id, "oper", step, "grib2")
        raw = self._http_fetch(rel_grib, byte_range=(off, off + ln - 1), timeout=30, retries=3, cancel_event=cancel_event)
        arr, units = _decode_aifs_europe(raw, return_units=True)
        return _normalize_grib_units(arr, param_code, units)

    def _fetch_eps_var(
        self,
        run_id: str,
        step: int,
        param_code: str,
        levtype: str = "sfc",
        workers: int = AIFS_DOWNLOAD_WORKERS,
        cancel_event: Optional[threading.Event] = None,
        progress_cb: Optional[Callable[[int, int], None]] = None,
        pool: Optional[concurrent.futures.ThreadPoolExecutor] = None,
    ) -> np.ndarray:
        idx_map = self._get_index_map(run_id, "pf", step, cancel_event=cancel_event)
        entries = idx_map.get((levtype, param_code))
        if not entries:
            raise RuntimeError(f"ECMWF AIFS-EPS Feld '{param_code}' fehlt in {run_id} +{step}h (pf).")

        valid_entries = [(num, off, ln) for num, off, ln in entries if 1 <= num <= AIFS_EPS_MEMBERS]
        chunks = ecmwf_http.coalesce_ranges(valid_entries, max_gap=65536, max_chunk=4 * 1024 * 1024)

        rel_grib = self._rel_path(run_id, "pf", step, "grib2")
        stack = np.full((AIFS_EPS_MEMBERS, AIFS_NY, AIFS_NX), np.nan, dtype=np.float32)
        total_members = len(valid_entries)
        done_members = 0
        done_lock = threading.Lock()

        def _fetch_chunk(chunk: Tuple[int, int, List[Tuple[Any, int, int]]]) -> None:
            nonlocal done_members
            c_start, c_end, c_items = chunk
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("Preload abgebrochen")
            blob = self._http_fetch(rel_grib, byte_range=(c_start, c_end), timeout=35, retries=3, cancel_event=cancel_event)
            raw_items = [
                (int(num), blob[off - c_start : off - c_start + ln])
                for num, off, ln in c_items
                if 1 <= int(num) <= AIFS_EPS_MEMBERS
            ]
            need_units = param_code in ("tp", "sf", "tcc")
            decoded = grib_mp_worker.decode_aifs_messages_parallel(
                raw_items, AIFS_LATS, AIFS_LONS, use_mp=(len(raw_items) >= 2), return_units=need_units
            )
            for item in decoded:
                if need_units:
                    num, arr_eu, units = item
                    stack[num - 1] = _normalize_grib_units(arr_eu, param_code, units)
                else:
                    num, arr_eu = item
                    stack[num - 1] = arr_eu
            if progress_cb is not None and raw_items:
                with done_lock:
                    done_members += len(raw_items)
                    progress_cb(min(done_members, total_members), total_members)

        own_pool = pool is None
        use_pool = pool if pool is not None else concurrent.futures.ThreadPoolExecutor(max_workers=min(workers, len(chunks)))
        cancelled = False
        futs = [use_pool.submit(_fetch_chunk, ch) for ch in chunks]
        try:
            for fut in base_mod._iter_completed_cancellable(futs, cancel_event):
                fut.result()
        except InterruptedError:
            cancelled = True
            for f in futs:
                f.cancel()
            raise
        except Exception:
            for f in futs:
                f.cancel()
            raise
        finally:
            if own_pool:
                base_mod._shutdown_pool(use_pool, cancel_event, cancelled)
        return stack

    # ---------------- Lauf-Erkennung ----------------

    def list_complete_runs(self, force: bool = False, limit: int = AIFS_MAX_AVAILABLE_RUNS) -> List[str]:
        with self._run_lock:
            if not force and self._available_runs and (time.time() - self._active_run_checked_at) < 300:
                return list(self._available_runs[:limit])

            now_utc = dt.datetime.now(dt.timezone.utc)
            latest_cycle_h = (now_utc.hour // 6) * 6
            cursor = now_utc.replace(hour=latest_cycle_h, minute=0, second=0, microsecond=0)
            candidates = [
                (cursor - dt.timedelta(hours=6 * i)).strftime("%Y-%m-%dT%H:00")
                for i in range(14)
            ]

            def _check_complete(rid: str) -> bool:
                op_180 = self._rel_path(rid, "oper", AIFS_MAX_HOUR, "index")
                pf_180 = self._rel_path(rid, "pf", AIFS_MAX_HOUR, "index")
                return self._http_exists_rel(op_180) and self._http_exists_rel(pf_180)

            found: List[str] = []
            batch1 = candidates[: min(len(candidates), limit + 2)]
            batch2 = candidates[len(batch1):]
            try:
                with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                    for batch in (batch1, batch2):
                        if not batch or len(found) >= limit:
                            break
                        statuses = list(pool.map(_check_complete, batch))
                        for rid, ok in zip(batch, statuses):
                            if ok:
                                found.append(rid)
                                if len(found) >= limit:
                                    break
            except Exception:
                pass

            # Fallback auf lokal gecachte Läufe (>=5 Dateien immer mit einmischen)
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
                    found = found[:limit]

            if not found:
                if self._available_runs:
                    return list(self._available_runs[:limit])
                if self._active_run:
                    return [self._active_run]
                raise RuntimeError("Kein vollständiger ECMWF AIFS / AIFS-EPS Lauf verfügbar.")

            newest = found[0]
            if self._active_run and self._active_run != newest and newest not in self._available_runs:
                self._clear_mem_caches(keep_run_id=newest)
            self._available_runs = list(found)
            self._active_run = newest
            self._active_run_checked_at = time.time()
            print(f"[AIFS] Verfügbare Läufe ({len(found)}): {', '.join(found)}", flush=True)
            return list(found[:limit])

    def find_latest_complete_run(self, force: bool = False) -> str:
        return self.list_complete_runs(force=force, limit=AIFS_MAX_AVAILABLE_RUNS)[0]

    def _run_dir(self, run_id: str, create: bool = True) -> pathlib.Path:
        d = self.cache_dir / base_mod.run_to_slug(run_id)
        if create:
            d.mkdir(parents=True, exist_ok=True)
        return d

    # ---------------- Cache-Prüfung & Hilfs-Stunden ----------------

    @staticmethod
    def _temp24h_sub_hours(hour: int) -> List[int]:
        h = int(hour)
        if h <= 0:
            return [0]
        return [k for k in range(max(0, h - 24), h + 1, 6)]

    @staticmethod
    def _sun_6h_sub_hours(hour: int, win_h: int) -> List[int]:
        h = int(hour)
        return [sh for sh in range(6, h + 1, 6) if sh > h - int(win_h)]

    def _det_path(self, run_id: str, cache_key: str, hour: int) -> pathlib.Path:
        return self._run_dir(run_id) / f"det_{cache_key}_h{int(hour):03d}.npy"

    def _eps_stem(self, cache_key: str, hour: int) -> str:
        return f"eps_{cache_key}_h{int(hour):03d}"

    def _list_run_files(self, run_id: str) -> set:
        rd = self._run_dir(run_id, create=False)
        if not rd.exists():
            return set()
        try:
            return set(os.listdir(rd))
        except OSError:
            return set()

    def is_det_cached(self, run_id: str, param: str, hour: int, files_set: Optional[set] = None) -> bool:
        h = int(hour)
        if param in ("tot_prec", "snow_prec") and h == 0:
            return True
        if param in AIFS_PREC_WINDOWS:
            if h == 0:
                return True
            prev_h = max(0, h - AIFS_PREC_WINDOWS[param])
            return self.is_det_cached(run_id, "tot_prec", h, files_set=files_set) and self.is_det_cached(run_id, "tot_prec", prev_h, files_set=files_set)
        if param in AIFS_SNOW_WINDOWS:
            if h == 0:
                return True
            prev_h = max(0, h - AIFS_SNOW_WINDOWS[param])
            return self.is_det_cached(run_id, "snow_prec", h, files_set=files_set) and self.is_det_cached(run_id, "snow_prec", prev_h, files_set=files_set)
        if param in ("tmax24h", "tmin24h"):
            return all(self.is_det_cached(run_id, "t2m", sh, files_set=files_set) for sh in self._temp24h_sub_hours(h))
        if param == "gust24h":
            return all(self.is_det_cached(run_id, "gust", sh, files_set=files_set) for sh in self._temp24h_sub_hours(h))
        if param == "sun6h":
            if h == 0:
                return True
            return (f"det_SUN_6H_h{h:03d}.npy" in files_set) if files_set is not None else self._det_path(run_id, "SUN_6H", h).exists()
        if param in ("sun12h", "sun24h"):
            win = 12 if param == "sun12h" else 24
            subs = self._sun_6h_sub_hours(h, win)
            if not subs:
                return False
            if files_set is not None:
                return all(f"det_SUN_6H_h{sh:03d}.npy" in files_set for sh in subs)
            return all(self._det_path(run_id, "SUN_6H", sh).exists() for sh in subs)
        if param not in AIFS_PARAM_CONFIG:
            return False
        ck = AIFS_PARAM_CONFIG[param]["cache_key"]
        return (f"det_{ck}_h{h:03d}.npy" in files_set) if files_set is not None else self._det_path(run_id, ck, h).exists()

    def is_eps_cached(self, run_id: str, param: str, hour: int, files_set: Optional[set] = None) -> bool:
        if param in AIFS_PARAM_CONFIG and not AIFS_PARAM_CONFIG[param].get("eps_supported", True):
            return False
        h = int(hour)
        if param in ("tot_prec", "snow_prec") and h == 0:
            return True
        if param in AIFS_PREC_WINDOWS:
            if h == 0:
                return True
            prev_h = max(0, h - AIFS_PREC_WINDOWS[param])
            return self.is_eps_cached(run_id, "tot_prec", h, files_set=files_set) and self.is_eps_cached(run_id, "tot_prec", prev_h, files_set=files_set)
        if param in AIFS_SNOW_WINDOWS:
            if h == 0:
                return True
            prev_h = max(0, h - AIFS_SNOW_WINDOWS[param])
            return self.is_eps_cached(run_id, "snow_prec", h, files_set=files_set) and self.is_eps_cached(run_id, "snow_prec", prev_h, files_set=files_set)
        if param in ("tmax24h", "tmin24h"):
            return all(self.is_eps_cached(run_id, "t2m", sh, files_set=files_set) for sh in self._temp24h_sub_hours(h))
        if param == "gust24h":
            return all(self.is_eps_cached(run_id, "gust", sh, files_set=files_set) for sh in self._temp24h_sub_hours(h))
        if param == "sun6h":
            return h == 0 or base_mod.eps_cache_exists(self._run_dir(run_id), self._eps_stem("SUN_6H", h), files_set=files_set)
        if param in ("sun12h", "sun24h"):
            win = 12 if param == "sun12h" else 24
            subs = self._sun_6h_sub_hours(h, win)
            rd = self._run_dir(run_id)
            return bool(subs) and all(
                base_mod.eps_cache_exists(rd, self._eps_stem("SUN_6H", sh), files_set=files_set) for sh in subs
            )
        if param not in AIFS_PARAM_CONFIG:
            return False
        ck = AIFS_PARAM_CONFIG[param]["cache_key"]
        return base_mod.eps_cache_exists(self._run_dir(run_id), self._eps_stem(ck, h), files_set=files_set)

    # ---------------- Hauptlauf-Abruf (aifs-single) ----------------

    def _get_det_ssrd(self, run_id: str, hour: int, cancel_event: Optional[threading.Event] = None) -> np.ndarray:
        h = int(hour)
        if h <= 0:
            return np.zeros((AIFS_NY, AIFS_NX), dtype=np.float32)
        key = (run_id, h)
        with self._mem_lock:
            hit = self._det_ssrd_cache.get(key)
            if hit is not None:
                self._det_ssrd_cache.move_to_end(key)
                return hit
        lock = self._get_lock(f"aifs:det:ssrd:{run_id}:{h}")
        base_mod._acquire_lock_cancellable(lock, cancel_event)
        try:
            with self._mem_lock:
                hit = self._det_ssrd_cache.get(key)
                if hit is not None:
                    self._det_ssrd_cache.move_to_end(key)
                    return hit
            arr = self._fetch_det_var(run_id, h, "ssrd", cancel_event=cancel_event)
            arr = np.where(np.isfinite(arr) & (arr < 0.0), 0.0, arr).astype(np.float32)
            with self._mem_lock:
                self._det_ssrd_cache[key] = arr
                self._det_ssrd_cache.move_to_end(key)
                while len(self._det_ssrd_cache) > 64:
                    self._det_ssrd_cache.popitem(last=False)
            return arr
        finally:
            lock.release()

    def _ensure_det_sun_6h(
        self,
        run_id: str,
        sub_hours: Sequence[int],
        enforce_cache: bool = True,
        progress_cb: Optional[Callable[[int], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> Dict[int, np.ndarray]:
        req_hours = sorted({int(sh) for sh in sub_hours if int(sh) >= 6 and int(sh) % 6 == 0})
        out: Dict[int, np.ndarray] = {}
        missing: List[int] = []
        for sh in req_hours:
            mem = self._get_det_mem(run_id, "sun6h", sh)
            if mem is not None:
                out[sh] = mem
            else:
                path = self._det_path(run_id, "SUN_6H", sh)
                if path.exists():
                    arr = base_mod._safe_load_npy(path)
                    if arr is not None:
                        self._put_det_mem(run_id, "sun6h", sh, arr)
                        out[sh] = arr
                    else:
                        missing.append(sh)
                else:
                    missing.append(sh)

        if not missing:
            return out

        lock = self._get_lock(f"aifs:det:sun6h:{run_id}")
        base_mod._acquire_lock_cancellable(lock, cancel_event)
        try:
            still_missing: List[int] = []
            for sh in missing:
                mem = self._get_det_mem(run_id, "sun6h", sh)
                if mem is not None:
                    out[sh] = mem
                else:
                    path = self._det_path(run_id, "SUN_6H", sh)
                    if path.exists():
                        arr = base_mod._safe_load_npy(path)
                        if arr is not None:
                            self._put_det_mem(run_id, "sun6h", sh, arr)
                            out[sh] = arr
                        else:
                            still_missing.append(sh)
                    else:
                        still_missing.append(sh)
            if not still_missing:
                return out

            hsurf_aifs, _land_aifs = self._ensure_topo()
            lat2d, lon2d = np.meshgrid(AIFS_LATS, AIFS_LONS, indexing="ij")
            run_dt = base_mod.parse_run_dt(run_id)
            zeros = np.zeros((AIFS_NY, AIFS_NX), dtype=np.float32)

            solar_cache: Dict[int, Tuple[np.ndarray, np.ndarray]] = {}
            daylight_missing: List[int] = []
            for sh in still_missing:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("Preload abgebrochen")
                astro_h, ghi_cs, max_elev = _compute_solar_clearsky_6h(
                    lat2d, lon2d, hsurf_aifs, run_dt + dt.timedelta(hours=sh)
                )
                if max_elev < 0.5:
                    _atomic_save_npy(self._det_path(run_id, "SUN_6H", sh), zeros)
                    self._put_det_mem(run_id, "sun6h", sh, zeros)
                    out[sh] = zeros
                    if progress_cb is not None:
                        progress_cb(sh)
                else:
                    solar_cache[sh] = (astro_h, ghi_cs)
                    daylight_missing.append(sh)

            if daylight_missing:
                req_ssrd = sorted({sh for sh in daylight_missing} | {sh - 6 for sh in daylight_missing if sh > 6})
                ssrd_map: Dict[int, np.ndarray] = {0: zeros}
                to_fetch = []
                for k in req_ssrd:
                    with self._mem_lock:
                        hit = self._det_ssrd_cache.get((run_id, k))
                    if hit is not None:
                        ssrd_map[k] = hit
                    else:
                        to_fetch.append(k)
                if to_fetch:
                    pool = concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(to_fetch)))
                    cancelled = False
                    futs = {pool.submit(self._get_det_ssrd, run_id, k, cancel_event): k for k in to_fetch}
                    try:
                        for fut in base_mod._iter_completed_cancellable(list(futs.keys()), cancel_event):
                            k = futs[fut]
                            ssrd_map[k] = fut.result()
                    except InterruptedError:
                        cancelled = True
                        for f in futs:
                            f.cancel()
                        raise
                    finally:
                        base_mod._shutdown_pool(pool, cancel_event, cancelled)

                for sh in daylight_missing:
                    astro_h, ghi_cs = solar_cache[sh]
                    sun_6h = _sun_6h_from_ssrd(ssrd_map[sh - 6], ssrd_map[sh], astro_h, ghi_cs)
                    _atomic_save_npy(self._det_path(run_id, "SUN_6H", sh), sun_6h)
                    self._put_det_mem(run_id, "sun6h", sh, sun_6h)
                    out[sh] = sun_6h
                    if progress_cb is not None:
                        progress_cb(sh)

            if enforce_cache:
                self.enforce_cache_limit(keep_run_id=run_id)
        finally:
            lock.release()
        return out

    def get_det_grid(
        self,
        run_id: str,
        param: str,
        hour: int,
        enforce_cache: bool = True,
        cancel_event: Optional[threading.Event] = None,
    ) -> np.ndarray:
        h = int(hour)
        if h < 0 or h > AIFS_MAX_HOUR or h % 6 != 0:
            raise ValueError(f"ECMWF AIFS unterstützt 6h-Schritte von 0 bis {AIFS_MAX_HOUR}h (angefragt: +{h}h).")

        if param in ("tot_prec", "snow_prec") and h == 0:
            return np.zeros((AIFS_NY, AIFS_NX), dtype=np.float32)

        if param in AIFS_PREC_WINDOWS:
            if h == 0:
                return np.zeros((AIFS_NY, AIFS_NX), dtype=np.float32)
            prev_h = max(0, h - AIFS_PREC_WINDOWS[param])
            cur = self.get_det_grid(run_id, "tot_prec", h, enforce_cache=enforce_cache, cancel_event=cancel_event)
            if prev_h == 0:
                return cur
            prev = self.get_det_grid(run_id, "tot_prec", prev_h, enforce_cache=enforce_cache, cancel_event=cancel_event)
            return np.where(np.isfinite(cur) & np.isfinite(prev), np.maximum(0.0, cur - prev), np.nan).astype(np.float32)

        if param in AIFS_SNOW_WINDOWS:
            if h == 0:
                return np.zeros((AIFS_NY, AIFS_NX), dtype=np.float32)
            prev_h = max(0, h - AIFS_SNOW_WINDOWS[param])
            cur = self.get_det_grid(run_id, "snow_prec", h, enforce_cache=enforce_cache, cancel_event=cancel_event)
            if prev_h == 0:
                return cur
            prev = self.get_det_grid(run_id, "snow_prec", prev_h, enforce_cache=enforce_cache, cancel_event=cancel_event)
            return np.where(np.isfinite(cur) & np.isfinite(prev), np.maximum(0.0, cur - prev), np.nan).astype(np.float32)

        if param in ("tmax24h", "tmin24h"):
            subs = self._temp24h_sub_hours(h)
            missing_subs = [sh for sh in subs if not self.is_det_cached(run_id, "t2m", sh)]
            if len(missing_subs) > 1:
                with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(missing_subs))) as pool:
                    list(pool.map(lambda sh: self.get_det_grid(run_id, "t2m", sh, enforce_cache=False, cancel_event=cancel_event), missing_subs))
                if enforce_cache:
                    self.enforce_cache_limit(keep_run_id=run_id)
            arrs = [self.get_det_grid(run_id, "t2m", sh, enforce_cache=enforce_cache, cancel_event=cancel_event) for sh in subs]
            stacked = np.stack(arrs, axis=0)
            return (np.nanmax(stacked, axis=0) if param == "tmax24h" else np.nanmin(stacked, axis=0)).astype(np.float32)

        if param == "gust24h":
            subs = self._temp24h_sub_hours(h)
            missing_subs = [sh for sh in subs if not self.is_det_cached(run_id, "gust", sh)]
            if len(missing_subs) > 1:
                with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(missing_subs))) as pool:
                    list(pool.map(lambda sh: self.get_det_grid(run_id, "gust", sh, enforce_cache=False, cancel_event=cancel_event), missing_subs))
                if enforce_cache:
                    self.enforce_cache_limit(keep_run_id=run_id)
            arrs = [self.get_det_grid(run_id, "gust", sh, enforce_cache=enforce_cache, cancel_event=cancel_event) for sh in subs]
            return np.fmax.reduce(arrs).astype(np.float32)

        if param == "sun6h":
            if h == 0:
                return np.zeros((AIFS_NY, AIFS_NX), dtype=np.float32)
            return self._ensure_det_sun_6h(run_id, [h], enforce_cache=enforce_cache, cancel_event=cancel_event)[h]

        if param in ("sun12h", "sun24h"):
            if h == 0:
                return np.zeros((AIFS_NY, AIFS_NX), dtype=np.float32)
            win = 12 if param == "sun12h" else 24
            subs = self._sun_6h_sub_hours(h, win)
            blocks = self._ensure_det_sun_6h(run_id, subs, enforce_cache=enforce_cache, cancel_event=cancel_event)
            total = np.zeros((AIFS_NY, AIFS_NX), dtype=np.float32)
            for sh in subs:
                total = total + np.nan_to_num(blocks[sh], nan=0.0)
            return np.round(total, 2).astype(np.float32)

        if param not in AIFS_PARAM_CONFIG:
            raise ValueError(f"Unbekannter AIFS-Parameter: {param}")

        mem = self._get_det_mem(run_id, param, h)
        if mem is not None:
            return mem

        ck = AIFS_PARAM_CONFIG[param]["cache_key"]
        path = self._det_path(run_id, ck, h)
        if path.exists():
            arr = base_mod._safe_load_npy(path)
            if arr is not None:
                self._put_det_mem(run_id, param, h, arr)
                return arr

        lock = self._get_lock(f"aifs:det:{run_id}:{ck}:{h}")
        base_mod._acquire_lock_cancellable(lock, cancel_event)
        try:
            mem = self._get_det_mem(run_id, param, h)
            if mem is not None:
                return mem
            if path.exists():
                arr = base_mod._safe_load_npy(path)
                if arr is not None:
                    self._put_det_mem(run_id, param, h, arr)
                    return arr

            if param == "t2m":
                raw = self._fetch_det_var(run_id, h, "2t", cancel_event=cancel_event)
                arr = (raw - np.float32(273.15)).astype(np.float32)
            elif param == "tot_prec":
                raw = self._fetch_det_var(run_id, h, "tp", cancel_event=cancel_event)
                arr = np.where(np.isfinite(raw) & (raw < 0.0), 0.0, raw).astype(np.float32)
            elif param == "snow_prec":
                raw = self._fetch_det_var(run_id, h, "sf", cancel_event=cancel_event)
                arr = np.where(np.isfinite(raw) & (raw < 0.0), 0.0, raw).astype(np.float32)
            elif param == "clct":
                raw = self._fetch_det_var(run_id, h, "tcc", cancel_event=cancel_event)
                arr = np.where(np.isfinite(raw), np.clip(raw, 0.0, 100.0), np.nan).astype(np.float32)
            elif param == "wind10m":
                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                    fu = pool.submit(self._fetch_det_var, run_id, h, "10u", "sfc", cancel_event)
                    fv = pool.submit(self._fetch_det_var, run_id, h, "10v", "sfc", cancel_event)
                    u10, v10 = fu.result(), fv.result()
                arr = (np.hypot(u10, v10) * np.float32(3.6)).astype(np.float32)
            elif param == "gust":
                _hsurf, land_mask = self._ensure_topo()
                with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                    f10u = pool.submit(self._fetch_det_var, run_id, h, "10u", "sfc", cancel_event)
                    f10v = pool.submit(self._fetch_det_var, run_id, h, "10v", "sfc", cancel_event)
                    f100u = pool.submit(self._fetch_det_var, run_id, h, "100u", "sfc", cancel_event)
                    f100v = pool.submit(self._fetch_det_var, run_id, h, "100v", "sfc", cancel_event)
                    u10, v10, u100, v100 = f10u.result(), f10v.result(), f100u.result(), f100v.result()
                arr, w10_arr = _derive_gust_kmh(u10, v10, u100, v100, land_mask)
                w10_path = self._det_path(run_id, "WIND_10M", h)
                if not w10_path.exists():
                    _atomic_save_npy(w10_path, w10_arr)
                    self._put_det_mem(run_id, "wind10m", h, w10_arr)
            else:
                raise ValueError(f"Unbekannter AIFS-Parameter: {param}")

            _atomic_save_npy(path, arr)
            self._put_det_mem(run_id, param, h, arr)
            if enforce_cache:
                self.enforce_cache_limit(keep_run_id=run_id)
            return arr
        finally:
            lock.release()

    # ---------------- 50-Member-Ensemble-Abruf (aifs-ens) ----------------

    def _get_eps_ssrd(
        self,
        run_id: str,
        hour: int,
        workers: int = AIFS_DOWNLOAD_WORKERS,
        cancel_event: Optional[threading.Event] = None,
        progress_cb: Optional[Callable[[int, int], None]] = None,
        pool: Optional[concurrent.futures.ThreadPoolExecutor] = None,
    ) -> np.ndarray:
        h = int(hour)
        if h <= 0:
            return np.zeros((AIFS_EPS_MEMBERS, AIFS_NY, AIFS_NX), dtype=np.float32)
        key = (run_id, h)
        with self._mem_lock:
            hit = self._eps_ssrd_cache.get(key)
            if hit is not None:
                self._eps_ssrd_cache.move_to_end(key)
                return hit
        lock = self._get_lock(f"aifs:eps:ssrd:{run_id}:{h}")
        base_mod._acquire_lock_cancellable(lock, cancel_event)
        try:
            with self._mem_lock:
                hit = self._eps_ssrd_cache.get(key)
                if hit is not None:
                    self._eps_ssrd_cache.move_to_end(key)
                    return hit
            stack = self._fetch_eps_var(
                run_id, h, "ssrd", workers=workers, cancel_event=cancel_event, progress_cb=progress_cb, pool=pool
            )
            stack = np.where(np.isfinite(stack) & (stack < 0.0), 0.0, stack).astype(np.float32)
            with self._mem_lock:
                self._eps_ssrd_cache[key] = stack
                self._eps_ssrd_cache.move_to_end(key)
                while len(self._eps_ssrd_cache) > 10:
                    self._eps_ssrd_cache.popitem(last=False)
            return stack
        finally:
            lock.release()

    def _ensure_eps_sun_6h(
        self,
        run_id: str,
        sub_hours: Sequence[int],
        workers: int = AIFS_DOWNLOAD_WORKERS,
        cancel_event: Optional[threading.Event] = None,
        progress_cb: Optional[Callable[[int, int], None]] = None,
        hour_done_cb: Optional[Callable[[int], None]] = None,
        enforce_cache: bool = True,
        return_arrays: bool = True,
    ) -> Dict[int, np.ndarray]:
        req_hours = sorted({int(sh) for sh in sub_hours if int(sh) >= 6 and int(sh) % 6 == 0})
        out: Dict[int, np.ndarray] = {}
        missing: List[int] = []
        run_dir = self._run_dir(run_id)
        for sh in req_hours:
            if not return_arrays and base_mod.eps_cache_exists(run_dir, self._eps_stem("SUN_6H", sh)):
                continue
            mem = self._get_eps_raw_mem(run_id, "sun6h", sh)
            if mem is not None:
                if return_arrays:
                    out[sh] = mem
            else:
                cached = base_mod.load_eps_stack(run_dir, self._eps_stem("SUN_6H", sh))
                if cached is not None:
                    if return_arrays:
                        self._put_eps_raw_mem(run_id, "sun6h", sh, cached)
                        out[sh] = cached
                else:
                    missing.append(sh)

        if not missing:
            return out

        lock = self._get_lock(f"aifs:eps:sun6h:{run_id}")
        base_mod._acquire_lock_cancellable(lock, cancel_event)
        try:
            still_missing: List[int] = []
            for sh in missing:
                mem = self._get_eps_raw_mem(run_id, "sun6h", sh)
                if mem is not None:
                    out[sh] = mem
                else:
                    cached = base_mod.load_eps_stack(run_dir, self._eps_stem("SUN_6H", sh))
                    if cached is not None:
                        self._put_eps_raw_mem(run_id, "sun6h", sh, cached)
                        out[sh] = cached
                    else:
                        still_missing.append(sh)
            if not still_missing:
                return out

            hsurf_aifs, _land_aifs = self._ensure_topo()
            lat2d, lon2d = np.meshgrid(AIFS_LATS, AIFS_LONS, indexing="ij")
            run_dt = base_mod.parse_run_dt(run_id)
            zeros_stack = np.zeros((AIFS_EPS_MEMBERS, AIFS_NY, AIFS_NX), dtype=np.float32)

            solar_cache: Dict[int, Tuple[np.ndarray, np.ndarray]] = {}
            daylight_missing: List[int] = []
            for sh in still_missing:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("Preload abgebrochen")
                astro_h, ghi_cs, max_elev = _compute_solar_clearsky_6h(
                    lat2d, lon2d, hsurf_aifs, run_dt + dt.timedelta(hours=sh)
                )
                if max_elev < 0.5:
                    base_mod.save_eps_stack(run_dir, self._eps_stem("SUN_6H", sh), zeros_stack)
                    self._put_eps_raw_mem(run_id, "sun6h", sh, zeros_stack)
                    out[sh] = zeros_stack
                    if hour_done_cb is not None:
                        hour_done_cb(sh)
                else:
                    solar_cache[sh] = (astro_h, ghi_cs)
                    daylight_missing.append(sh)

            if daylight_missing:
                req_ssrd = sorted({sh for sh in daylight_missing} | {sh - 6 for sh in daylight_missing if sh > 6})
                ssrd_refcount: Dict[int, int] = {}
                for sh in daylight_missing:
                    ssrd_refcount[sh] = ssrd_refcount.get(sh, 0) + 1
                    if sh - 6 > 0:
                        ssrd_refcount[sh - 6] = ssrd_refcount.get(sh - 6, 0) + 1
                total_steps = len(req_ssrd)
                ssrd_map: Dict[int, np.ndarray] = {0: zeros_stack}
                saved_done: set = set()
                for idx_k, k in enumerate(req_ssrd, start=1):
                    if cancel_event is not None and cancel_event.is_set():
                        raise InterruptedError("Preload abgebrochen")

                    def _sub_cb(cur_m: int, tot_m: int, _ik: int = idx_k) -> None:
                        if progress_cb is not None:
                            progress_cb((_ik - 1) * tot_m + cur_m, total_steps * tot_m)

                    ssrd_map[k] = self._get_eps_ssrd(
                        run_id, k, workers=workers, cancel_event=cancel_event, progress_cb=_sub_cb
                    )
                    if k in solar_cache and (k - 6) in ssrd_map:
                        astro_h, ghi_cs = solar_cache[k]
                        sun_6h = _sun_6h_from_ssrd(ssrd_map[k - 6], ssrd_map[k], astro_h[None, :, :], ghi_cs[None, :, :])
                        base_mod.save_eps_stack(run_dir, self._eps_stem("SUN_6H", k), sun_6h)
                        if return_arrays:
                            self._put_eps_raw_mem(run_id, "sun6h", k, sun_6h)
                            out[k] = sun_6h
                        saved_done.add(k)
                        for ref_k in (k - 6, k):
                            if ref_k > 0 and ref_k in ssrd_refcount:
                                ssrd_refcount[ref_k] -= 1
                                if ssrd_refcount[ref_k] <= 0:
                                    ssrd_map.pop(ref_k, None)
                        if hour_done_cb is not None:
                            hour_done_cb(k)

                for sh in daylight_missing:
                    if sh not in saved_done:
                        astro_h, ghi_cs = solar_cache[sh]
                        sun_6h = _sun_6h_from_ssrd(ssrd_map[sh - 6], ssrd_map[sh], astro_h[None, :, :], ghi_cs[None, :, :])
                        base_mod.save_eps_stack(run_dir, self._eps_stem("SUN_6H", sh), sun_6h)
                        if return_arrays:
                            self._put_eps_raw_mem(run_id, "sun6h", sh, sun_6h)
                            out[sh] = sun_6h
                        for ref_k in (sh - 6, sh):
                            if ref_k > 0 and ref_k in ssrd_refcount:
                                ssrd_refcount[ref_k] -= 1
                                if ssrd_refcount[ref_k] <= 0:
                                    ssrd_map.pop(ref_k, None)
                        if hour_done_cb is not None:
                            hour_done_cb(sh)

            if enforce_cache:
                self.enforce_cache_limit(keep_run_id=run_id)
        finally:
            lock.release()
        return out

    def get_eps_grid(
        self,
        run_id: str,
        param: str,
        hour: int,
        workers: int = AIFS_DOWNLOAD_WORKERS,
        cancel_event: Optional[threading.Event] = None,
        progress_cb: Optional[Callable[[int, int], None]] = None,
        pool: Optional[concurrent.futures.ThreadPoolExecutor] = None,
        enforce_cache: bool = True,
    ) -> np.ndarray:
        if param in AIFS_PARAM_CONFIG and not AIFS_PARAM_CONFIG[param].get("eps_supported", True):
            raise ValueError(f"{AIFS_PARAM_CONFIG[param]['label']} ist im AIFS-EPS nicht verfügbar (nur Hauptlauf).")
        h = int(hour)
        if h < 0 or h > AIFS_MAX_HOUR or h % 6 != 0:
            raise ValueError(f"ECMWF AIFS-EPS unterstützt 6h-Schritte von 0 bis {AIFS_MAX_HOUR}h (angefragt: +{h}h).")

        if param in ("tot_prec", "snow_prec") and h == 0:
            return np.zeros((AIFS_EPS_MEMBERS, AIFS_NY, AIFS_NX), dtype=np.float32)

        if param in AIFS_PREC_WINDOWS:
            if h == 0:
                return np.zeros((AIFS_EPS_MEMBERS, AIFS_NY, AIFS_NX), dtype=np.float32)
            prev_h = max(0, h - AIFS_PREC_WINDOWS[param])
            cur = self.get_eps_grid(run_id, "tot_prec", h, workers=workers, cancel_event=cancel_event, progress_cb=progress_cb, pool=pool, enforce_cache=enforce_cache)
            if prev_h == 0:
                return cur
            prev = self.get_eps_grid(run_id, "tot_prec", prev_h, workers=workers, cancel_event=cancel_event, pool=pool, enforce_cache=enforce_cache)
            return np.where(np.isfinite(cur) & np.isfinite(prev), np.maximum(0.0, cur - prev), np.nan).astype(np.float32)

        if param in AIFS_SNOW_WINDOWS:
            if h == 0:
                return np.zeros((AIFS_EPS_MEMBERS, AIFS_NY, AIFS_NX), dtype=np.float32)
            prev_h = max(0, h - AIFS_SNOW_WINDOWS[param])
            cur = self.get_eps_grid(run_id, "snow_prec", h, workers=workers, cancel_event=cancel_event, progress_cb=progress_cb, pool=pool, enforce_cache=enforce_cache)
            if prev_h == 0:
                return cur
            prev = self.get_eps_grid(run_id, "snow_prec", prev_h, workers=workers, cancel_event=cancel_event, pool=pool, enforce_cache=enforce_cache)
            return np.where(np.isfinite(cur) & np.isfinite(prev), np.maximum(0.0, cur - prev), np.nan).astype(np.float32)

        if param in ("tmax24h", "tmin24h"):
            subs = self._temp24h_sub_hours(h)
            arrs = [
                self.get_eps_grid(run_id, "t2m", sh, workers=workers, cancel_event=cancel_event, pool=pool, enforce_cache=enforce_cache)
                for sh in subs
            ]
            stacked = np.stack(arrs, axis=0)  # (K, M, NY, NX)
            return (np.nanmax(stacked, axis=0) if param == "tmax24h" else np.nanmin(stacked, axis=0)).astype(np.float32)

        if param == "gust24h":
            subs = self._temp24h_sub_hours(h)
            arrs = [
                self.get_eps_grid(run_id, "gust", sh, workers=workers, cancel_event=cancel_event, pool=pool, enforce_cache=enforce_cache)
                for sh in subs
            ]
            return np.fmax.reduce(arrs).astype(np.float32)

        if param == "sun6h":
            if h == 0:
                return np.zeros((AIFS_EPS_MEMBERS, AIFS_NY, AIFS_NX), dtype=np.float32)
            return self._ensure_eps_sun_6h(
                run_id, [h], workers=workers, cancel_event=cancel_event, progress_cb=progress_cb, enforce_cache=enforce_cache
            )[h]

        if param in ("sun12h", "sun24h"):
            if h == 0:
                return np.zeros((AIFS_EPS_MEMBERS, AIFS_NY, AIFS_NX), dtype=np.float32)
            win = 12 if param == "sun12h" else 24
            subs = self._sun_6h_sub_hours(h, win)
            blocks = self._ensure_eps_sun_6h(
                run_id, subs, workers=workers, cancel_event=cancel_event, progress_cb=progress_cb, enforce_cache=enforce_cache
            )
            total = np.zeros((AIFS_EPS_MEMBERS, AIFS_NY, AIFS_NX), dtype=np.float32)
            for sh in subs:
                total = total + np.nan_to_num(blocks[sh], nan=0.0)
            return np.round(total, 2).astype(np.float32)

        if param not in AIFS_PARAM_CONFIG:
            raise ValueError(f"Unbekannter AIFS-Parameter: {param}")

        mem = self._get_eps_raw_mem(run_id, param, h)
        if mem is not None:
            return mem

        ck = AIFS_PARAM_CONFIG[param]["cache_key"]
        run_dir = self._run_dir(run_id)
        stem = self._eps_stem(ck, h)
        cached = base_mod.load_eps_stack(run_dir, stem)
        if cached is not None:
            self._put_eps_raw_mem(run_id, param, h, cached)
            return cached

        lock = self._get_lock(f"aifs:eps:{run_id}:{ck}:{h}")
        base_mod._acquire_lock_cancellable(lock, cancel_event)
        try:
            cached = base_mod.load_eps_stack(run_dir, stem)
            if cached is not None:
                self._put_eps_raw_mem(run_id, param, h, cached)
                return cached

            t0 = time.time()
            if param == "t2m":
                raw = self._fetch_eps_var(run_id, h, "2t", workers=workers, cancel_event=cancel_event, progress_cb=progress_cb, pool=pool)
                stack = (raw - np.float32(273.15)).astype(np.float32)
            elif param == "tot_prec":
                raw = self._fetch_eps_var(run_id, h, "tp", workers=workers, cancel_event=cancel_event, progress_cb=progress_cb, pool=pool)
                stack = np.where(np.isfinite(raw) & (raw < 0.0), 0.0, raw).astype(np.float32)
            elif param == "snow_prec":
                raw = self._fetch_eps_var(run_id, h, "sf", workers=workers, cancel_event=cancel_event, progress_cb=progress_cb, pool=pool)
                stack = np.where(np.isfinite(raw) & (raw < 0.0), 0.0, raw).astype(np.float32)
            elif param == "clct":
                raw = self._fetch_eps_var(run_id, h, "tcc", workers=workers, cancel_event=cancel_event, progress_cb=progress_cb, pool=pool)
                stack = np.where(np.isfinite(raw), np.clip(raw, 0.0, 100.0), np.nan).astype(np.float32)
            elif param == "wind10m":
                # 10u & 10v parallel laden (Index zuerst einmalig laden)
                self._get_index_map(run_id, "pf", h, cancel_event=cancel_event)
                done_counts = [0, 0]
                cb_lock = threading.Lock()

                def _mk_cb(slot: int) -> Optional[Callable[[int, int], None]]:
                    if progress_cb is None:
                        return None
                    def _cb(c: int, t: int) -> None:
                        with cb_lock:
                            done_counts[slot] = c
                            progress_cb(sum(done_counts), t * 2)
                    return _cb

                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as vp:
                    fu = vp.submit(self._fetch_eps_var, run_id, h, "10u", "sfc", max(8, workers // 2), cancel_event, _mk_cb(0), pool)
                    fv = vp.submit(self._fetch_eps_var, run_id, h, "10v", "sfc", max(8, workers // 2), cancel_event, _mk_cb(1), pool)
                    u10, v10 = fu.result(), fv.result()
                stack = (np.hypot(u10, v10) * np.float32(3.6)).astype(np.float32)
            elif param == "gust":
                _hsurf, land_mask = self._ensure_topo()
                # 10u, 10v, 100u, 100v parallel über einen gemeinsamen 24-Worker-Pool laden (~2–3× schneller)
                self._get_index_map(run_id, "pf", h, cancel_event=cancel_event)
                done_counts = [0, 0, 0, 0]
                cb_lock = threading.Lock()

                def _mk_gcb(slot: int) -> Optional[Callable[[int, int], None]]:
                    if progress_cb is None:
                        return None
                    def _cb(c: int, t: int) -> None:
                        with cb_lock:
                            done_counts[slot] = c
                            progress_cb(sum(done_counts), t * 4)
                    return _cb

                shared_dl = pool if pool is not None else concurrent.futures.ThreadPoolExecutor(max_workers=24)
                own_dl = pool is None
                try:
                    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as vp:
                        f10u = vp.submit(self._fetch_eps_var, run_id, h, "10u", "sfc", 24, cancel_event, _mk_gcb(0), shared_dl)
                        f10v = vp.submit(self._fetch_eps_var, run_id, h, "10v", "sfc", 24, cancel_event, _mk_gcb(1), shared_dl)
                        f100u = vp.submit(self._fetch_eps_var, run_id, h, "100u", "sfc", 24, cancel_event, _mk_gcb(2), shared_dl)
                        f100v = vp.submit(self._fetch_eps_var, run_id, h, "100v", "sfc", 24, cancel_event, _mk_gcb(3), shared_dl)
                        u10, v10, u100, v100 = f10u.result(), f10v.result(), f100u.result(), f100v.result()
                finally:
                    if own_dl:
                        base_mod._shutdown_pool(shared_dl, cancel_event, bool(cancel_event and cancel_event.is_set()))
                stack, w10_stack = _derive_gust_kmh(u10, v10, u100, v100, land_mask[None, :, :])
                w10_stem = self._eps_stem("WIND_10M", h)
                if not base_mod.eps_cache_exists(run_dir, w10_stem):
                    base_mod.save_eps_stack(run_dir, w10_stem, w10_stack)
                    w10_sum = base_mod.compute_and_save_eps_summary(run_dir, f"wind10m_h{h:03d}", w10_stack)
                    self._put_eps_summary_mem((run_id, "wind10m", h), w10_sum)
                    self._put_eps_raw_mem(run_id, "wind10m", h, w10_stack)
            else:
                raise ValueError(f"Unbekannter AIFS-Parameter: {param}")

            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("Preload abgebrochen")
            base_mod.save_eps_stack(run_dir, stem, stack)
            summary = base_mod.compute_and_save_eps_summary(run_dir, f"{param}_h{h:03d}", stack)
            self._put_eps_summary_mem((run_id, param, h), summary)
            self._put_eps_raw_mem(run_id, param, h, stack)
            if enforce_cache:
                self.enforce_cache_limit(keep_run_id=run_id)
            print(
                f"[AIFS-EPS] {ck} +{h:03d}h ({AIFS_EPS_MEMBERS} Member) geladen in {time.time() - t0:.1f} s",
                flush=True,
            )
            return stack
        finally:
            lock.release()

    # ---------------- Layer & Konturen ----------------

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
    ) -> Tuple[np.ndarray, Dict[str, Any], Optional[float], Optional[List[Tuple[float, float, int, int, int, int]]]]:
        if param not in AIFS_PARAM_CONFIG:
            raise ValueError(f"Unbekannter AIFS-Parameter: {param}")
        if mode not in base_mod.VALID_MODES:
            raise ValueError(f"Unbekannter Modus: {mode}")
        cfg = AIFS_PARAM_CONFIG[param]
        if mode != "det" and not cfg.get("eps_supported", True):
            raise ValueError(f"{cfg['label']} ist im AIFS-EPS nicht verfügbar (nur Hauptlauf).")
        thr = cfg["default_threshold"] if threshold is None else float(threshold)
        op_norm = "le" if op == "le" else "ge"

        if mode == "det":
            field = self.get_det_grid(run_id, param, hour)
        elif mode == "eps_prob":
            eps = self.get_eps_grid(run_id, param, hour)
            valid = np.isfinite(eps)
            denom = np.sum(valid, axis=0)
            hits = np.sum((eps <= thr) if op_norm == "le" else (eps >= thr), axis=0)
            field = np.where(denom > 0, (hits / np.maximum(denom, 1)) * 100.0, np.nan)
        else:
            s_mean, s_p10, s_p50, s_p90 = self._get_eps_summary(run_id, param, hour)
            if mode == "eps_mean":
                field = s_mean.astype(np.float32)
            elif mode == "eps_p50":
                field = s_p50.astype(np.float32)
            elif mode == "eps_p10":
                field = s_p10.astype(np.float32)
            elif mode == "eps_p90":
                field = s_p90.astype(np.float32)
            else:
                field = s_p90.astype(np.float32) - s_p10.astype(np.float32)

        legend, eff_cutoff, bins = _build_legend_and_bins(
            param=param,
            mode=mode,
            threshold=thr,
            op=op_norm,
            vmin=vmin,
            vmax=vmax,
            cutoff=cutoff,
            palette=palette,
            step=step,
        )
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
    ) -> Tuple[bytes, Dict[str, Any]]:
        fx0, fy0, fx1, fy1, is_full = eu_mod.eu_parse_bbox_fractions(bbox)
        rw, rh = eu_mod.eu_compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if is_full else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        okey = (
            "std", run_id, param, int(hour), mode,
            None if threshold is None else round(float(threshold), 3),
            op,
            None if vmin is None else round(float(vmin), 3),
            None if vmax is None else round(float(vmax), 3),
            None if cutoff is None else round(float(cutoff), 3),
            palette,
            None if step is None else round(float(step), 3),
            bbox_key, rw, rh,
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
        )
        if bins is not None:
            clamp_low = (
                legend.get("palette", "default") != "prec_meteo"
                and mode != "eps_prob"
                and param not in ("gust", "gust24h", "wind10m", "sun12h", "sun24h")
            )
            field_hi = base_mod.resample_field_bbox(field, fx0, fy0, fx1, fy1, rw, rh)
            rgba_hi = base_mod.apply_discrete_bins_rgba(
                field_hi,
                bins,
                cutoff=eff_cutoff,
                clamp_low=clamp_low,
            )
            img = Image.fromarray(rgba_hi, mode="RGBA")
        else:
            rgba = base_mod.apply_colormap_rgba(field, legend["stops"], cutoff=eff_cutoff)
            img = base_mod.resample_rgba_bbox(rgba, fx0, fy0, fx1, fy1, rw, rh)

        buf = io.BytesIO()
        img.save(buf, format="PNG", compress_level=1)
        out = (buf.getvalue(), legend)
        with self._mem_lock:
            self._overlay_png_cache[okey] = out
            self._overlay_png_cache.move_to_end(okey)
            while len(self._overlay_png_cache) > 160:
                self._overlay_png_cache.popitem(last=False)
        return out

    def render_contours_png(
        self,
        run_id: str,
        param: str,
        hour: int,
        mode: str,
        bbox: Optional[Tuple[float, float, float, float]] = None,
        out_w: int = 1000,
        scale: float = 1.0,
    ) -> bytes:
        if param not in ("t2m", "tmax24h", "tmin24h", "tot_prec", "prec6h", "prec12h", "prec24h", "prec48h", "gust", "gust24h", "wind10m", "sun12h", "sun24h") or mode in ("eps_prob", "eps_spread"):
            return base_mod._EMPTY_PNG_1X1

        sc = max(0.5, min(2.5, float(scale)))
        fx0, fy0, fx1, fy1, is_full = eu_mod.eu_parse_bbox_fractions(bbox)
        rw, rh = eu_mod.eu_compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if is_full else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        ckey = (run_id, param, int(hour), mode, bbox_key, rw, rh, round(sc, 2))
        with self._mem_lock:
            hit = self._contour_png_cache.get(ckey)
            if hit is not None:
                self._contour_png_cache.move_to_end(ckey)
                return hit

        field, _legend, _cutoff, _bins = self.compute_layer(run_id, param, hour, mode)
        png_out = base_mod.render_scalar_contours_from_field(self._mpl_lock, field, param, fx0, fy0, fx1, fy1, rw, rh, sigma=0.85, scale=sc)
        with self._mem_lock:
            self._contour_png_cache[ckey] = png_out
            self._contour_png_cache.move_to_end(ckey)
            while len(self._contour_png_cache) > 256:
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
        align_start_h: int = 0,
    ) -> np.ndarray:
        use_align = align_start_h > 0 and param in ("tot_prec", "snow_prec")
        if mode == "det":
            if use_align:
                cur = self.get_det_grid(run_id, param, hour)
                base = self.get_det_grid(run_id, param, align_start_h)
                return np.where(np.isfinite(cur) & np.isfinite(base), np.maximum(0.0, cur - base), np.nan).astype(np.float32)
            return self.get_det_grid(run_id, param, hour)

        if use_align:
            cur = self.get_eps_grid(run_id, param, hour)
            base = self.get_eps_grid(run_id, param, align_start_h)
            stack = np.where(np.isfinite(cur) & np.isfinite(base), np.maximum(0.0, cur - base), np.nan).astype(np.float32)
            if mode == "eps_prob":
                valid = np.isfinite(stack)
                denom = np.sum(valid, axis=0)
                hits = np.sum((stack <= threshold) if op_norm == "le" else (stack >= threshold), axis=0)
                return np.where(denom > 0, (hits / np.maximum(denom, 1)) * 100.0, np.nan).astype(np.float32)
            s_mean, s_p10, s_p50, s_p90 = base_mod.fast_nan_stats(stack)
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
            eps = self.get_eps_grid(run_id, param, hour)
            valid = np.isfinite(eps)
            denom = np.sum(valid, axis=0)
            hits = np.sum((eps <= threshold) if op_norm == "le" else (eps >= threshold), axis=0)
            return np.where(denom > 0, (hits / np.maximum(denom, 1)) * 100.0, np.nan).astype(np.float32)
        s_mean, s_p10, s_p50, s_p90 = self._get_eps_summary(run_id, param, hour)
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
    ) -> Tuple[np.ndarray, Dict[str, Any], float]:
        if param not in AIFS_PARAM_CONFIG:
            raise ValueError(f"Unbekannter AIFS-Parameter: {param}")
        if mode not in base_mod.VALID_MODES:
            raise ValueError(f"Unbekannter Modus: {mode}")
        cfg = AIFS_PARAM_CONFIG[param]
        if mode != "det" and not cfg.get("eps_supported", True):
            raise ValueError(f"{cfg['label']} ist im AIFS-EPS nicht verfügbar (nur Hauptlauf).")
        ref_hour, delta_h = base_mod.compute_ref_hour(run_id, ref_run_id, hour, AIFS_MAX_HOUR)
        if ref_hour is None or (param in ("sun12h", "sun24h") and ref_hour <= 0):
            raise ValueError(
                f"Zielzeitpunkt +{hour}h liegt im Vergleichslauf {base_mod.format_run_short(ref_run_id)} außerhalb des 0–{AIFS_MAX_HOUR}h-Horizonts."
            )
        if ref_hour % 6 != 0:
            raise ValueError(
                f"Zielzeitpunkt +{hour}h entspricht +{ref_hour}h im Vergleichslauf (AIFS liegt in 6h-Schritten vor)."
            )
        thr = cfg["default_threshold"] if threshold is None else float(threshold)
        op_norm = "le" if op == "le" else "ge"
        align_b = delta_h if (delta_h > 0 and param in ("tot_prec", "snow_prec") and delta_h <= ref_hour and delta_h % 6 == 0) else 0
        align_a = (-delta_h) if (delta_h < 0 and param in ("tot_prec", "snow_prec") and (-delta_h) <= hour and (-delta_h) % 6 == 0) else 0
        field_a = self._get_aligned_field(run_id, param, hour, mode, thr, op_norm, align_start_h=align_a)
        field_b = self._get_aligned_field(ref_run_id, param, ref_hour, mode, thr, op_norm, align_start_h=align_b)
        diff = np.where(np.isfinite(field_a) & np.isfinite(field_b), field_a - field_b, np.nan).astype(np.float32)

        legend, eff_cut, _stops = base_mod.build_diff_legend_payload(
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
            aligned_from_base=(align_a > 0 or align_b > 0),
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
    ) -> Tuple[bytes, Dict[str, Any]]:
        fx0, fy0, fx1, fy1, is_full = eu_mod.eu_parse_bbox_fractions(bbox)
        rw, rh = eu_mod.eu_compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if is_full else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        okey = (
            "diff", run_id, ref_run_id, param, int(hour), mode,
            None if threshold is None else round(float(threshold), 3),
            op,
            None if vmin is None else round(float(vmin), 3),
            None if vmax is None else round(float(vmax), 3),
            None if cutoff is None else round(float(cutoff), 3),
            palette, bbox_key, rw, rh,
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
        )
        rgba = base_mod.apply_colormap_rgba(diff, legend["stops"], cutoff=eff_cut, symmetric_cutoff=True)
        img_tmp = base_mod.resample_rgba_bbox(rgba, fx0, fy0, fx1, fy1, rw, rh)
        buf = io.BytesIO()
        img_tmp.save(buf, format="PNG", compress_level=1)
        out = (buf.getvalue(), legend)
        with self._mem_lock:
            self._overlay_png_cache[okey] = out
            self._overlay_png_cache.move_to_end(okey)
            while len(self._overlay_png_cache) > 160:
                self._overlay_png_cache.popitem(last=False)
        return out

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
        scale: float = 1.0,
    ) -> bytes:
        sc = max(0.5, min(2.5, float(scale)))
        fx0, fy0, fx1, fy1, is_full = eu_mod.eu_parse_bbox_fractions(bbox)
        rw, rh = eu_mod.eu_compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if is_full else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        thr_key = round(float(threshold), 3) if (mode == "eps_prob" and threshold is not None) else None
        ckey = ("diff", run_id, ref_run_id, param, int(hour), mode, thr_key, op if mode == "eps_prob" else "", bbox_key, rw, rh, round(sc, 2))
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
        )
        valid = np.isfinite(diff)
        if not np.any(valid):
            return base_mod._EMPTY_PNG_1X1

        sigma = 0.85
        if np.all(valid):
            sm = gaussian_filter(diff.astype(np.float32, copy=False), sigma=sigma)
        else:
            w = gaussian_filter(valid.astype(np.float32), sigma=sigma)
            filled = np.where(valid, diff, 0.0).astype(np.float32)
            sm = np.where(w > 0.5, gaussian_filter(filled, sigma=sigma) / np.maximum(w, 1e-6), np.nan)
        fmin, fmax = float(np.nanmin(sm)), float(np.nanmax(sm))
        neg_lv, pos_lv = base_mod.diff_contour_levels(param, mode, float(legend["vmax"]))
        act_neg = [lv for lv in neg_lv if fmin < lv < fmax]
        act_pos = [lv for lv in pos_lv if fmin < lv < fmax]
        if not act_neg and not act_pos:
            return base_mod._EMPTY_PNG_1X1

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
                csn = ax.contour(sm, levels=act_neg, colors="#1e3a8a", linewidths=1.1 * sc, linestyles="dashed", alpha=0.88)
                for txt in ax.clabel(csn, inline=True, inline_spacing=4, fmt="%+g", fontsize=8.4 * sc, colors="#1e3a8a"):
                    txt.set_path_effects([pe.withStroke(linewidth=2.3 * sc, foreground="white", alpha=0.92)])
            if act_pos:
                csp = ax.contour(sm, levels=act_pos, colors="#991b1b", linewidths=1.15 * sc, alpha=0.9)
                for txt in ax.clabel(csp, inline=True, inline_spacing=4, fmt="%+g", fontsize=8.4 * sc, colors="#991b1b"):
                    txt.set_path_effects([pe.withStroke(linewidth=2.3 * sc, foreground="white", alpha=0.92)])
            png_out = base_mod.encode_mpl_canvas_png(canvas)

        with self._mem_lock:
            self._contour_png_cache[ckey] = png_out
            self._contour_png_cache.move_to_end(ckey)
            while len(self._contour_png_cache) > 256:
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
    ) -> Tuple[np.ndarray, Dict[str, Any], Optional[float], Optional[List[Tuple[float, float, int, int, int, int]]]]:
        """Berechnet das laufübergreifende Mittel über `run_id` und `ref_run_ids` (Det oder EPS-Statistik)."""
        if param not in AIFS_PARAM_CONFIG:
            raise ValueError(f"Unbekannter AIFS-Parameter: {param}")
        if mode not in base_mod.VALID_MODES:
            raise ValueError(f"Unbekannter Modus: {mode}")
        cfg = AIFS_PARAM_CONFIG[param]
        if mode != "det" and not cfg.get("eps_supported", True):
            raise ValueError(f"{cfg['label']} ist im AIFS-EPS nicht verfügbar (nur Hauptlauf).")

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
            rh, _dh = base_mod.compute_ref_hour(run_id, rid, hour, AIFS_MAX_HOUR)
            if rh is None or (rh % 6 != 0) or (param in ("sun12h", "sun24h") and rh <= 0):
                skipped_runs.append(rid)
                continue
            valid_entries.append((rid, rh, base_mod.parse_run_dt(rid)))

        if not valid_entries:
            raise ValueError(f"Keiner der gewählten AIFS-Läufe deckt den Zielzeitpunkt +{hour}h ab.")

        need_align = param in ("tot_prec", "snow_prec") and len(valid_entries) > 1
        common_start_dt = max(e[2] for e in valid_entries)
        newest_rid = max(valid_entries, key=lambda e: e[2])[0]
        aligned_any = False

        fields: List[np.ndarray] = []
        used_runs: List[str] = []
        for rid, rh, r_dt in valid_entries:
            align_h = 0
            if need_align:
                cand = int(round((common_start_dt - r_dt).total_seconds() / 3600.0))
                if 0 < cand <= rh and cand % 6 == 0:
                    align_h = cand
                    aligned_any = True
            f = self._get_aligned_field(rid, param, rh, mode, thr, op_norm, align_start_h=align_h)
            fields.append(f)
            used_runs.append(rid)

        mean_field = base_mod.compute_nanmean_fields(fields)
        legend, eff_cutoff, bins = _build_legend_and_bins(
            param=param,
            mode=mode,
            threshold=thr,
            op=op_norm,
            vmin=vmin,
            vmax=vmax,
            cutoff=cutoff,
            palette=palette,
            step=step,
        )
        base_mod.annotate_mean_legend(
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
    ) -> Tuple[bytes, Dict[str, Any]]:
        fx0, fy0, fx1, fy1, is_full = eu_mod.eu_parse_bbox_fractions(bbox)
        rw, rh = eu_mod.eu_compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if is_full else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        runs_key = tuple(list(dict.fromkeys([run_id] + [str(r).strip() for r in ref_run_ids if str(r or "").strip()]))[:5])
        okey = (
            "mean", runs_key, param, int(hour), mode,
            None if threshold is None else round(float(threshold), 3),
            op,
            None if vmin is None else round(float(vmin), 3),
            None if vmax is None else round(float(vmax), 3),
            None if cutoff is None else round(float(cutoff), 3),
            palette,
            None if step is None else round(float(step), 3),
            bbox_key, rw, rh,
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
        )
        if bins is not None:
            clamp_low = (
                legend.get("palette", "default") != "prec_meteo"
                and mode != "eps_prob"
                and param not in ("gust", "gust24h", "wind10m", "sun12h", "sun24h")
            )
            field_hi = base_mod.resample_field_bbox(field, fx0, fy0, fx1, fy1, rw, rh)
            rgba_hi = base_mod.apply_discrete_bins_rgba(
                field_hi,
                bins,
                cutoff=eff_cutoff,
                clamp_low=clamp_low,
            )
            img = Image.fromarray(rgba_hi, mode="RGBA")
        else:
            rgba = base_mod.apply_colormap_rgba(field, legend["stops"], cutoff=eff_cutoff)
            img = base_mod.resample_rgba_bbox(rgba, fx0, fy0, fx1, fy1, rw, rh)

        buf = io.BytesIO()
        img.save(buf, format="PNG", compress_level=1)
        out = (buf.getvalue(), legend)
        with self._mem_lock:
            self._overlay_png_cache[okey] = out
            self._overlay_png_cache.move_to_end(okey)
            while len(self._overlay_png_cache) > 160:
                self._overlay_png_cache.popitem(last=False)
        return out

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
        scale: float = 1.0,
    ) -> bytes:
        if param not in ("t2m", "tmax24h", "tmin24h", "tot_prec", "prec6h", "prec12h", "prec24h", "prec48h", "gust", "gust24h", "wind10m", "sun12h", "sun24h") or mode in ("eps_prob", "eps_spread"):
            return base_mod._EMPTY_PNG_1X1
        sc = max(0.5, min(2.5, float(scale)))
        fx0, fy0, fx1, fy1, is_full = eu_mod.eu_parse_bbox_fractions(bbox)
        rw, rh = eu_mod.eu_compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if is_full else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        runs_key = tuple(list(dict.fromkeys([run_id] + [str(r).strip() for r in ref_run_ids if str(r or "").strip()]))[:5])
        ckey = ("mean", runs_key, param, int(hour), mode, bbox_key, rw, rh, round(sc, 2))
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
        )
        png_out = base_mod.render_scalar_contours_from_field(self._mpl_lock, field, param, fx0, fy0, fx1, fy1, rw, rh, sigma=0.85, scale=sc)
        with self._mem_lock:
            self._contour_png_cache[ckey] = png_out
            self._contour_png_cache.move_to_end(ckey)
            while len(self._contour_png_cache) > 256:
                self._contour_png_cache.popitem(last=False)
        return png_out

    # ---------------- Kombi-Lauf (Lagged Super-Ensemble) ----------------

    def _get_aligned_det(self, run_id: str, param: str, hour: int, align_start_h: int = 0) -> np.ndarray:
        if align_start_h > 0 and param in ("tot_prec", "snow_prec"):
            cur = self.get_det_grid(run_id, param, hour)
            if hour == align_start_h:
                return np.where(np.isfinite(cur), 0.0, np.nan).astype(np.float32)
            base = self.get_det_grid(run_id, param, align_start_h)
            return np.where(np.isfinite(cur) & np.isfinite(base), np.maximum(0.0, cur - base), np.nan).astype(np.float32)
        return self.get_det_grid(run_id, param, hour)

    def _get_aligned_eps_stack(self, run_id: str, param: str, hour: int, align_start_h: int = 0) -> np.ndarray:
        if align_start_h > 0 and param in ("tot_prec", "snow_prec"):
            cur = self.get_eps_grid(run_id, param, hour)
            if hour == align_start_h:
                return np.where(np.isfinite(cur), 0.0, np.nan).astype(np.float32)
            base = self.get_eps_grid(run_id, param, align_start_h)
            return np.where(np.isfinite(cur) & np.isfinite(base), np.maximum(0.0, cur - base), np.nan).astype(np.float32)
        return self.get_eps_grid(run_id, param, hour)

    def get_merged_eps_stack(
        self,
        run_id: str,
        merge_run_ids: Sequence[str],
        param: str,
        hour: int,
    ) -> Tuple[np.ndarray, Dict[str, Any]]:
        all_runs, common_start_dt, ov_min_h, ov_max_h = base_mod.compute_merge_overlap(
            run_id, merge_run_ids, lambda _r: AIFS_MAX_HOUR
        )
        if ov_max_h < ov_min_h:
            raise ValueError("Die gewählten AIFS-Läufe haben keinen gemeinsamen Überlappungszeitraum.")
        if int(hour) < ov_min_h or int(hour) > ov_max_h:
            raise ValueError(f"Zielzeitpunkt +{hour}h liegt außerhalb des gemeinsamen Zeitfensters (+{ov_min_h}..+{ov_max_h}h).")
        need_align = param in ("tot_prec", "snow_prec") and len(all_runs) > 1
        newest_rid = max(all_runs, key=lambda r: base_mod.parse_run_dt(r))
        aligned_any = False
        stacks: List[np.ndarray] = []
        for rid in all_runs:
            rh, _dh = base_mod.compute_ref_hour(run_id, rid, hour, AIFS_MAX_HOUR)
            if rh is None or rh % 6 != 0 or (param in ("sun12h", "sun24h") and rh <= 0):
                raise ValueError(f"Zielzeitpunkt +{hour}h ist im AIFS-Lauf {base_mod.format_run_short(rid)} nicht verfügbar.")
            align_h = 0
            if need_align:
                cand = int(round((common_start_dt - base_mod.parse_run_dt(rid)).total_seconds() / 3600.0))
                if 0 < cand <= rh and cand % 6 == 0:
                    align_h = cand
                    aligned_any = True
            stacks.append(self._get_aligned_eps_stack(rid, param, rh, align_start_h=align_h))
        pooled = np.concatenate(stacks, axis=0)
        return pooled, {
            "used_runs": all_runs,
            "det_count": len(all_runs),
            "eps_member_count": int(pooled.shape[0]),
            "overlap_min_h": ov_min_h,
            "overlap_max_h": ov_max_h,
            "aligned_from": newest_rid if aligned_any else None,
        }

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
    ) -> Tuple[np.ndarray, Dict[str, Any], Optional[float], Optional[List[Tuple[float, float, int, int, int, int]]]]:
        if param not in AIFS_PARAM_CONFIG:
            raise ValueError(f"Unbekannter AIFS-Parameter: {param}")
        if mode not in base_mod.VALID_MODES:
            raise ValueError(f"Unbekannter Modus: {mode}")
        cfg = AIFS_PARAM_CONFIG[param]
        if mode != "det" and not cfg.get("eps_supported", True):
            raise ValueError(f"{cfg['label']} ist im AIFS-EPS nicht verfügbar (nur Hauptlauf).")
        all_runs, common_start_dt, ov_min_h, ov_max_h = base_mod.compute_merge_overlap(
            run_id, merge_run_ids, lambda _r: AIFS_MAX_HOUR
        )
        if ov_max_h < ov_min_h:
            raise ValueError("Die gewählten AIFS-Läufe haben keinen gemeinsamen Überlappungszeitraum.")
        if int(hour) < ov_min_h or int(hour) > ov_max_h:
            raise ValueError(f"Zielzeitpunkt +{hour}h liegt außerhalb des gemeinsamen Zeitfensters (+{ov_min_h}..+{ov_max_h}h).")

        thr = cfg["default_threshold"] if threshold is None else float(threshold)
        op_norm = "le" if op == "le" else "ge"
        need_align = param in ("tot_prec", "snow_prec") and len(all_runs) > 1
        newest_rid = max(all_runs, key=lambda r: base_mod.parse_run_dt(r))
        aligned_from: Optional[str] = None
        eps_member_count = 0

        if mode == "det":
            det_grids: List[np.ndarray] = []
            for rid in all_runs:
                rh, _dh = base_mod.compute_ref_hour(run_id, rid, hour, AIFS_MAX_HOUR)
                if rh is None or rh % 6 != 0 or (param in ("sun12h", "sun24h") and rh <= 0):
                    raise ValueError(f"Zielzeitpunkt +{hour}h ist im AIFS-Lauf {base_mod.format_run_short(rid)} nicht verfügbar.")
                align_h = 0
                if need_align:
                    cand = int(round((common_start_dt - base_mod.parse_run_dt(rid)).total_seconds() / 3600.0))
                    if 0 < cand <= rh and cand % 6 == 0:
                        align_h = cand
                        aligned_from = newest_rid
                det_grids.append(self._get_aligned_det(rid, param, rh, align_start_h=align_h))
            field = base_mod.compute_nanmean_fields(det_grids)
        else:
            pooled, m_meta = self.get_merged_eps_stack(run_id, merge_run_ids, param, hour)
            eps_member_count = m_meta["eps_member_count"]
            aligned_from = m_meta["aligned_from"]
            if mode == "eps_prob":
                valid = np.isfinite(pooled)
                denom = np.sum(valid, axis=0)
                hits = np.sum((pooled <= thr) if op_norm == "le" else (pooled >= thr), axis=0)
                field = np.where(denom > 0, (hits / np.maximum(denom, 1)) * 100.0, np.nan).astype(np.float32)
            else:
                s_mean, s_p10, s_p50, s_p90 = base_mod.fast_nan_stats(pooled)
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

        legend, eff_cutoff, bins = _build_legend_and_bins(
            param=param, mode=mode, threshold=thr, op=op_norm, vmin=vmin, vmax=vmax, cutoff=cutoff, palette=palette, step=step
        )
        base_mod.annotate_merged_legend(
            legend=legend, label=cfg["label"], unit=cfg["unit"], mode=mode, threshold=thr, op=op_norm,
            used_runs=all_runs, det_count=len(all_runs), eps_member_count=eps_member_count,
            overlap_min_h=ov_min_h, overlap_max_h=ov_max_h, aligned_from_run=aligned_from,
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
    ) -> Tuple[bytes, Dict[str, Any]]:
        fx0, fy0, fx1, fy1, is_full = eu_mod.eu_parse_bbox_fractions(bbox)
        rw, rh = eu_mod.eu_compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if is_full else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        runs_key = tuple(list(dict.fromkeys([run_id] + [str(r).strip() for r in merge_run_ids if str(r or "").strip()]))[:5])
        okey = (
            "merge", runs_key, param, int(hour), mode,
            None if threshold is None else round(float(threshold), 3),
            op,
            None if vmin is None else round(float(vmin), 3),
            None if vmax is None else round(float(vmax), 3),
            None if cutoff is None else round(float(cutoff), 3),
            palette,
            None if step is None else round(float(step), 3),
            bbox_key, rw, rh,
        )
        with self._mem_lock:
            hit = self._overlay_png_cache.get(okey)
            if hit is not None:
                self._overlay_png_cache.move_to_end(okey)
                return hit

        field, legend, eff_cutoff, bins = self.compute_merged_layer(
            run_id=run_id, merge_run_ids=merge_run_ids, param=param, hour=hour, mode=mode,
            threshold=threshold, op=op, vmin=vmin, vmax=vmax, cutoff=cutoff, palette=palette, step=step,
        )
        if bins is not None:
            clamp_low = (
                legend.get("palette", "default") != "prec_meteo"
                and mode != "eps_prob"
                and param not in ("gust", "gust24h", "wind10m", "sun12h", "sun24h")
            )
            field_hi = base_mod.resample_field_bbox(field, fx0, fy0, fx1, fy1, rw, rh)
            rgba_hi = base_mod.apply_discrete_bins_rgba(field_hi, bins, cutoff=eff_cutoff, clamp_low=clamp_low)
        else:
            rgba = base_mod.apply_colormap_rgba(field, legend["stops"], cutoff=eff_cutoff)
            img_tmp = base_mod.resample_rgba_bbox(rgba, fx0, fy0, fx1, fy1, rw, rh)
            rgba_hi = np.asarray(img_tmp, dtype=np.uint8).copy()

        img = Image.fromarray(rgba_hi, mode="RGBA")
        buf = io.BytesIO()
        img.save(buf, format="PNG", compress_level=1)
        out = (buf.getvalue(), legend)
        with self._mem_lock:
            self._overlay_png_cache[okey] = out
            self._overlay_png_cache.move_to_end(okey)
            while len(self._overlay_png_cache) > 160:
                self._overlay_png_cache.popitem(last=False)
        return out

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
        scale: float = 1.0,
    ) -> bytes:
        if param not in ("t2m", "tmax24h", "tmin24h", "tot_prec", "prec6h", "prec12h", "prec24h", "prec48h", "gust", "gust24h", "wind10m", "sun12h", "sun24h") or mode in ("eps_prob", "eps_spread"):
            return base_mod._EMPTY_PNG_1X1
        sc = max(0.5, min(2.5, float(scale)))
        fx0, fy0, fx1, fy1, is_full = eu_mod.eu_parse_bbox_fractions(bbox)
        rw, rh = eu_mod.eu_compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if is_full else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        runs_key = tuple(list(dict.fromkeys([run_id] + [str(r).strip() for r in merge_run_ids if str(r or "").strip()]))[:5])
        ckey = ("merge", runs_key, param, int(hour), mode, bbox_key, rw, rh, round(sc, 2))
        with self._mem_lock:
            hit = self._contour_png_cache.get(ckey)
            if hit is not None:
                self._contour_png_cache.move_to_end(ckey)
                return hit

        field, _leg, _cut, _bins = self.compute_merged_layer(
            run_id=run_id, merge_run_ids=merge_run_ids, param=param, hour=hour, mode=mode, threshold=threshold, op=op,
        )
        png_out = base_mod.render_scalar_contours_from_field(self._mpl_lock, field, param, fx0, fy0, fx1, fy1, rw, rh, sigma=0.85, scale=sc)
        with self._mem_lock:
            self._contour_png_cache[ckey] = png_out
            self._contour_png_cache.move_to_end(ckey)
            while len(self._contour_png_cache) > 256:
                self._contour_png_cache.popitem(last=False)
        return png_out

    # ---------------- Metadaten & Punkt-Abfrage ----------------

    def get_cache_summary(self, run_id: str) -> Dict[str, Dict[str, List[int]]]:
        summary: Dict[str, Dict[str, List[int]]] = {}
        files_set = self._list_run_files(run_id)
        u00 = base_mod.utc00_hours_for_run(run_id, AIFS_MAX_HOUR)
        for p in AIFS_PARAM_CONFIG:
            is_24h = p in base_mod.PARAMS_24H
            hrs = u00 if is_24h else AIFS_HOURS
            det_h = [h for h in hrs if self.is_det_cached(run_id, p, h, files_set=files_set)]
            eps_h = (
                [h for h in hrs if self.is_eps_cached(run_id, p, h, files_set=files_set)]
                if AIFS_PARAM_CONFIG[p].get("eps_supported", True)
                else []
            )
            summary[p] = {"det": det_h, "eps": eps_h}
        return summary

    def get_meta(self, force_run_refresh: bool = False, run_id: Optional[str] = None) -> Dict[str, Any]:
        avail = self.list_complete_runs(force=force_run_refresh, limit=AIFS_MAX_AVAILABLE_RUNS)
        selected_run = run_id if (run_id and run_id in avail) else avail[0]
        self._ensure_topo()
        run_dt = base_mod.parse_run_dt(selected_run)
        hours_meta = []
        for h in AIFS_HOURS:
            vdt = run_dt + dt.timedelta(hours=h)
            hours_meta.append(
                {
                    "hour": h,
                    "eps_step": True,
                    "time_utc": vdt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "time_local": base_mod.format_local_dt(vdt, short=False),
                    "time_short": base_mod.format_local_dt(vdt, short=True),
                }
            )
        available_runs = []
        for i, r in enumerate(avail):
            dt_r = base_mod.parse_run_dt(r)
            available_runs.append(
                {
                    "run_id": r,
                    "label": f"{dt_r.strftime('%d.%m. %H')}Z" + (" (aktuell)" if i == 0 else ""),
                    "run_local": base_mod.format_local_dt(dt_r, short=False),
                    "is_latest": (i == 0),
                }
            )
        return {
            "run_id": selected_run,
            "run_local": base_mod.format_local_dt(run_dt, short=False),
            "available_runs": available_runs,
            "bounds": {
                "lat_min": EU_LAT_MIN,
                "lat_max": EU_LAT_MAX,
                "lon_min": EU_LON_MIN,
                "lon_max": EU_LON_MAX,
            },
            "grid": {
                "det_ny": AIFS_NY,
                "det_nx": AIFS_NX,
                "eps_ny": AIFS_NY,
                "eps_nx": AIFS_NX,
                "aspect_ratio": round(EU_ASPECT_RATIO, 5),
            },
            "eps_members": AIFS_EPS_MEMBERS,
            "max_hour": AIFS_MAX_HOUR,
            "hours": hours_meta,
            "utc00_hours": base_mod.utc00_hours_for_run(selected_run, AIFS_MAX_HOUR),
            "params_24h": [p for p in AIFS_PARAM_CONFIG if p in base_mod.PARAMS_24H],
            "params": AIFS_PARAM_CONFIG,
            "palettes": [{"id": k, "label": v["label"]} for k, v in base_mod.CUSTOM_PALETTES.items()],
            "cities": eu_mod.EUROPE_CITIES,
            "extra_cities": base_mod.EXTRA_CITIES,
            "cached": self.get_cache_summary(selected_run),
            "cache_mb": self.get_cache_mb(),
            "max_cache_mb": MAX_CACHE_MB,
            "preload": self._get_status_snapshot(),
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
        include_members: bool = False,
        include_prob_ts: bool = False,
        skip_ts: bool = False,
    ) -> Dict[str, Any]:
        if param not in AIFS_PARAM_CONFIG:
            raise ValueError(f"Unbekannter AIFS-Parameter: {param}")
        cfg = AIFS_PARAM_CONFIG[param]
        thr = cfg["default_threshold"] if threshold is None else float(threshold)
        op_norm = "le" if op == "le" else "ge"
        decs = int(cfg.get("decimals", 1))

        r = int(np.clip(round((EU_LAT_MAX - lat) / AIFS_DLAT), 0, AIFS_NY - 1))
        c = int(np.clip(round((lon - EU_LON_MIN) / AIFS_DLON), 0, AIFS_NX - 1))
        snap_lat = float(AIFS_LATS[r])
        snap_lon = float(AIFS_LONS[c])
        hsurf_val, is_land = self._lookup_point_topo(snap_lat, snap_lon)

        nearest_city = None
        min_d2 = 1e9
        cos_lat = math.cos(math.radians(snap_lat))
        for city in eu_mod.EUROPE_CITIES:
            dlat = city["lat"] - snap_lat
            dlon = (city["lon"] - snap_lon) * cos_lat
            d2 = dlat * dlat + dlon * dlon
            if d2 < min_d2:
                min_d2 = d2
                nearest_city = (city["name"], math.sqrt(d2) * 111.32)

        def _fmt(v: Any, nd: int = 2) -> Optional[float]:
            if v is None:
                return None
            fv = float(v)
            return round(fv, nd) if math.isfinite(fv) else None

        files_set = self._list_run_files(run_id)
        det_cached_now = self.is_det_cached(run_id, param, hour, files_set=files_set)
        det_val = _fmt(self.get_det_grid(run_id, param, hour)[r, c], nd=1 if decs == 0 else 2) if det_cached_now else None

        eps_avail = self.is_eps_cached(run_id, param, hour, files_set=files_set)
        eps_members: List[Optional[float]] = []
        eps_stats: Dict[str, Optional[float]] = {
            "mean": None, "p50": None, "p10": None, "p90": None,
            "min": None, "max": None, "spread": None, "prob": None,
        }
        if eps_avail:
            vec = self.get_eps_grid(run_id, param, hour)[:, r, c].astype(np.float64)
            eps_members = [_fmt(x) for x in vec]
            valid = vec[np.isfinite(vec)]
            if valid.size:
                p10, p50, p90 = np.percentile(valid, [10, 50, 90])
                hits = np.sum((valid <= thr) if op_norm == "le" else (valid >= thr))
                eps_stats = {
                    "mean": _fmt(np.mean(valid)),
                    "p50": _fmt(p50),
                    "p10": _fmt(p10),
                    "p90": _fmt(p90),
                    "min": _fmt(np.min(valid)),
                    "max": _fmt(np.max(valid)),
                    "spread": _fmt(p90 - p10),
                    "prob": round(float(hits / valid.size * 100.0), 1),
                }

        timeseries: Optional[List[Dict[str, Any]]] = None
        if not skip_ts:
            run_dt = base_mod.parse_run_dt(run_id)
            ts_hours = base_mod.utc00_hours_for_run(run_id, AIFS_MAX_HOUR) if param in base_mod.PARAMS_24H else AIFS_HOURS
            timeseries = []
            for h in ts_hours:
                vdt = run_dt + dt.timedelta(hours=h)
                det_c = self.is_det_cached(run_id, param, h, files_set=files_set)
                d_pt = _fmt(self.get_det_grid(run_id, param, h)[r, c], nd=1 if decs == 0 else 2) if det_c else None
                e_mean = e_p10 = e_p50 = e_p90 = e_prob = None
                e_members: Optional[List[Optional[float]]] = None
                if self.is_eps_cached(run_id, param, h, files_set=files_set):
                    s_mean, s_p10, s_p50, s_p90 = self._get_eps_summary(run_id, param, h)
                    e_mean = _fmt(s_mean[r, c])
                    e_p10 = _fmt(s_p10[r, c])
                    e_p50 = _fmt(s_p50[r, c])
                    e_p90 = _fmt(s_p90[r, c])
                    if include_members or include_prob_ts:
                        vec_h = self.get_eps_grid(run_id, param, h)[:, r, c].astype(np.float64)
                        if include_members:
                            e_members = [_fmt(x) for x in vec_h]
                        if include_prob_ts:
                            valid_h = vec_h[np.isfinite(vec_h)]
                            if valid_h.size:
                                hits_h = np.sum((valid_h <= thr) if op_norm == "le" else (valid_h >= thr))
                                e_prob = round(float(hits_h / valid_h.size * 100.0), 1)
                item: Dict[str, Any] = {
                    "hour": h,
                    "time_local": base_mod.format_local_dt(vdt, short=False),
                    "time_short": base_mod.format_local_dt(vdt, short=True),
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
                timeseries.append(item)

        return {
            "run_id": run_id,
            "param": param,
            "unit": cfg["unit"],
            "label": cfg["label"],
            "decimals": decs,
            "eps_supported": bool(cfg.get("eps_supported", True)),
            "eps_members_count": AIFS_EPS_MEMBERS,
            "hour": hour,
            "threshold": thr,
            "op": op_norm,
            "lat": round(snap_lat, 4),
            "lon": round(snap_lon, 4),
            "hsurf_m": hsurf_val,
            "is_land": is_land,
            "nearest_city": nearest_city[0] if nearest_city else None,
            "nearest_km": round(nearest_city[1], 1) if nearest_city else None,
            "det": det_val,
            "eps_available": eps_avail,
            "eps_members": eps_members,
            "eps_stats": eps_stats,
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
        include_prob: bool = True,
    ) -> Dict[str, Any]:
        """Liefert zeitlich (valid_utc) abgeglichene Standort-Zeitreihen für bis zu 4 AIFS-Läufe."""
        if param not in AIFS_PARAM_CONFIG:
            raise ValueError(f"Unbekannter AIFS-Parameter: {param}")
        cfg = AIFS_PARAM_CONFIG[param]
        thr = cfg["default_threshold"] if threshold is None else float(threshold)
        op_norm = "le" if op == "le" else "ge"
        decs = int(cfg.get("decimals", 1))
        nd = 1 if decs == 0 else 2

        r = int(np.clip(round((EU_LAT_MAX - lat) / AIFS_DLAT), 0, AIFS_NY - 1))
        c = int(np.clip(round((lon - EU_LON_MIN) / AIFS_DLON), 0, AIFS_NX - 1))
        snap_lat = float(AIFS_LATS[r])
        snap_lon = float(AIFS_LONS[c])
        hsurf_val, _is_land = self._lookup_point_topo(snap_lat, snap_lon)

        nearest_city = None
        min_d2 = 1e9
        cos_lat = math.cos(math.radians(snap_lat))
        for city in eu_mod.EUROPE_CITIES:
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

        base_dt = base_mod.parse_run_dt(run_id)
        all_runs: List[str] = [run_id]
        for cr in compare_runs:
            crs = str(cr or "").strip()
            if crs and crs not in all_runs and len(all_runs) < 5:
                all_runs.append(crs)

        ts_hours = base_mod.utc00_hours_for_run(run_id, AIFS_MAX_HOUR) if param in base_mod.PARAMS_24H else AIFS_HOURS
        timeline = []
        for h in ts_hours:
            vdt = base_dt + dt.timedelta(hours=h)
            timeline.append(
                {
                    "hour": h,
                    "valid_utc": vdt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "time_short": base_mod.format_local_dt(vdt, short=True),
                    "time_local": base_mod.format_local_dt(vdt, short=False),
                }
            )

        runs_payload: List[Dict[str, Any]] = []
        for idx_r, rid in enumerate(all_runs):
            files_set = self._list_run_files(rid)
            delta_h = int(round((base_dt - base_mod.parse_run_dt(rid)).total_seconds() / 3600.0))
            det_vals: List[Optional[float]] = []
            mean_vals: List[Optional[float]] = []
            p50_vals: List[Optional[float]] = []
            p10_vals: List[Optional[float]] = []
            p90_vals: List[Optional[float]] = []
            spread_vals: List[Optional[float]] = []
            prob_vals: List[Optional[float]] = []
            c_det = 0
            c_eps = 0

            need_align = delta_h != 0 and param in ("tot_prec", "snow_prec") and (abs(delta_h) % 6 == 0)
            det_align_val: Optional[float] = None
            eps_align_vec: Optional[np.ndarray] = None
            if need_align and delta_h > 0 and delta_h <= AIFS_MAX_HOUR:
                if self.is_det_cached(rid, param, delta_h, files_set=files_set):
                    det_align_val = float(self.get_det_grid(rid, param, delta_h)[r, c])
                if self.is_eps_cached(rid, param, delta_h, files_set=files_set):
                    eps_align_vec = self.get_eps_grid(rid, param, delta_h)[:, r, c].astype(np.float64)

            for h in ts_hours:
                rh = h + delta_h
                in_range = 0 <= rh <= AIFS_MAX_HOUR and (rh % 6 == 0) and not (param in ("sun12h", "sun24h") and rh <= 0)
                dv = None
                mv = p50v = p10v = p90v = spv = prv = None
                if in_range:
                    if self.is_det_cached(rid, param, rh, files_set=files_set):
                        if need_align and delta_h > 0:
                            if det_align_val is not None and math.isfinite(det_align_val):
                                raw_v = float(self.get_det_grid(rid, param, rh)[r, c])
                                if math.isfinite(raw_v):
                                    dv = _fmt(max(0.0, raw_v - det_align_val))
                                    c_det += 1
                        else:
                            dv = _fmt(self.get_det_grid(rid, param, rh)[r, c])
                            c_det += 1
                    if self.is_eps_cached(rid, param, rh, files_set=files_set):
                        if need_align and delta_h > 0:
                            if eps_align_vec is not None:
                                vec = np.maximum(0.0, self.get_eps_grid(rid, param, rh)[:, r, c].astype(np.float64) - eps_align_vec)
                                valid_v = vec[np.isfinite(vec)]
                                if valid_v.size:
                                    c_eps += 1
                                    p10_x, p50_x, p90_x = np.percentile(valid_v, [10, 50, 90])
                                    mv = _fmt(np.mean(valid_v))
                                    p10v = _fmt(p10_x)
                                    p50v = _fmt(p50_x)
                                    p90v = _fmt(p90_x)
                                    spv = _fmt(p90_x - p10_x)
                                    if include_prob:
                                        hits = np.sum((valid_v <= thr) if op_norm == "le" else (valid_v >= thr))
                                        prv = round(float(hits / valid_v.size * 100.0), 1)
                        elif not include_prob:
                            c_eps += 1
                            s_mean, s_p10, s_p50, s_p90 = self._get_eps_summary(rid, param, rh)
                            mv = _fmt(s_mean[r, c])
                            p10v = _fmt(s_p10[r, c])
                            p50v = _fmt(s_p50[r, c])
                            p90v = _fmt(s_p90[r, c])
                            if p10v is not None and p90v is not None:
                                spv = _fmt(float(s_p90[r, c]) - float(s_p10[r, c]))
                        else:
                            c_eps += 1
                            vec = self.get_eps_grid(rid, param, rh)[:, r, c].astype(np.float64)
                            valid_v = vec[np.isfinite(vec)]
                            if valid_v.size:
                                p10_x, p50_x, p90_x = np.percentile(valid_v, [10, 50, 90])
                                mv = _fmt(np.mean(valid_v))
                                p10v = _fmt(p10_x)
                                p50v = _fmt(p50_x)
                                p90v = _fmt(p90_x)
                                spv = _fmt(p90_x - p10_x)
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
                    "label": base_mod.format_run_short(rid),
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
            "eps_supported": bool(cfg.get("eps_supported", True)),
            "hour": int(hour),
            "threshold": thr,
            "op": op_norm,
            "lat": round(snap_lat, 4),
            "lon": round(snap_lon, 4),
            "hsurf_m": hsurf_val,
            "nearest_city": nearest_city[0] if nearest_city else None,
            "nearest_km": round(nearest_city[1], 1) if nearest_city else None,
            "timeline": timeline,
            "runs": runs_payload,
            "mean_run": base_mod.compute_run_compare_mean_series(runs_payload, len(ts_hours), digits=nd),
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
        include_members: bool = False,
        include_prob_ts: bool = False,
        skip_ts: bool = False,
    ) -> Dict[str, Any]:
        if param not in AIFS_PARAM_CONFIG:
            raise ValueError(f"Unbekannter AIFS-Parameter: {param}")
        cfg = AIFS_PARAM_CONFIG[param]
        thr = cfg["default_threshold"] if threshold is None else float(threshold)
        op_norm = "le" if op == "le" else "ge"
        decs = int(cfg.get("decimals", 1))
        nd = 1 if decs == 0 else 2

        all_runs, common_start_dt, ov_min_h, ov_max_h = base_mod.compute_merge_overlap(
            run_id, merge_run_ids, lambda _r: AIFS_MAX_HOUR
        )
        if ov_max_h < ov_min_h:
            raise ValueError("Die gewählten AIFS-Läufe haben keinen gemeinsamen Überlappungszeitraum.")
        eff_hour = max(ov_min_h, min(ov_max_h, int(hour)))

        r = int(np.clip(round((EU_LAT_MAX - lat) / AIFS_DLAT), 0, AIFS_NY - 1))
        c = int(np.clip(round((lon - EU_LON_MIN) / AIFS_DLON), 0, AIFS_NX - 1))
        snap_lat = float(AIFS_LATS[r])
        snap_lon = float(AIFS_LONS[c])
        hsurf_val, is_land = self._lookup_point_topo(snap_lat, snap_lon)

        nearest_city = None
        min_d2 = 1e9
        cos_lat = math.cos(math.radians(snap_lat))
        for city in eu_mod.EUROPE_CITIES:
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

        need_align = param in ("tot_prec", "snow_prec") and len(all_runs) > 1
        newest_rid = max(all_runs, key=lambda x: base_mod.parse_run_dt(x))
        align_hs = [
            int(round((common_start_dt - base_mod.parse_run_dt(rid)).total_seconds() / 3600.0)) if need_align else 0
            for rid in all_runs
        ]
        aligned_from = newest_rid if any(a > 0 for a in align_hs) else None

        files_by_run = [self._list_run_files(rid) for rid in all_runs]
        det_bases: List[Optional[float]] = []
        eps_bases: List[Optional[np.ndarray]] = []
        for idx_r, (rid, ah) in enumerate(zip(all_runs, align_hs)):
            db: Optional[float] = None
            eb: Optional[np.ndarray] = None
            fs_r = files_by_run[idx_r]
            if ah > 0 and ah <= AIFS_MAX_HOUR and ah % 6 == 0:
                if self.is_det_cached(rid, param, ah, files_set=fs_r):
                    db = float(self.get_det_grid(rid, param, ah)[r, c])
                if self.is_eps_cached(rid, param, ah, files_set=fs_r):
                    eb = self.get_eps_grid(rid, param, ah)[:, r, c].astype(np.float64)
            det_bases.append(db)
            eps_bases.append(eb)

        def _det_at(idx_r: int, rh: int) -> Optional[float]:
            rid = all_runs[idx_r]
            ah = align_hs[idx_r]
            if rh < 0 or rh > AIFS_MAX_HOUR or rh % 6 != 0 or (param in ("sun12h", "sun24h") and rh <= 0):
                return None
            if not self.is_det_cached(rid, param, rh, files_set=files_by_run[idx_r]):
                return None
            if ah > 0:
                if rh == ah:
                    return 0.0
                db = det_bases[idx_r]
                if db is None or not math.isfinite(db):
                    return None
                raw_v = float(self.get_det_grid(rid, param, rh)[r, c])
                return _fmt(max(0.0, raw_v - db)) if math.isfinite(raw_v) else None
            return _fmt(self.get_det_grid(rid, param, rh)[r, c])

        def _eps_vec_at(idx_r: int, rh: int) -> Optional[np.ndarray]:
            rid = all_runs[idx_r]
            ah = align_hs[idx_r]
            if rh < 0 or rh > AIFS_MAX_HOUR or rh % 6 != 0 or (param in ("sun12h", "sun24h") and rh <= 0):
                return None
            if not self.is_eps_cached(rid, param, rh, files_set=files_by_run[idx_r]):
                return None
            if ah > 0:
                if rh == ah:
                    cur = self.get_eps_grid(rid, param, rh)[:, r, c].astype(np.float64)
                    return np.where(np.isfinite(cur), 0.0, np.nan)
                eb = eps_bases[idx_r]
                if eb is None:
                    return None
                cur = self.get_eps_grid(rid, param, rh)[:, r, c].astype(np.float64)
                return np.maximum(0.0, cur - eb)
            return self.get_eps_grid(rid, param, rh)[:, r, c].astype(np.float64)

        det_values: List[Dict[str, Any]] = []
        det_finite: List[float] = []
        eps_vecs: List[np.ndarray] = []
        eps_member_runs: List[int] = []
        eps_runs_used = 0
        for idx_r, rid in enumerate(all_runs):
            rh, _dh = base_mod.compute_ref_hour(run_id, rid, eff_hour, AIFS_MAX_HOUR)
            dv = _det_at(idx_r, rh) if rh is not None else None
            det_values.append({"run_id": rid, "label": base_mod.format_run_short(rid), "value": dv})
            if dv is not None:
                det_finite.append(dv)
            if rh is not None:
                vec = _eps_vec_at(idx_r, rh)
                if vec is not None:
                    eps_vecs.append(vec)
                    eps_member_runs.extend([idx_r] * int(vec.size))
                    eps_runs_used += 1

        det_val = _fmt(sum(det_finite) / len(det_finite)) if det_finite else None
        eps_avail = len(eps_vecs) > 0
        eps_members: List[Optional[float]] = []
        eps_stats: Dict[str, Optional[float]] = {
            "mean": None, "p50": None, "p10": None, "p90": None,
            "min": None, "max": None, "spread": None, "prob": None,
        }
        if eps_avail:
            pv = np.concatenate(eps_vecs, axis=0)
            eps_members = [_fmt(x) for x in pv]
            valid = pv[np.isfinite(pv)]
            if valid.size:
                p10, p50, p90 = np.percentile(valid, [10, 50, 90])
                hits = np.sum((valid <= thr) if op_norm == "le" else (valid >= thr))
                eps_stats = {
                    "mean": _fmt(np.mean(valid)),
                    "p50": _fmt(p50),
                    "p10": _fmt(p10),
                    "p90": _fmt(p90),
                    "min": _fmt(np.min(valid)),
                    "max": _fmt(np.max(valid)),
                    "spread": _fmt(p90 - p10),
                    "prob": round(float(hits / valid.size * 100.0), 1),
                }

        timeseries: Optional[List[Dict[str, Any]]] = None
        if not skip_ts:
            run_dt = base_mod.parse_run_dt(run_id)
            raw_ts = base_mod.utc00_hours_for_run(run_id, AIFS_MAX_HOUR) if param in base_mod.PARAMS_24H else AIFS_HOURS
            ts_hours = [h for h in raw_ts if ov_min_h <= h <= ov_max_h]
            timeseries = []
            for h in ts_hours:
                vdt = run_dt + dt.timedelta(hours=h)
                det_runs_h: List[Optional[float]] = []
                det_fin_h: List[float] = []
                eps_vecs_h: List[np.ndarray] = []
                for idx_r, rid in enumerate(all_runs):
                    rh, _dh = base_mod.compute_ref_hour(run_id, rid, h, AIFS_MAX_HOUR)
                    dv = _det_at(idx_r, rh) if rh is not None else None
                    det_runs_h.append(dv)
                    if dv is not None:
                        det_fin_h.append(dv)
                    if rh is not None:
                        ev = _eps_vec_at(idx_r, rh)
                        if ev is not None:
                            eps_vecs_h.append(ev)
                d_pt = _fmt(sum(det_fin_h) / len(det_fin_h)) if det_fin_h else None
                e_mean = e_p10 = e_p50 = e_p90 = e_prob = None
                e_members: Optional[List[Optional[float]]] = None
                if eps_vecs_h:
                    pvh = np.concatenate(eps_vecs_h, axis=0)
                    valid_h = pvh[np.isfinite(pvh)]
                    if valid_h.size:
                        p10_h, p50_h, p90_h = np.percentile(valid_h, [10, 50, 90])
                        e_mean = _fmt(np.mean(valid_h))
                        e_p10 = _fmt(p10_h)
                        e_p50 = _fmt(p50_h)
                        e_p90 = _fmt(p90_h)
                        if include_prob_ts:
                            hits_h = np.sum((valid_h <= thr) if op_norm == "le" else (valid_h >= thr))
                            e_prob = round(float(hits_h / valid_h.size * 100.0), 1)
                    if include_members:
                        e_members = [_fmt(x) for x in pvh]
                item: Dict[str, Any] = {
                    "hour": h,
                    "time_local": base_mod.format_local_dt(vdt, short=False),
                    "time_short": base_mod.format_local_dt(vdt, short=True),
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

        return {
            "run_id": run_id,
            "param": param,
            "unit": cfg["unit"],
            "label": cfg["label"],
            "decimals": decs,
            "eps_supported": bool(cfg.get("eps_supported", True)),
            "eps_members_count": len(eps_members) if eps_members else AIFS_EPS_MEMBERS * len(all_runs),
            "hour": eff_hour,
            "threshold": thr,
            "op": op_norm,
            "lat": round(snap_lat, 4),
            "lon": round(snap_lon, 4),
            "hsurf_m": hsurf_val,
            "is_land": is_land,
            "nearest_city": nearest_city[0] if nearest_city else None,
            "nearest_km": round(nearest_city[1], 1) if nearest_city else None,
            "det": det_val,
            "eps_available": eps_avail,
            "eps_members": eps_members,
            "eps_stats": eps_stats,
            "timeseries": timeseries,
            "ts_skipped": bool(skip_ts),
            "merged_info": {
                "runs": [{"run_id": rid, "label": base_mod.format_run_short(rid)} for rid in all_runs],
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

    # ---------------- Non-blocking Hintergrund-Preloader ----------------

    def _build_preload_tasks(
        self,
        run_id: str,
        scope: str,
        param: Optional[str],
        custom_det: Optional[Sequence[str]] = None,
        custom_eps: Optional[Sequence[str]] = None,
        det_step_h: int = 6,
        eps_step_h: int = 6,
        eps_horizon: str = "180h",
    ) -> Tuple[str, List[Tuple[str, str, int]]]:
        base_det_params = ["t2m", "tot_prec", "snow_prec", "gust", "clct", "sun24h"]
        base_eps_fast = ["t2m", "tot_prec", "snow_prec", "clct"]

        def _parse_horizon(h_val: Optional[str]) -> int:
            s = str(h_val or "180h").strip().lower().rstrip("h")
            if s in ("72", "120", "180"):
                return int(s)
            return AIFS_MAX_HOUR

        def _canonical_param(p: str) -> str:
            if p in ("tmax24h", "tmin24h"):
                return "t2m"
            if p == "gust24h":
                return "gust"
            if p in AIFS_PREC_WINDOWS:
                return "tot_prec"
            if p in AIFS_SNOW_WINDOWS:
                return "snow_prec"
            if p in ("sun12h", "sun24h"):
                return "sun6h"
            return p

        def _expand(kind: str, params_list: Sequence[str], step_h: int, max_h: int) -> List[Tuple[str, str, int]]:
            out: List[Tuple[str, str, int]] = []
            hrs = list(range(0, max_h + 1, step_h))
            canon_set = {_canonical_param(p) for p in params_list}
            has_gust = "gust" in canon_set
            for p in params_list:
                cp = _canonical_param(p)
                if cp == "wind10m" and has_gust:
                    continue
                if cp == "sun6h":
                    out += [(kind, "sun6h", sh) for sh in range(6, max_h + 1, 6)]
                elif cp in ("tot_prec", "snow_prec"):
                    out += [(kind, cp, h) for h in hrs if h > 0]
                else:
                    out += [(kind, cp, h) for h in hrs]
            return list(dict.fromkeys(out))

        if scope == "custom":
            d_step = det_step_h if det_step_h in (6, 12) else 6
            e_step = eps_step_h if eps_step_h in (6, 12) else 6
            max_h = _parse_horizon(eps_horizon)
            tasks = _expand("det", [p for p in (custom_det or []) if p in AIFS_PARAM_CONFIG], d_step, AIFS_MAX_HOUR)
            tasks += _expand(
                "eps",
                [p for p in (custom_eps or []) if p in AIFS_PARAM_CONFIG and AIFS_PARAM_CONFIG[p].get("eps_supported", True)],
                e_step,
                max_h,
            )
            deduped = list(dict.fromkeys(tasks))
            if not deduped:
                raise ValueError("Keine AIFS-Parameter für das Vorladen ausgewählt.")
            return f"AIFS (Det {d_step}h 0–180h / EPS {e_step}h 0–{max_h}h)", deduped

        if scope == "all_det":
            return f"AIFS Alle Hauptläufe 6h (0–{AIFS_MAX_HOUR}h)", _expand("det", base_det_params, 6, AIFS_MAX_HOUR)

        if scope in ("param_eps_72h", "param_eps_120h", "param_eps_12h", "param_eps"):
            p = param if param in AIFS_PARAM_CONFIG else "t2m"
            if not AIFS_PARAM_CONFIG[p].get("eps_supported", True):
                raise ValueError(f"{AIFS_PARAM_CONFIG[p]['label']} ist im AIFS-EPS nicht verfügbar (nur Hauptlauf).")
            cp = _canonical_param(p)
            if scope == "param_eps_72h":
                max_h, st_h = 72, 6
            elif scope == "param_eps_120h":
                max_h, st_h = 120, 6
            elif scope == "param_eps_12h":
                max_h, st_h = _parse_horizon(eps_horizon), 12
            else:
                max_h, st_h = _parse_horizon(eps_horizon), 6
            tasks = _expand("eps", [p], st_h, max_h)
            lbl_step = "6h" if (cp == "sun6h" or st_h == 6) else "12h"
            return f"AIFS EPS {AIFS_PARAM_CONFIG[p]['label']} {lbl_step} (0–{max_h}h, {AIFS_EPS_MEMBERS} Member)", tasks

        if scope == "all_eps_12h":
            max_h = _parse_horizon(eps_horizon)
            tasks = _expand("det", base_det_params, 6, AIFS_MAX_HOUR)
            tasks += _expand("eps", base_eps_fast, 12, max_h)
            return f"AIFS Alle Hauptläufe + EPS 12h (0–{max_h}h, ohne Böen-/Sonne-EPS)", tasks

        if scope == "all_eps_6h":
            max_h = _parse_horizon(eps_horizon)
            tasks = _expand("det", base_det_params, 6, AIFS_MAX_HOUR)
            tasks += _expand("eps", base_eps_fast, 6, max_h)
            return f"AIFS Alle Hauptläufe + EPS 6h (0–{max_h}h, ohne Böen-/Sonne-EPS)", tasks

        raise ValueError(f"Unbekannter AIFS-Preload-Umfang: {scope}")

    def start_preload_job(
        self,
        run_id: str,
        scope: str = "all_det",
        param: Optional[str] = None,
        custom_det: Optional[Sequence[str]] = None,
        custom_eps: Optional[Sequence[str]] = None,
        det_step_h: int = 6,
        eps_step_h: int = 6,
        eps_horizon: str = "180h",
    ) -> Dict[str, Any]:
        if not self._preload_lock.acquire(blocking=False):
            return {"ok": False, "error": "Es läuft bereits ein AIFS-Preload.", "status": dict(self.preload_status)}
        try:
            label, tasks = self._build_preload_tasks(
                run_id,
                scope,
                param,
                custom_det=custom_det,
                custom_eps=custom_eps,
                det_step_h=det_step_h,
                eps_step_h=eps_step_h,
                eps_horizon=eps_horizon,
            )
        except Exception:
            self._preload_lock.release()
            raise

        cancel_event = threading.Event()
        self._preload_cancel = cancel_event
        base_mod.register_protected_run(self.cache_dir.name, run_id)
        self._update_status(
            running=True,
            cancelled=False,
            finished_ok=False,
            scope=scope,
            label=label,
            current_item="Starte…",
            done=0,
            total=len(tasks),
            skipped=0,
            elapsed_s=0.0,
            cache_mb=self.get_cache_mb(),
            max_cache_mb=MAX_CACHE_MB,
            error="",
        )

        def worker() -> None:
            t0 = time.time()
            try:
                det_tasks = [t for t in tasks if t[0] == "det"]
                eps_tasks = [t for t in tasks if t[0] == "eps"]
                done = 0
                skipped = 0
                files_set = self._list_run_files(run_id)

                if det_tasks:
                    to_fetch = []
                    for _k, p, h in det_tasks:
                        if self.is_det_cached(run_id, p, h, files_set=files_set):
                            done += 1
                            skipped += 1
                        else:
                            to_fetch.append((p, h))
                    self._update_status(done=done, skipped=skipped)

                    sun_det_h = [h for p, h in to_fetch if p == "sun6h"]
                    other_det = [(p, h) for p, h in to_fetch if p != "sun6h"]

                    if sun_det_h and not cancel_event.is_set():
                        self._update_status(current_item=f"Det Sonnenschein ({len(sun_det_h)} Blöcke)…")

                        def _sun_det_cb(sh: int) -> None:
                            nonlocal done
                            done += 1
                            self._update_status(
                                done=done,
                                current_item=f"Det sun6h +{sh:03d}h",
                                elapsed_s=round(time.time() - t0, 1),
                                cache_mb=self.get_cache_mb(),
                            )

                        self._ensure_det_sun_6h(
                            run_id, sun_det_h, enforce_cache=False, progress_cb=_sun_det_cb, cancel_event=cancel_event
                        )
                        self.enforce_cache_limit(keep_run_id=run_id)

                    if other_det and not cancel_event.is_set():
                        self._update_status(current_item=f"Hauptläufe ({len(other_det)} Felder)…")
                        det_pool = concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(other_det)))
                        det_cancelled = False
                        futs = {
                            det_pool.submit(self.get_det_grid, run_id, p, h, False, cancel_event): (p, h)
                            for p, h in other_det
                        }
                        try:
                            for fut in base_mod._iter_completed_cancellable(list(futs.keys()), cancel_event):
                                p, h = futs[fut]
                                fut.result()
                                done += 1
                                self._update_status(
                                    done=done,
                                    current_item=f"Det {p} +{h:03d}h",
                                    elapsed_s=round(time.time() - t0, 1),
                                    cache_mb=self.get_cache_mb(),
                                )
                        except InterruptedError:
                            det_cancelled = True
                            for f in futs:
                                f.cancel()
                            raise
                        except Exception:
                            for f in futs:
                                f.cancel()
                            raise
                        finally:
                            base_mod._shutdown_pool(det_pool, cancel_event, det_cancelled)
                        self.enforce_cache_limit(keep_run_id=run_id)

                to_fetch_eps: List[Tuple[str, int]] = []
                for _k, p, h in eps_tasks:
                    if self.is_eps_cached(run_id, p, h, files_set=files_set):
                        done += 1
                        skipped += 1
                    else:
                        to_fetch_eps.append((p, h))
                self._update_status(done=done, skipped=skipped, elapsed_s=round(time.time() - t0, 1))

                if to_fetch_eps and not cancel_event.is_set():
                    sun_eps_h = [h for p, h in to_fetch_eps if p == "sun6h"]
                    other_eps = [(p, h) for p, h in to_fetch_eps if p != "sun6h"]

                    if sun_eps_h and not cancel_event.is_set():
                        self._update_status(current_item=f"EPS Sonnenschein ({len(sun_eps_h)} 6h-Blöcke, {AIFS_EPS_MEMBERS} Member)…")

                        def _eps_sun_prog(cur_n: int, tot_n: int) -> None:
                            self._update_status(
                                current_item=f"EPS SSRD ({cur_n}/{tot_n})…",
                                elapsed_s=round(time.time() - t0, 1),
                            )

                        def _eps_sun_done(sh: int) -> None:
                            nonlocal done
                            with self._status_lock:
                                done += 1
                                self.preload_status["done"] = done
                                self.preload_status["current_item"] = f"EPS sun6h +{sh:03d}h"
                                self.preload_status["elapsed_s"] = round(time.time() - t0, 1)
                                self.preload_status["cache_mb"] = self.get_cache_mb()

                        self._ensure_eps_sun_6h(
                            run_id,
                            sun_eps_h,
                            cancel_event=cancel_event,
                            progress_cb=_eps_sun_prog,
                            hour_done_cb=_eps_sun_done,
                            enforce_cache=False,
                            return_arrays=False,
                        )
                        self.enforce_cache_limit(keep_run_id=run_id)

                    if other_eps and not cancel_event.is_set():
                        has_heavy_eps = any(p in ("gust", "wind10m") for p, _h in other_eps)
                        coord_max = 2 if has_heavy_eps else 3
                        dl_pool = concurrent.futures.ThreadPoolExecutor(max_workers=AIFS_DOWNLOAD_WORKERS)
                        coord = concurrent.futures.ThreadPoolExecutor(max_workers=min(coord_max, len(other_eps)))
                        eps_cancelled = False
                        step_futs: List[concurrent.futures.Future[Any]] = []

                        def _run_aifs_eps_step(p: str, h: int) -> None:
                            if cancel_event.is_set():
                                raise InterruptedError("Preload abgebrochen")
                            self._update_status(
                                current_item=f"EPS {p} +{h:03d}h ({AIFS_EPS_MEMBERS} Member)…",
                                elapsed_s=round(time.time() - t0, 1),
                            )

                            def _eps_cb(cur_n: int, tot_n: int, _p: str = p, _h: int = h) -> None:
                                self._update_status(
                                    current_item=f"EPS {_p} +{_h:03d}h ({cur_n}/{tot_n})…",
                                    elapsed_s=round(time.time() - t0, 1),
                                )

                            self.get_eps_grid(
                                run_id,
                                p,
                                h,
                                workers=AIFS_DOWNLOAD_WORKERS,
                                cancel_event=cancel_event,
                                progress_cb=_eps_cb,
                                pool=dl_pool,
                                enforce_cache=False,
                            )

                        fetched_eps = 0
                        try:
                            step_futs = [coord.submit(_run_aifs_eps_step, p, h) for p, h in other_eps]
                            for fut in base_mod._iter_completed_cancellable(step_futs, cancel_event):
                                fut.result()
                                fetched_eps += 1
                                with self._status_lock:
                                    done += 1
                                    self.preload_status["done"] = done
                                    self.preload_status["elapsed_s"] = round(time.time() - t0, 1)
                                    self.preload_status["cache_mb"] = self.get_cache_mb()
                                if fetched_eps % 8 == 0:
                                    self.enforce_cache_limit(keep_run_id=run_id)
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
                            base_mod._shutdown_pool(coord, cancel_event, eps_cancelled)
                            base_mod._shutdown_pool(dl_pool, cancel_event, eps_cancelled)
                        self.enforce_cache_limit(keep_run_id=run_id)

                if cancel_event.is_set():
                    self._update_status(cancelled=True, current_item="Abgebrochen.")
                else:
                    self._update_status(finished_ok=True, current_item="Fertig.")
            except InterruptedError:
                self._update_status(cancelled=True, current_item="Abgebrochen.")
            except Exception as exc:
                self._update_status(error=str(exc), current_item=f"Fehler: {exc}")
            finally:
                base_mod.unregister_protected_run(self.cache_dir.name, run_id)
                self._update_status(
                    elapsed_s=round(time.time() - t0, 1),
                    cache_mb=self.get_cache_mb(),
                    running=False,
                )
                self._preload_lock.release()

        try:
            threading.Thread(target=worker, daemon=True).start()
        except Exception:
            base_mod.unregister_protected_run(self.cache_dir.name, run_id)
            self._update_status(running=False, error="Thread-Start fehlgeschlagen.")
            self._preload_lock.release()
            raise
        return {"ok": True, "status": self._get_status_snapshot()}

    def cancel_preload_job(self) -> Dict[str, Any]:
        self._preload_cancel.set()
        return {"ok": True, "status": self._get_status_snapshot()}

    def get_preload_status(self, run_id: str) -> Dict[str, Any]:
        return {
            "status": self._get_status_snapshot(),
            "cached": self.get_cache_summary(run_id),
            "cache_mb": self.get_cache_mb(),
            "max_cache_mb": MAX_CACHE_MB,
        }
