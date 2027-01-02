#!/usr/bin/env python3
"""
DWD AICON Engine für Europa (deterministisches KI-Modell, 3h-Schritte bis +180h bei 00Z/12Z bzw. +120h bei 06Z/18Z).

Exakt gleicher Europa-Ausschnitt wie ICON-EU:
  - Norden: Norddänemark (57.8°N)
  - Süden : ca. Rom (41.5°N)
  - Westen: Atlantikküste (-5.0°E)
  - Osten : Warschau (22.0°E)

Datenquelle:
  - DWD Open Data: https://opendata.dwd.de/weather/nwp/v1/m/aicon/
  - Natives globales ICON-Dreiecksgitter #26 (~13 km, 2.949.120 Zellen),
    einmalig über ICON-Global CLAT/CLON/HSURF/FR_LAND auf 0.10° (164x271) indiziert.
  - Hinweis: Der DWD veröffentlicht aktuell nur das deterministische AICON (kein AICON-EPS).

Native & physikalisch abgeleitete Parameter (ohne schwere Vertikalprofil-Downloads):
  - t2m       : Temperatur 2 m (°C, nativ T_2M)
  - tmax24h   : Höchsttemp. 24h (°C, 00 UTC, abgeleitet als Maximum aus 3h-T_2M)
  - tmin24h   : Tiefsttemp. 24h (°C, 00 UTC, abgeleitet als Minimum aus 3h-T_2M)
  - tot_prec  : Akk. Niederschlag (mm, nativ TOT_PREC)
  - prec3h / prec6h / prec12h / prec24h / prec48h : Intervall-Niederschlag (lokal aus TOT_PREC)
  - snow_prec : Akk. Schneefallmenge (mm WÄ, abgeleitet aus 3h-TOT_PREC + 2m-Feuchttemperatur Tw)
  - snow24h   : 24h-Schneefallmenge (mm WÄ, abgeleitet aus 3h-Schneefallblöcken)
  - gust6h    : Windböen 6h-Max (km/h, aus 3h-Böen U_10M/V_10M + Modellflächen 13/12 + Land/See-Maske)
  - wind10m   : 10-m-Mittelwind (km/h, nativ U_10M/V_10M)
  - pmsl      : Luftdruck auf Meereshöhe (hPa, nativ PMSL; +0h barometrisch aus PS/HSURF/T_2M)

Teilt sich das strikte 5-GB-Cache-Limit mit ICON-D2, ICON-EU und AIFS über den gemeinsamen cache/-Ordner.
"""

from __future__ import annotations

from collections import OrderedDict
import concurrent.futures
import datetime as dt
import io
import math
import os
import pathlib
import re
import shutil
import threading
import time
import urllib.parse
import weakref
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import matplotlib.patheffects as pe
import numpy as np
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from PIL import Image
from scipy.ndimage import gaussian_filter
from scipy.spatial import cKDTree

import aifs_engine as aifs_mod
import icon_d2_engine as base_mod
import icon_eu_engine as eu_mod

DWD_NWP_BASE = base_mod.DWD_NWP_BASE
MAX_CACHE_BYTES = base_mod.MAX_CACHE_BYTES
SOFT_CACHE_BYTES = base_mod.SOFT_CACHE_BYTES
MAX_CACHE_MB = base_mod.MAX_CACHE_MB
SHARED_CACHE_LOCK = base_mod.SHARED_CACHE_LOCK
PROTECTED_CACHE_FILES = base_mod.PROTECTED_CACHE_FILES
DEFAULT_DOWNLOAD_WORKERS = base_mod.DEFAULT_DOWNLOAD_WORKERS

AICON_MAX_AVAILABLE_RUNS = 6
AICON_STEP_H = 3
AICON_ONLY_PARAMS = ("wind10m",)

# Exakt gleicher Europa-Ausschnitt wie ICON-EU (0.10° = 164x271, ~11 km passend zu AICON ~13 km)
EU_LAT_MIN = eu_mod.EU_LAT_MIN
EU_LAT_MAX = eu_mod.EU_LAT_MAX
EU_LON_MIN = eu_mod.EU_LON_MIN
EU_LON_MAX = eu_mod.EU_LON_MAX
EU_REF_LAT = eu_mod.EU_REF_LAT
EU_ASPECT_RATIO = eu_mod.EU_ASPECT_RATIO

AICON_RES = eu_mod.EU_RES_EPS  # 0.10°
AICON_LATS = eu_mod.EU_LATS_EPS
AICON_LONS = eu_mod.EU_LONS_EPS
AICON_NY = eu_mod.EU_NY_EPS  # 164
AICON_NX = eu_mod.EU_NX_EPS  # 271

AICON_PREC_WINDOWS: Dict[str, int] = {
    "prec3h": 3,
    "prec6h": 6,
    "prec12h": 12,
    "prec24h": 24,
    "prec48h": 48,
}
AICON_SNOW_WINDOWS: Dict[str, int] = {
    "snow3h": 3,
    "snow6h": 6,
    "snow12h": 12,
    "snow24h": 24,
    "snow48h": 48,
}

PMSL_CONTOUR_LEVELS = list(range(950, 1065, 5))

AICON_PARAM_CONFIG: Dict[str, Dict[str, Any]] = {
    "t2m": {
        "label": "Temperatur (2 m)",
        "unit": "°C",
        "cache_key": "T_2M",
        "eps_supported": False,
        "decimals": 1,
        "default_threshold": 0.0,
        "default_op": "le",
        "default_min": -20.0,
        "default_max": 36.0,
        "default_cutoff": None,
        "presets": [],
    },
    "tmax24h": {
        "label": "Höchsttemp. (24h, aus 3h)",
        "unit": "°C",
        "cache_key": "T_2M",
        "derived_from": "t2m",
        "eps_supported": False,
        "decimals": 1,
        "default_threshold": 25.0,
        "default_op": "ge",
        "default_min": -20.0,
        "default_max": 36.0,
        "default_cutoff": None,
        "presets": [],
    },
    "tmin24h": {
        "label": "Tiefsttemp. (24h, aus 3h)",
        "unit": "°C",
        "cache_key": "T_2M",
        "derived_from": "t2m",
        "eps_supported": False,
        "decimals": 1,
        "default_threshold": 0.0,
        "default_op": "le",
        "default_min": -20.0,
        "default_max": 36.0,
        "default_cutoff": None,
        "presets": [],
    },
    "tot_prec": {
        "label": "Akk. Niederschlag",
        "unit": "mm",
        "cache_key": "TOT_PREC",
        "eps_supported": False,
        "decimals": 1,
        "default_threshold": 5.0,
        "default_op": "ge",
        "default_min": 0.0,
        "default_max": 55.0,
        "default_cutoff": 0.1,
        "presets": [],
    },
    "prec3h": {
        "label": "Niederschlag (3h)",
        "unit": "mm",
        "cache_key": "TOT_PREC",
        "derived_from": "tot_prec",
        "eps_supported": False,
        "decimals": 1,
        "default_threshold": 2.0,
        "default_op": "ge",
        "default_min": 0.0,
        "default_max": 30.0,
        "default_cutoff": 0.1,
        "presets": [],
    },
    "prec6h": {
        "label": "Niederschlag (6h)",
        "unit": "mm",
        "cache_key": "TOT_PREC",
        "derived_from": "tot_prec",
        "eps_supported": False,
        "decimals": 1,
        "default_threshold": 5.0,
        "default_op": "ge",
        "default_min": 0.0,
        "default_max": 40.0,
        "default_cutoff": 0.1,
        "presets": [],
    },
    "prec12h": {
        "label": "Niederschlag (12h)",
        "unit": "mm",
        "cache_key": "TOT_PREC",
        "derived_from": "tot_prec",
        "eps_supported": False,
        "decimals": 1,
        "default_threshold": 5.0,
        "default_op": "ge",
        "default_min": 0.0,
        "default_max": 50.0,
        "default_cutoff": 0.1,
        "presets": [],
    },
    "prec24h": {
        "label": "Niederschlag (24h)",
        "unit": "mm",
        "cache_key": "TOT_PREC",
        "derived_from": "tot_prec",
        "eps_supported": False,
        "decimals": 1,
        "default_threshold": 10.0,
        "default_op": "ge",
        "default_min": 0.0,
        "default_max": 60.0,
        "default_cutoff": 0.1,
        "presets": [],
    },
    "prec48h": {
        "label": "Niederschlag (48h)",
        "unit": "mm",
        "cache_key": "TOT_PREC",
        "derived_from": "tot_prec",
        "eps_supported": False,
        "decimals": 1,
        "default_threshold": 20.0,
        "default_op": "ge",
        "default_min": 0.0,
        "default_max": 80.0,
        "default_cutoff": 0.1,
        "presets": [],
    },
    "snow_prec": {
        "label": "Schneefall Akk. (mm WÄ, abgel.)",
        "unit": "mm",
        "cache_key": "SNOW_3H",
        "eps_supported": False,
        "decimals": 1,
        "default_threshold": 2.0,
        "default_op": "ge",
        "default_min": 0.0,
        "default_max": 45.0,
        "default_cutoff": 0.2,
        "presets": [],
    },
    "snow3h": {
        "label": "Schneefall 3h (mm WÄ, abgel.)",
        "unit": "mm",
        "cache_key": "SNOW_3H",
        "derived_from": "snow_prec",
        "eps_supported": False,
        "decimals": 1,
        "default_threshold": 1.0,
        "default_op": "ge",
        "default_min": 0.0,
        "default_max": 15.0,
        "default_cutoff": 0.2,
        "presets": [],
    },
    "snow6h": {
        "label": "Schneefall 6h (mm WÄ, abgel.)",
        "unit": "mm",
        "cache_key": "SNOW_3H",
        "derived_from": "snow_prec",
        "eps_supported": False,
        "decimals": 1,
        "default_threshold": 2.0,
        "default_op": "ge",
        "default_min": 0.0,
        "default_max": 20.0,
        "default_cutoff": 0.2,
        "presets": [],
    },
    "snow12h": {
        "label": "Schneefall 12h (mm WÄ, abgel.)",
        "unit": "mm",
        "cache_key": "SNOW_3H",
        "derived_from": "snow_prec",
        "eps_supported": False,
        "decimals": 1,
        "default_threshold": 2.0,
        "default_op": "ge",
        "default_min": 0.0,
        "default_max": 30.0,
        "default_cutoff": 0.2,
        "presets": [],
    },
    "snow24h": {
        "label": "Schneefall 24h (mm WÄ, abgel.)",
        "unit": "mm",
        "cache_key": "SNOW_3H",
        "derived_from": "snow_prec",
        "eps_supported": False,
        "decimals": 1,
        "default_threshold": 2.0,
        "default_op": "ge",
        "default_min": 0.0,
        "default_max": 40.0,
        "default_cutoff": 0.2,
        "presets": [],
    },
    "snow48h": {
        "label": "Schneefall 48h (mm WÄ, abgel.)",
        "unit": "mm",
        "cache_key": "SNOW_3H",
        "derived_from": "snow_prec",
        "eps_supported": False,
        "decimals": 1,
        "default_threshold": 5.0,
        "default_op": "ge",
        "default_min": 0.0,
        "default_max": 60.0,
        "default_cutoff": 0.2,
        "presets": [],
    },
    "gust6h": {
        "label": "Windböen 6h (abgel.)",
        "unit": "km/h",
        "cache_key": "GUST_10M",
        "eps_supported": False,
        "decimals": 1,
        "default_threshold": 65.0,
        "default_op": "ge",
        "default_min": 20.0,
        "default_max": 150.0,
        "default_cutoff": 20.0,
        "presets": [],
    },
    "gust24h": {
        "label": "Windböen 24h (abgel.)",
        "unit": "km/h",
        "cache_key": "GUST_10M",
        "derived_from": "gust6h",
        "eps_supported": False,
        "decimals": 1,
        "default_threshold": 65.0,
        "default_op": "ge",
        "default_min": 20.0,
        "default_max": 150.0,
        "default_cutoff": 20.0,
        "presets": [],
    },
    "wind10m": {
        "label": "Wind 10 m (Mittel, AICON)",
        "unit": "km/h",
        "cache_key": "WIND_10M",
        "eps_supported": False,
        "aicon_only": True,
        "decimals": 1,
        "default_threshold": 40.0,
        "default_op": "ge",
        "default_min": 10.0,
        "default_max": 110.0,
        "default_cutoff": 10.0,
        "presets": [],
    },
    "pmsl": {
        "label": "Luftdruck (NN)",
        "unit": "hPa",
        "cache_key": "PMSL",
        "eps_supported": False,
        "decimals": 1,
        "default_threshold": 1013.0,
        "default_op": "le",
        "default_min": 965.0,
        "default_max": 1050.0,
        "default_cutoff": None,
        "presets": [],
    },
}


def _atomic_save_npy(path: pathlib.Path, arr: np.ndarray) -> None:
    base_mod._atomic_save_npy(path, arr)


def _wet_bulb_stull(tc: np.ndarray, rh_pct: np.ndarray) -> np.ndarray:
    """Feuchttemperatur Tw (°C) nach Stull (2011) aus T (°C) und RH (%)."""
    rh = np.clip(rh_pct, np.float32(1.0), np.float32(100.0)).astype(np.float32)
    t = tc.astype(np.float32, copy=False)
    tw = (
        t * np.arctan(np.float32(0.151977) * np.sqrt(rh + np.float32(8.313659)))
        + np.arctan(t + rh)
        - np.arctan(rh - np.float32(1.676331))
        + np.float32(0.00391838) * np.power(rh, np.float32(1.5)) * np.arctan(np.float32(0.023101) * rh)
        - np.float32(4.686035)
    )
    return tw.astype(np.float32)


def _derive_aicon_gust_kmh(
    u10: np.ndarray,
    v10: np.ndarray,
    u13: np.ndarray,
    v13: np.ndarray,
    u12: np.ndarray,
    v12: np.ndarray,
    is_land: np.ndarray,
) -> Tuple[np.ndarray, np.ndarray]:
    """Berechnet (gust_kmh, wind10m_kmh) aus 10m-, lv13 (~40m)- und lv12 (~925hPa)-Wind."""
    ff10 = np.hypot(u10, v10).astype(np.float32)
    ff13 = np.hypot(u13, v13).astype(np.float32)
    ff12 = np.hypot(u12, v12).astype(np.float32)
    sh13 = np.maximum(np.float32(0.0), ff13 - ff10)
    sh12 = np.maximum(np.float32(0.0), ff12 - ff10)
    gust_land = np.maximum(ff10 * np.float32(1.82), ff10 + np.float32(0.55) * sh13 + np.float32(0.32) * sh12 + np.float32(0.36) * ff10)
    gust_sea = np.maximum(ff10 * np.float32(1.45), ff10 + np.float32(0.40) * sh13 + np.float32(0.18) * sh12 + np.float32(0.24) * ff10)
    gust_ms = np.where(is_land, gust_land, gust_sea)
    return (gust_ms * np.float32(3.6)).astype(np.float32), (ff10 * np.float32(3.6)).astype(np.float32)


def _build_legend_and_bins(
    param: str,
    vmin: Optional[float],
    vmax: Optional[float],
    cutoff: Optional[float],
    palette: str,
    step: Optional[float],
) -> Tuple[Dict[str, Any], Optional[float], Optional[List[Tuple[float, float, int, int, int, int]]]]:
    cfg = AICON_PARAM_CONFIG[param]
    title = f"{cfg['label']} · AICON Hauptlauf ({cfg['unit']})"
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

    if param in ("gust6h", "gust24h") and pal_key == "default" and (step is None or not math.isfinite(step) or step <= 0):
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

    if param == "wind10m" and pal_key == "default" and (step is None or not math.isfinite(step) or step <= 0):
        bins = list(aifs_mod.WIND10M_BINS) if (vmin is None and vmax is None) else base_mod.build_height_bins(aifs_mod.WIND10M_BINS, vmin=vmin, vmax=vmax)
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
                "vmax": base_mod._fmt_tick_num(bins[-1][1] if bins[-1][1] < 9000 else aifs_mod.WIND10M_BINS[-2][1]),
                "cutoff": eff_cutoff,
                "palette": pal_key,
                "custom": (vmin is not None or vmax is not None or cutoff is not None),
            },
            eff_cutoff,
            bins,
        )

    base_stops = list(base_mod.COLOR_STOPS.get(param, base_mod.COLOR_STOPS["gust"]))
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
        stops = [(new_min + ((v - old_min) / span_old) * (new_max - new_min), r, g, b, a) for v, r, g, b, a in base_stops]
    else:
        stops = base_stops

    if not is_custom_range:
        ticks_map = {
            "t2m": [-20, -10, -5, 0, 5, 10, 15, 20, 25, 30, 35],
            "tmax24h": [-20, -10, -5, 0, 5, 10, 15, 20, 25, 30, 35],
            "tmin24h": [-20, -10, -5, 0, 5, 10, 15, 20, 25, 30, 35],
            "tot_prec": [0, 0.5, 2, 5, 10, 20, 35, 55],
            "prec3h": [0, 0.5, 1, 3, 6, 12, 20, 30],
            "prec6h": [0, 0.5, 2, 5, 10, 20, 30, 40],
            "prec12h": [0, 0.5, 2, 5, 10, 20, 35, 50],
            "prec24h": [0, 0.5, 2, 5, 10, 20, 35, 60],
            "prec48h": [0, 1, 5, 10, 20, 40, 60, 80],
            "snow_prec": [0, 0.5, 1, 3, 6, 12, 20, 32, 45],
            "snow3h": [0, 0.2, 0.5, 1, 2.5, 5, 8, 12, 15],
            "snow6h": [0, 0.2, 0.5, 1.5, 3, 6, 10, 15, 20],
            "snow12h": [0, 0.2, 1, 2, 5, 10, 15, 22, 30],
            "snow24h": [0, 0.5, 1, 2.5, 5, 10, 18, 28, 40],
            "snow48h": [0, 0.5, 1, 3, 8, 15, 25, 40, 60],
            "gust6h": [20, 30, 40, 50, 60, 70, 80, 90, 100, 115, 130, 150],
            "gust24h": [20, 30, 40, 50, 60, 70, 80, 90, 100, 115, 130, 150],
            "wind10m": [10, 20, 30, 40, 50, 60, 75, 90, 110],
            "pmsl": [965, 980, 995, 1005, 1013, 1020, 1030, 1040, 1050],
        }
        ticks = ticks_map[param]
    else:
        ticks = base_mod.build_nice_ticks(new_min, new_max, count=7)

    eff_step = float(step) if (step is not None and math.isfinite(step) and step > 0) else None
    if eff_step is not None:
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


class AiconEngine:
    def __init__(
        self,
        base_dir: pathlib.Path,
        eu_engine: Optional[eu_mod.IconEuEngine] = None,
        skip_init_cache_check: bool = False,
    ) -> None:
        self.base_dir = base_dir.resolve()
        self.data_dir = self.base_dir / "data"
        self.cache_dir = self.base_dir / "cache" / "aicon"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)

        self._eu_engine = eu_engine
        self._eu_lock = threading.Lock()
        self.grid_cache_path = self.data_dir / "aicon_grid_cache.npz"
        self.borders_path = self.data_dir / "europe_borders.geo.json"
        self.de_states_path = self.data_dir / "bundeslaender_de.geo.json"

        self._grid: Optional[Dict[str, np.ndarray]] = None
        self._grid_lock = threading.Lock()
        self._key_locks_guard = threading.Lock()
        self._key_locks: "weakref.WeakValueDictionary[str, threading.Lock]" = weakref.WeakValueDictionary()
        self._run_lock = threading.Lock()
        self._active_run: Optional[str] = None
        self._available_runs: List[str] = []
        self._run_max_hours: Dict[str, int] = {}
        self._active_run_checked_at: float = 0.0

        self._cache_guard = SHARED_CACHE_LOCK
        self._mem_lock = threading.Lock()
        self._det_mem_cache: "OrderedDict[Tuple[str, str, int], np.ndarray]" = OrderedDict()
        self._rh_mem_cache: "OrderedDict[Tuple[str, int], np.ndarray]" = OrderedDict()
        self._contour_png_cache: "OrderedDict[Tuple[Any, ...], bytes]" = OrderedDict()
        self._overlay_png_cache: "OrderedDict[Tuple[Any, ...], Tuple[bytes, Dict[str, Any]]]" = OrderedDict()
        self._relief_lock = threading.Lock()
        self._relief_png_cache: "OrderedDict[Tuple[Any, ...], Tuple[bytes, str]]" = OrderedDict()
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
                self._det_mem_cache.clear()
                self._rh_mem_cache.clear()
                self._contour_png_cache.clear()
                self._overlay_png_cache.clear()
            else:
                for k in [k for k in self._det_mem_cache if k[0] != keep_run_id]:
                    del self._det_mem_cache[k]
                for k in [k for k in self._rh_mem_cache if k[0] != keep_run_id]:
                    del self._rh_mem_cache[k]
                for cache in (self._contour_png_cache, self._overlay_png_cache):
                    for k in list(cache.keys()):
                        drop = False
                        if isinstance(k, tuple) and k:
                            if k[0] in ("mean", "merge") and len(k) > 1 and isinstance(k[1], tuple):
                                drop = any(r != keep_run_id for r in k[1])
                            elif k[0] == "diff" and len(k) > 2:
                                drop = (k[1] != keep_run_id or k[2] != keep_run_id)
                            elif len(k) > 2 and k[1] in ("mean", "merge") and isinstance(k[2], tuple):
                                drop = any(r != keep_run_id for r in k[2])
                            elif len(k) > 2 and k[1] == "diff":
                                drop = (k[0] != keep_run_id or k[2] != keep_run_id)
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

    def _put_rh_mem(self, run_id: str, hour: int, arr: np.ndarray) -> None:
        key = (run_id, int(hour))
        with self._mem_lock:
            self._rh_mem_cache[key] = arr
            self._rh_mem_cache.move_to_end(key)
            while len(self._rh_mem_cache) > 48:
                self._rh_mem_cache.popitem(last=False)

    def _get_rh_mem(self, run_id: str, hour: int) -> Optional[np.ndarray]:
        key = (run_id, int(hour))
        with self._mem_lock:
            arr = self._rh_mem_cache.get(key)
            if arr is not None:
                self._rh_mem_cache.move_to_end(key)
            return arr

    def get_cache_inventory(self) -> Dict[str, Any]:
        current_slug = base_mod.run_to_slug(self._active_run) if self._active_run else None
        return base_mod.scan_model_cache_inventory(self.cache_dir, current_slug)

    def _list_run_files(self, run_id: str) -> set:
        try:
            d = self._run_dir(run_id, create=False)
            if not d.exists():
                return set()
            return set(os.listdir(d))
        except OSError:
            return set()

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

    # ---------------- Lauf-Erkennung & Gitter-Cache ----------------

    @staticmethod
    def _expected_max_hour(run_id: str) -> int:
        try:
            h = base_mod.parse_run_dt(run_id).hour
            return 180 if h in (0, 12) else 120
        except Exception:
            return 120

    def get_run_max_hour(self, run_id: str) -> int:
        return int(self._run_max_hours.get(run_id, self._expected_max_hour(run_id)))

    def get_run_hours(self, run_id: str) -> List[int]:
        return list(range(0, self.get_run_max_hour(run_id) + 1, AICON_STEP_H))

    def _list_runs_online(self) -> List[str]:
        url = f"{DWD_NWP_BASE}/aicon/p/T_2M/r/"
        html = base_mod.http_get_bytes(url, timeout=15).decode("utf-8", "replace")
        links = [
            urllib.parse.unquote(x).strip("/")
            for x in re.findall(r'href="([^"]+/)"', html)
            if not x.startswith((".", "?"))
        ]
        links = [x for x in links if "T" in x]
        links.sort(reverse=True)
        return links

    def list_complete_runs(self, force: bool = False, limit: int = AICON_MAX_AVAILABLE_RUNS) -> List[str]:
        with self._run_lock:
            if not force and self._available_runs and (time.time() - self._active_run_checked_at) < 300:
                return list(self._available_runs[:limit])

            found: List[str] = []
            max_h_map: Dict[str, int] = dict(self._run_max_hours)
            try:
                runs = self._list_runs_online()
                candidates = runs[: min(12, len(runs))]

                def _check_run(r: str) -> Tuple[str, int]:
                    r_enc = urllib.parse.quote(r, safe="")
                    exp_h = self._expected_max_hour(r)
                    if exp_h >= 180:
                        u180 = f"{DWD_NWP_BASE}/aicon/p/T_2M/r/{r_enc}/s/PT180H00M.grib2"
                        if base_mod.http_exists(u180, timeout=6):
                            return r, 180
                    u120 = f"{DWD_NWP_BASE}/aicon/p/T_2M/r/{r_enc}/s/PT120H00M.grib2"
                    if base_mod.http_exists(u120, timeout=6):
                        return r, 120
                    return r, 0

                batch1 = candidates[: min(len(candidates), limit + 2)]
                batch2 = candidates[len(batch1):]
                with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                    for batch in (batch1, batch2):
                        if not batch or len(found) >= limit:
                            break
                        results = list(pool.map(_check_run, batch))
                        for r, mh in results:
                            if mh > 0:
                                found.append(r)
                                max_h_map[r] = mh
                                if len(found) >= limit:
                                    break
            except Exception:
                pass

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
                            max_h_map.setdefault(rid_c, self._expected_max_hour(rid_c))
                if found:
                    found.sort(reverse=True)
                    found = found[:limit]

            if not found:
                if self._available_runs:
                    return list(self._available_runs[:limit])
                if self._active_run:
                    return [self._active_run]
                raise RuntimeError("Kein vollständiger DWD-AICON-Lauf verfügbar.")

            # Bevorzuge als Standard-Lauf den neuesten 180h-Lauf (00Z/12Z), falls vorhanden
            best_default = next((r for r in found if max_h_map.get(r, 0) >= 180), found[0])
            if self._active_run and self._active_run != best_default and best_default not in self._available_runs:
                self._clear_mem_caches(keep_run_id=best_default)
            self._available_runs = list(found)
            self._run_max_hours = max_h_map
            self._active_run = best_default
            self._active_run_checked_at = time.time()
            desc = ", ".join(f"{r} ({max_h_map.get(r, 120)}h)" for r in found)
            print(f"[AICON] Verfügbare Läufe ({len(found)}): {desc}", flush=True)
            return list(found[:limit])

    def find_latest_complete_run(self, force: bool = False, prefer_180h: bool = True) -> str:
        avail = self.list_complete_runs(force=force, limit=AICON_MAX_AVAILABLE_RUNS)
        if prefer_180h:
            for r in avail:
                if self.get_run_max_hour(r) >= 180:
                    return r
        return avail[0]

    def _run_dir(self, run_id: str, create: bool = True) -> pathlib.Path:
        d = self.cache_dir / base_mod.run_to_slug(run_id)
        if create:
            d.mkdir(parents=True, exist_ok=True)
        return d

    def ensure_grid_cache(self) -> Dict[str, np.ndarray]:
        with self._grid_lock:
            if self._grid is not None:
                return self._grid
            if self.grid_cache_path.exists():
                with np.load(self.grid_cache_path) as z:
                    self._grid = {k: z[k] for k in z.files}
                return self._grid

            print("[AICON] Erzeuge einmaligen Europa-Gitter-Cache aus ICON-Global-Koordinaten...", flush=True)
            url_r = f"{DWD_NWP_BASE}/icon/p/CLAT/r/"
            html = base_mod.http_get_bytes(url_r, timeout=15).decode("utf-8", "replace")
            icon_runs = sorted(
                [urllib.parse.unquote(x).strip("/") for x in re.findall(r'href="([^"]+/)"', html) if "T" in x],
                reverse=True,
            )
            if not icon_runs:
                raise RuntimeError("Keine ICON-Global-Koordinaten (CLAT/CLON) beim DWD gefunden.")
            r_enc = urllib.parse.quote(icon_runs[0], safe="")

            def _fetch_decode(url: str) -> np.ndarray:
                return base_mod.decode_grib_message(base_mod.http_get_bytes(url, timeout=35))

            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                f_lat = pool.submit(_fetch_decode, f"{DWD_NWP_BASE}/icon/p/CLAT/r/{r_enc}/s/PT000H00M.grib2")
                f_lon = pool.submit(_fetch_decode, f"{DWD_NWP_BASE}/icon/p/CLON/r/{r_enc}/s/PT000H00M.grib2")
                f_hs = pool.submit(_fetch_decode, f"{DWD_NWP_BASE}/icon/p/HSURF/r/{r_enc}/s/PT000H00M.grib2")
                f_fl = pool.submit(_fetch_decode, f"{DWD_NWP_BASE}/icon/p/FR_LAND/r/{r_enc}/s/PT000H00M.grib2")
                clat, clon, hsurf_g, frland_g = f_lat.result(), f_lon.result(), f_hs.result(), f_fl.result()

            box = np.isfinite(clat) & np.isfinite(clon) & (clat >= EU_LAT_MIN - 1.2) & (clat <= EU_LAT_MAX + 1.2) & (clon >= EU_LON_MIN - 1.5) & (clon <= EU_LON_MAX + 1.5)
            bidx = np.flatnonzero(box)
            cos_ref = math.cos(math.radians(EU_REF_LAT))
            tree = cKDTree(np.column_stack([clat[bidx], clon[bidx] * cos_ref]))
            lat2d, lon2d = np.meshgrid(AICON_LATS, AICON_LONS, indexing="ij")
            dist, nn = tree.query(np.column_stack([lat2d.ravel(), lon2d.ravel() * cos_ref]), workers=min(4, os.cpu_count() or 2))
            det_idx = bidx[nn].reshape(AICON_NY, AICON_NX).astype(np.int32)
            det_valid = dist.reshape(AICON_NY, AICON_NX) <= 0.35
            hsurf_grid = np.where(det_valid, hsurf_g[det_idx], np.nan).astype(np.float32)
            fr_land_grid = np.where(det_valid, frland_g[det_idx], 0.0).astype(np.float32)

            grid = {
                "det_idx": det_idx,
                "det_valid": det_valid,
                "hsurf_grid": hsurf_grid,
                "fr_land_grid": fr_land_grid,
            }
            tmp = self.grid_cache_path.with_name(
                f"{self.grid_cache_path.stem}.{os.getpid()}.{threading.get_ident()}.tmp.npz"
            )
            try:
                np.savez_compressed(tmp, **grid)
                os.replace(tmp, self.grid_cache_path)
            except BaseException:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            self._grid = grid
            print(f"[AICON] Gitter-Cache gespeichert: {AICON_NY}x{AICON_NX}", flush=True)
            return grid

    # ---------------- Hilfsfunktionen für Cache & Abruf ----------------

    @staticmethod
    def _temp24h_sub_hours(hour: int) -> List[int]:
        h = int(hour)
        if h <= 0:
            return [0]
        return [k for k in range(max(0, h - 24), h + 1, AICON_STEP_H)]

    def _det_path(self, run_id: str, cache_key: str, hour: int) -> pathlib.Path:
        return self._run_dir(run_id) / f"det_{cache_key}_h{int(hour):03d}.npy"

    def _fetch_surface_raw(
        self,
        run_id: str,
        dwd_param: str,
        hour: int,
        cancel_event: Optional[threading.Event] = None,
    ) -> np.ndarray:
        grid = self.ensure_grid_cache()
        r_enc = urllib.parse.quote(run_id, safe="")
        url = f"{DWD_NWP_BASE}/aicon/p/{dwd_param}/r/{r_enc}/s/PT{int(hour):03d}H00M.grib2"
        raw = base_mod.http_get_bytes(url, timeout=30, retries=3, cancel_event=cancel_event)
        return base_mod.decode_grib_message_indexed(raw, grid["det_idx"], grid["det_valid"])

    def _fetch_level_raw(
        self,
        run_id: str,
        dwd_param: str,
        level: int,
        hour: int,
        cancel_event: Optional[threading.Event] = None,
    ) -> np.ndarray:
        grid = self.ensure_grid_cache()
        r_enc = urllib.parse.quote(run_id, safe="")
        url = f"{DWD_NWP_BASE}/aicon/p/{dwd_param}/lvt1/150/lv1/{int(level)}/r/{r_enc}/s/PT{int(hour):03d}H00M.grib2"
        raw = base_mod.http_get_bytes(url, timeout=30, retries=3, cancel_event=cancel_event)
        return base_mod.decode_grib_message_indexed(raw, grid["det_idx"], grid["det_valid"])

    def is_det_cached(self, run_id: str, param: str, hour: int, files_set: Optional[set] = None) -> bool:
        h = int(hour)
        if (param in ("tot_prec", "snow_prec") or param in AICON_SNOW_WINDOWS) and h == 0:
            return True
        if param in AICON_PREC_WINDOWS:
            if h == 0:
                return True
            prev_h = max(0, h - AICON_PREC_WINDOWS[param])
            return self.is_det_cached(run_id, "tot_prec", h, files_set=files_set) and self.is_det_cached(run_id, "tot_prec", prev_h, files_set=files_set)
        if param in ("tmax24h", "tmin24h"):
            return all(self.is_det_cached(run_id, "t2m", sh, files_set=files_set) for sh in self._temp24h_sub_hours(h))

        def _has(ck: str, hh: int) -> bool:
            if files_set is not None:
                return f"det_{ck}_h{int(hh):03d}.npy" in files_set
            return (self._run_dir(run_id, create=False) / f"det_{ck}_h{int(hh):03d}.npy").exists()

        if param == "gust3h":
            return _has("GUST_10M", h)
        if param == "gust6h":
            if h <= 0:
                return _has("GUST_10M", 0)
            return _has("GUST_10M", h) and _has("GUST_10M", max(0, h - 3))
        if param == "gust24h":
            return all(_has("GUST_10M", sh) for sh in self._temp24h_sub_hours(h))
        if param in AICON_SNOW_WINDOWS:
            win = AICON_SNOW_WINDOWS[param]
            subs = [k for k in range(max(3, h - win + 3), h + 1, 3)]
            return bool(subs) and all(_has("SNOW_3H", k) for k in subs)
        if param == "snow_prec":
            subs = list(range(3, h + 1, 3))
            return bool(subs) and all(_has("SNOW_3H", k) for k in subs)
        if param not in AICON_PARAM_CONFIG:
            return False
        ck = AICON_PARAM_CONFIG[param]["cache_key"]
        return _has(ck, h)

    def _ensure_snow_3h_hours(
        self,
        run_id: str,
        sub_hours: Sequence[int],
        enforce_cache: bool = True,
        progress_cb: Optional[Callable[[int], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> Dict[int, np.ndarray]:
        req = sorted({int(sh) for sh in sub_hours if int(sh) >= 3 and int(sh) % 3 == 0})
        out: Dict[int, np.ndarray] = {}
        missing: List[int] = []
        for sh in req:
            mem = self._get_det_mem(run_id, "snow3h", sh)
            if mem is not None:
                out[sh] = mem
            else:
                p = self._det_path(run_id, "SNOW_3H", sh)
                if p.exists():
                    arr = base_mod._safe_load_npy(p)
                    if arr is not None:
                        self._put_det_mem(run_id, "snow3h", sh, arr)
                        out[sh] = arr
                    else:
                        missing.append(sh)
                else:
                    missing.append(sh)
        if not missing:
            return out

        lock = self._get_lock(f"aicon:snow3h:{run_id}")
        base_mod._acquire_lock_cancellable(lock, cancel_event)
        try:
            still_missing: List[int] = []
            for sh in missing:
                p = self._det_path(run_id, "SNOW_3H", sh)
                if p.exists():
                    arr = base_mod._safe_load_npy(p)
                    if arr is not None:
                        self._put_det_mem(run_id, "snow3h", sh, arr)
                        out[sh] = arr
                    else:
                        still_missing.append(sh)
                else:
                    still_missing.append(sh)
            if not still_missing:
                return out

            needed_t = sorted({sh for sh in still_missing} | {sh - 3 for sh in still_missing})
            needed_tp = sorted({sh for sh in still_missing} | {sh - 3 for sh in still_missing if sh > 3})
            zeros = np.zeros((AICON_NY, AICON_NX), dtype=np.float32)

            # Lade T_2M, TOT_PREC (mit Cache-Wiederverwendung) & RELHUM_2M (mit LRU-Cache) parallel
            tp_map: Dict[int, np.ndarray] = {0: zeros}
            t_map: Dict[int, np.ndarray] = {}
            rh_map: Dict[int, np.ndarray] = {}

            tasks: List[Tuple[str, int]] = []
            for k in needed_tp:
                if self.is_det_cached(run_id, "tot_prec", k):
                    tp_map[k] = self.get_det_grid(run_id, "tot_prec", k, enforce_cache=False)
                else:
                    tasks.append(("tp", k))
            for k in needed_t:
                if self.is_det_cached(run_id, "t2m", k):
                    t_map[k] = self.get_det_grid(run_id, "t2m", k, enforce_cache=False)
                else:
                    tasks.append(("t2m", k))
                rh_hit = self._get_rh_mem(run_id, k)
                if rh_hit is not None:
                    rh_map[k] = rh_hit
                else:
                    tasks.append(("rh", k))

            def _do(kind: str, k: int) -> Tuple[str, int, np.ndarray]:
                if kind == "tp":
                    return kind, k, self.get_det_grid(run_id, "tot_prec", k, enforce_cache=False, cancel_event=cancel_event)
                if kind == "t2m":
                    return kind, k, self.get_det_grid(run_id, "t2m", k, enforce_cache=False, cancel_event=cancel_event)
                arr_rh = self._fetch_surface_raw(run_id, "RELHUM_2M", k, cancel_event=cancel_event)
                self._put_rh_mem(run_id, k, arr_rh)
                return kind, k, arr_rh

            if tasks:
                pool = concurrent.futures.ThreadPoolExecutor(max_workers=min(12, len(tasks)))
                cancelled = False
                futs = [pool.submit(_do, kind, k) for kind, k in tasks]
                try:
                    for fut in base_mod._iter_completed_cancellable(futs, cancel_event):
                        kind, k, arr = fut.result()
                        if kind == "tp":
                            tp_map[k] = arr
                        elif kind == "t2m":
                            t_map[k] = arr
                        else:
                            rh_map[k] = arr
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
                    base_mod._shutdown_pool(pool, cancel_event, cancelled)

            for sh in still_missing:
                dp = np.maximum(np.float32(0.0), tp_map[sh] - tp_map[sh - 3])
                tw0 = _wet_bulb_stull(t_map[sh - 3], rh_map[sh - 3])
                tw1 = _wet_bulb_stull(t_map[sh], rh_map[sh])
                tw = np.float32(0.5) * (tw0 + tw1)
                f_snow = np.float32(1.0) / (np.float32(1.0) + np.exp(np.clip((tw - np.float32(0.6)) / np.float32(0.35), np.float32(-20.0), np.float32(20.0))))
                s3 = np.where(np.isfinite(dp) & np.isfinite(tw), dp * f_snow, np.nan).astype(np.float32)
                _atomic_save_npy(self._det_path(run_id, "SNOW_3H", sh), s3)
                self._put_det_mem(run_id, "snow3h", sh, s3)
                out[sh] = s3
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
        max_h = self.get_run_max_hour(run_id)
        if h < 0 or h > max_h or h % AICON_STEP_H != 0:
            raise ValueError(f"AICON-Lauf {run_id} unterstützt 3h-Schritte von 0 bis {max_h}h (angefragt: +{h}h).")

        if (param in ("tot_prec", "snow_prec") or param in AICON_SNOW_WINDOWS) and h == 0:
            grid = self.ensure_grid_cache()
            return np.where(grid["det_valid"], 0.0, np.nan).astype(np.float32)

        if param in AICON_PREC_WINDOWS:
            if h == 0:
                grid = self.ensure_grid_cache()
                return np.where(grid["det_valid"], 0.0, np.nan).astype(np.float32)
            prev_h = max(0, h - AICON_PREC_WINDOWS[param])
            cur = self.get_det_grid(run_id, "tot_prec", h, enforce_cache=enforce_cache, cancel_event=cancel_event)
            if prev_h == 0:
                return cur
            prev = self.get_det_grid(run_id, "tot_prec", prev_h, enforce_cache=enforce_cache, cancel_event=cancel_event)
            return np.where(np.isfinite(cur) & np.isfinite(prev), np.maximum(0.0, cur - prev), np.nan).astype(np.float32)

        if param in ("tmax24h", "tmin24h"):
            subs = self._temp24h_sub_hours(h)
            missing_subs = [sh for sh in subs if not self.is_det_cached(run_id, "t2m", sh)]
            if len(missing_subs) > 1:
                pool = concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(missing_subs)))
                cancelled = False
                futs = [pool.submit(self.get_det_grid, run_id, "t2m", sh, False, cancel_event) for sh in missing_subs]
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
                    base_mod._shutdown_pool(pool, cancel_event, cancelled)
                if enforce_cache:
                    self.enforce_cache_limit(keep_run_id=run_id)
            arrs = [self.get_det_grid(run_id, "t2m", sh, enforce_cache=enforce_cache, cancel_event=cancel_event) for sh in subs]
            stacked = np.stack(arrs, axis=0)
            return (np.nanmax(stacked, axis=0) if param == "tmax24h" else np.nanmin(stacked, axis=0)).astype(np.float32)

        if param == "snow3h":
            return self._ensure_snow_3h_hours(run_id, [h], enforce_cache=enforce_cache, cancel_event=cancel_event)[h]

        if param == "snow_prec" or param in AICON_SNOW_WINDOWS:
            if param in AICON_SNOW_WINDOWS:
                win = AICON_SNOW_WINDOWS[param]
                subs = [k for k in range(max(3, h - win + 3), h + 1, 3)]
            else:
                subs = list(range(3, h + 1, 3))
            blocks = self._ensure_snow_3h_hours(run_id, subs, enforce_cache=enforce_cache, cancel_event=cancel_event)
            grid = self.ensure_grid_cache()
            total = np.zeros((AICON_NY, AICON_NX), dtype=np.float32)
            for sh in subs:
                total = total + np.nan_to_num(blocks[sh], nan=0.0)
            return np.where(grid["det_valid"], total, np.nan).astype(np.float32)

        if param == "gust6h":
            if h <= 0:
                return self.get_det_grid(run_id, "gust3h", 0, enforce_cache=enforce_cache, cancel_event=cancel_event)
            subs = [max(0, h - 3), h]
            missing_subs = [sh for sh in subs if not self.is_det_cached(run_id, "gust3h", sh)]
            if len(missing_subs) > 1:
                pool = concurrent.futures.ThreadPoolExecutor(max_workers=2)
                cancelled = False
                futs = [pool.submit(self.get_det_grid, run_id, "gust3h", sh, False, cancel_event) for sh in missing_subs]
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
                    base_mod._shutdown_pool(pool, cancel_event, cancelled)
                if enforce_cache:
                    self.enforce_cache_limit(keep_run_id=run_id)
            a0 = self.get_det_grid(run_id, "gust3h", subs[0], enforce_cache=enforce_cache, cancel_event=cancel_event)
            a1 = self.get_det_grid(run_id, "gust3h", subs[1], enforce_cache=enforce_cache, cancel_event=cancel_event)
            return np.fmax(a0, a1).astype(np.float32)

        if param == "gust24h":
            subs = self._temp24h_sub_hours(h)
            missing_subs = [sh for sh in subs if not self.is_det_cached(run_id, "gust3h", sh)]
            if len(missing_subs) > 1:
                pool = concurrent.futures.ThreadPoolExecutor(max_workers=min(3, len(missing_subs)))
                cancelled = False
                futs = [pool.submit(self.get_det_grid, run_id, "gust3h", sh, False, cancel_event) for sh in missing_subs]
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
                    base_mod._shutdown_pool(pool, cancel_event, cancelled)
                if enforce_cache:
                    self.enforce_cache_limit(keep_run_id=run_id)
            arrs = [self.get_det_grid(run_id, "gust3h", sh, enforce_cache=enforce_cache, cancel_event=cancel_event) for sh in subs]
            return np.fmax.reduce(arrs).astype(np.float32)

        if param != "gust3h" and param not in AICON_PARAM_CONFIG:
            raise ValueError(f"Unbekannter AICON-Parameter: {param}")

        mem = self._get_det_mem(run_id, param, h)
        if mem is not None:
            return mem

        ck = "GUST_10M" if param == "gust3h" else AICON_PARAM_CONFIG[param]["cache_key"]
        path = self._det_path(run_id, ck, h)
        if path.exists():
            arr = base_mod._safe_load_npy(path)
            if arr is not None:
                self._put_det_mem(run_id, param, h, arr)
                return arr

        lock = self._get_lock(f"aicon:det:{run_id}:{ck}:{h}")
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

            grid = self.ensure_grid_cache()
            if param == "t2m":
                raw = self._fetch_surface_raw(run_id, "T_2M", h, cancel_event=cancel_event)
                arr = (raw - np.float32(273.15)).astype(np.float32)
            elif param == "tot_prec":
                raw = self._fetch_surface_raw(run_id, "TOT_PREC", h, cancel_event=cancel_event)
                arr = np.where(np.isfinite(raw) & (raw < 0.0), 0.0, raw).astype(np.float32)
            elif param == "pmsl":
                if h == 0:
                    t20_cached = (
                        self.get_det_grid(run_id, "t2m", 0, enforce_cache=False, cancel_event=cancel_event)
                        if self.is_det_cached(run_id, "t2m", 0)
                        else None
                    )
                    if t20_cached is not None:
                        ps0 = self._fetch_surface_raw(run_id, "PS", 0, cancel_event)
                        t20 = (t20_cached + np.float32(273.15)).astype(np.float32)
                    else:
                        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                            fps = pool.submit(self._fetch_surface_raw, run_id, "PS", 0, cancel_event)
                            ft2 = pool.submit(self._fetch_surface_raw, run_id, "T_2M", 0, cancel_event)
                            ps0, t20 = fps.result(), ft2.result()
                    hs = np.where(np.isfinite(grid["hsurf_grid"]), grid["hsurf_grid"], 0.0).astype(np.float32)
                    t_mean = np.maximum(np.float32(200.0), t20 + np.float32(0.00325) * hs)
                    arr = ((ps0 * np.exp((np.float32(9.80665) * hs) / (np.float32(287.05) * t_mean))) / np.float32(100.0)).astype(np.float32)
                else:
                    raw = self._fetch_surface_raw(run_id, "PMSL", h, cancel_event=cancel_event)
                    arr = (raw / np.float32(100.0)).astype(np.float32)
            elif param == "wind10m":
                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                    fu = pool.submit(self._fetch_surface_raw, run_id, "U_10M", h, cancel_event)
                    fv = pool.submit(self._fetch_surface_raw, run_id, "V_10M", h, cancel_event)
                    u10, v10 = fu.result(), fv.result()
                arr = (np.hypot(u10, v10) * np.float32(3.6)).astype(np.float32)
            elif param == "gust3h":
                with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
                    fu10 = pool.submit(self._fetch_surface_raw, run_id, "U_10M", h, cancel_event)
                    fv10 = pool.submit(self._fetch_surface_raw, run_id, "V_10M", h, cancel_event)
                    fu13 = pool.submit(self._fetch_level_raw, run_id, "U", 13, h, cancel_event)
                    fv13 = pool.submit(self._fetch_level_raw, run_id, "V", 13, h, cancel_event)
                    fu12 = pool.submit(self._fetch_level_raw, run_id, "U", 12, h, cancel_event)
                    fv12 = pool.submit(self._fetch_level_raw, run_id, "V", 12, h, cancel_event)
                    u10, v10, u13, v13, u12, v12 = fu10.result(), fv10.result(), fu13.result(), fv13.result(), fu12.result(), fv12.result()
                is_land = grid["fr_land_grid"] >= 0.5
                arr, w10_arr = _derive_aicon_gust_kmh(u10, v10, u13, v13, u12, v12, is_land)
                w10_path = self._det_path(run_id, "WIND_10M", h)
                if not w10_path.exists():
                    _atomic_save_npy(w10_path, w10_arr)
                    self._put_det_mem(run_id, "wind10m", h, w10_arr)
            else:
                raise ValueError(f"Unbekannter AICON-Parameter: {param}")

            _atomic_save_npy(path, arr)
            self._put_det_mem(run_id, param, h, arr)
            if enforce_cache:
                self.enforce_cache_limit(keep_run_id=run_id)
            return arr
        finally:
            lock.release()

    # ---------------- Layer, Konturen & Lauf-Differenzen ----------------

    def compute_layer(
        self,
        run_id: str,
        param: str,
        hour: int,
        vmin: Optional[float] = None,
        vmax: Optional[float] = None,
        cutoff: Optional[float] = None,
        palette: str = "default",
        step: Optional[float] = None,
    ) -> Tuple[np.ndarray, Dict[str, Any], Optional[float], Optional[List[Tuple[float, float, int, int, int, int]]]]:
        if param not in AICON_PARAM_CONFIG:
            raise ValueError(f"Unbekannter AICON-Parameter: {param}")
        field = self.get_det_grid(run_id, param, hour)
        legend, eff_cutoff, bins = _build_legend_and_bins(
            param=param, vmin=vmin, vmax=vmax, cutoff=cutoff, palette=palette, step=step
        )
        return field.astype(np.float32), legend, eff_cutoff, bins

    def render_overlay_png(
        self,
        run_id: str,
        param: str,
        hour: int,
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
            run_id, "base", param, int(hour),
            round(float(vmin), 3) if vmin is not None else None,
            round(float(vmax), 3) if vmax is not None else None,
            round(float(cutoff), 3) if cutoff is not None else None,
            palette or "default",
            round(float(step), 3) if step is not None else None,
            bbox_key, rw, rh,
        )
        with self._mem_lock:
            hit = self._overlay_png_cache.get(okey)
            if hit is not None:
                self._overlay_png_cache.move_to_end(okey)
                return hit

        field, legend, eff_cutoff, bins = self.compute_layer(
            run_id=run_id, param=param, hour=hour, vmin=vmin, vmax=vmax, cutoff=cutoff, palette=palette, step=step
        )
        if bins is not None:
            clamp_low = legend.get("palette", "default") != "prec_meteo" and param not in ("gust6h", "gust24h", "wind10m")
            field_hi = base_mod.resample_field_bbox(field, fx0, fy0, fx1, fy1, rw, rh)
            rgba_hi = base_mod.apply_discrete_bins_rgba(field_hi, bins, cutoff=eff_cutoff, clamp_low=clamp_low)
        else:
            rgba = base_mod.apply_colormap_rgba(field, legend["stops"], cutoff=eff_cutoff)
            img_tmp = base_mod.resample_rgba_bbox(rgba, fx0, fy0, fx1, fy1, rw, rh)
            rgba_hi = np.asarray(img_tmp, dtype=np.uint8).copy()

        img = Image.fromarray(rgba_hi, mode="RGBA")
        buf = io.BytesIO()
        img.save(buf, format="PNG", compress_level=1)
        result = (buf.getvalue(), legend)
        with self._mem_lock:
            self._overlay_png_cache[okey] = result
            self._overlay_png_cache.move_to_end(okey)
            while len(self._overlay_png_cache) > 160:
                self._overlay_png_cache.popitem(last=False)
        return result

    def render_contours_png(
        self,
        run_id: str,
        param: str,
        hour: int,
        bbox: Optional[Tuple[float, float, float, float]] = None,
        out_w: int = 1000,
        scale: float = 1.0,
    ) -> bytes:
        if param not in ("t2m", "tmax24h", "tmin24h", "tot_prec", "prec3h", "prec6h", "prec12h", "prec24h", "prec48h", "gust6h", "gust24h", "wind10m", "pmsl"):
            return base_mod._EMPTY_PNG_1X1

        sc = max(0.5, min(2.5, float(scale)))
        fx0, fy0, fx1, fy1, is_full = eu_mod.eu_parse_bbox_fractions(bbox)
        rw, rh = eu_mod.eu_compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if is_full else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        ckey = (run_id, param, int(hour), bbox_key, rw, rh, round(sc, 2))
        with self._mem_lock:
            hit = self._contour_png_cache.get(ckey)
            if hit is not None:
                self._contour_png_cache.move_to_end(ckey)
                return hit

        field, _leg, _cut, _bins = self.compute_layer(run_id, param, hour)
        png_out = base_mod.render_scalar_contours_from_field(self._mpl_lock, field, param, fx0, fy0, fx1, fy1, rw, rh, sigma=1.15, scale=sc)
        with self._mem_lock:
            self._contour_png_cache[ckey] = png_out
            self._contour_png_cache.move_to_end(ckey)
            while len(self._contour_png_cache) > 256:
                self._contour_png_cache.popitem(last=False)
        return png_out

    def _get_aligned_field(self, run_id: str, param: str, hour: int, align_start_h: int = 0) -> np.ndarray:
        if align_start_h > 0 and param in ("tot_prec", "snow_prec"):
            cur = self.get_det_grid(run_id, param, hour)
            base = self.get_det_grid(run_id, param, align_start_h)
            return np.where(np.isfinite(cur) & np.isfinite(base), np.maximum(0.0, cur - base), np.nan).astype(np.float32)
        return self.get_det_grid(run_id, param, hour)

    def compute_diff_layer(
        self,
        run_id: str,
        ref_run_id: str,
        param: str,
        hour: int,
        vmin: Optional[float] = None,
        vmax: Optional[float] = None,
        cutoff: Optional[float] = None,
        palette: str = "default",
    ) -> Tuple[np.ndarray, Dict[str, Any], float]:
        if param not in AICON_PARAM_CONFIG:
            raise ValueError(f"Unbekannter AICON-Parameter: {param}")
        cfg = AICON_PARAM_CONFIG[param]
        ref_max = self.get_run_max_hour(ref_run_id)
        ref_hour, delta_h = base_mod.compute_ref_hour(run_id, ref_run_id, hour, ref_max)
        if ref_hour is None or ref_hour % AICON_STEP_H != 0:
            raise ValueError(
                f"Zielzeitpunkt +{hour}h liegt im Vergleichslauf {base_mod.format_run_short(ref_run_id)} außerhalb des 0–{ref_max}h-Horizonts."
            )
        align_b = delta_h if (delta_h > 0 and param in ("tot_prec", "snow_prec") and delta_h <= ref_hour and delta_h % 3 == 0) else 0
        align_a = (-delta_h) if (delta_h < 0 and param in ("tot_prec", "snow_prec") and (-delta_h) <= hour and (-delta_h) % 3 == 0) else 0
        field_a = self._get_aligned_field(run_id, param, hour, align_start_h=align_a)
        field_b = self._get_aligned_field(ref_run_id, param, ref_hour, align_start_h=align_b)
        diff = np.where(np.isfinite(field_a) & np.isfinite(field_b), field_a - field_b, np.nan).astype(np.float32)

        legend, eff_cut, _stops = base_mod.build_diff_legend_payload(
            param=param,
            label=cfg["label"],
            unit=cfg["unit"],
            mode="det",
            threshold=cfg["default_threshold"],
            op=cfg["default_op"],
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
            run_id, "diff", ref_run_id, param, int(hour),
            round(float(vmin), 3) if vmin is not None else None,
            round(float(vmax), 3) if vmax is not None else None,
            round(float(cutoff), 3) if cutoff is not None else None,
            palette or "default",
            bbox_key, rw, rh,
        )
        with self._mem_lock:
            hit = self._overlay_png_cache.get(okey)
            if hit is not None:
                self._overlay_png_cache.move_to_end(okey)
                return hit

        diff, legend, eff_cut = self.compute_diff_layer(
            run_id=run_id, ref_run_id=ref_run_id, param=param, hour=hour, vmin=vmin, vmax=vmax, cutoff=cutoff, palette=palette
        )
        rgba = base_mod.apply_colormap_rgba(diff, legend["stops"], cutoff=eff_cut, symmetric_cutoff=True)
        img_tmp = base_mod.resample_rgba_bbox(rgba, fx0, fy0, fx1, fy1, rw, rh)
        buf = io.BytesIO()
        img_tmp.save(buf, format="PNG", compress_level=1)
        result = (buf.getvalue(), legend)
        with self._mem_lock:
            self._overlay_png_cache[okey] = result
            self._overlay_png_cache.move_to_end(okey)
            while len(self._overlay_png_cache) > 160:
                self._overlay_png_cache.popitem(last=False)
        return result

    def render_diff_contours_png(
        self,
        run_id: str,
        ref_run_id: str,
        param: str,
        hour: int,
        bbox: Optional[Tuple[float, float, float, float]] = None,
        out_w: int = 1000,
        scale: float = 1.0,
    ) -> bytes:
        sc = max(0.5, min(2.5, float(scale)))
        fx0, fy0, fx1, fy1, is_full = eu_mod.eu_parse_bbox_fractions(bbox)
        rw, rh = eu_mod.eu_compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if is_full else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        ckey = ("diff", run_id, ref_run_id, param, int(hour), bbox_key, rw, rh, round(sc, 2))
        with self._mem_lock:
            hit = self._contour_png_cache.get(ckey)
            if hit is not None:
                self._contour_png_cache.move_to_end(ckey)
                return hit

        diff, legend, _cut = self.compute_diff_layer(run_id=run_id, ref_run_id=ref_run_id, param=param, hour=hour)
        diff_f = diff.astype(np.float32, copy=False)
        valid = np.isfinite(diff_f)
        if not np.any(valid):
            return base_mod._EMPTY_PNG_1X1

        sigma = 1.15
        if bool(valid.all()):
            sm = gaussian_filter(diff_f, sigma=sigma)
        else:
            w = gaussian_filter(valid.astype(np.float32), sigma=sigma)
            filled = np.where(valid, diff_f, 0.0).astype(np.float32)
            sm = np.where(w > 0.5, gaussian_filter(filled, sigma=sigma) / np.maximum(w, 1e-6), np.nan)
        fmin, fmax = float(np.nanmin(sm)), float(np.nanmax(sm))
        neg_lv, pos_lv = base_mod.diff_contour_levels(param, "det", float(legend["vmax"]))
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
        vmin: Optional[float] = None,
        vmax: Optional[float] = None,
        cutoff: Optional[float] = None,
        palette: str = "default",
        step: Optional[float] = None,
    ) -> Tuple[np.ndarray, Dict[str, Any], Optional[float], Optional[List[Tuple[float, float, int, int, int, int]]]]:
        """Berechnet das laufübergreifende Mittel über `run_id` und `ref_run_ids` (AICON Det)."""
        if param not in AICON_PARAM_CONFIG:
            raise ValueError(f"Unbekannter AICON-Parameter: {param}")
        cfg = AICON_PARAM_CONFIG[param]

        all_runs: List[str] = [run_id]
        for r in ref_run_ids:
            rs = str(r or "").strip()
            if rs and rs not in all_runs and len(all_runs) < 5:
                all_runs.append(rs)

        valid_entries: List[Tuple[str, int, dt.datetime]] = []
        skipped_runs: List[str] = []
        for rid in all_runs:
            rmax = self.get_run_max_hour(rid)
            rh, _dh = base_mod.compute_ref_hour(run_id, rid, hour, rmax)
            if rh is None or rh % AICON_STEP_H != 0:
                skipped_runs.append(rid)
                continue
            valid_entries.append((rid, rh, base_mod.parse_run_dt(rid)))

        if not valid_entries:
            raise ValueError(f"Keiner der gewählten AICON-Läufe deckt den Zielzeitpunkt +{hour}h ab.")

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
                if 0 < cand <= rh and cand % AICON_STEP_H == 0:
                    align_h = cand
                    aligned_any = True
            fields.append(self._get_aligned_field(rid, param, rh, align_start_h=align_h))
            used_runs.append(rid)

        mean_field = base_mod.compute_nanmean_fields(fields)
        legend, eff_cutoff, bins = _build_legend_and_bins(
            param=param, vmin=vmin, vmax=vmax, cutoff=cutoff, palette=palette, step=step
        )
        base_mod.annotate_mean_legend(
            legend=legend,
            label=cfg["label"],
            unit=cfg["unit"],
            mode="aicon",
            threshold=cfg["default_threshold"],
            op=cfg["default_op"],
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
            run_id, "mean", runs_key, param, int(hour),
            round(float(vmin), 3) if vmin is not None else None,
            round(float(vmax), 3) if vmax is not None else None,
            round(float(cutoff), 3) if cutoff is not None else None,
            palette or "default",
            round(float(step), 3) if step is not None else None,
            bbox_key, rw, rh,
        )
        with self._mem_lock:
            hit = self._overlay_png_cache.get(okey)
            if hit is not None:
                self._overlay_png_cache.move_to_end(okey)
                return hit

        field, legend, eff_cutoff, bins = self.compute_mean_layer(
            run_id=run_id, ref_run_ids=ref_run_ids, param=param, hour=hour,
            vmin=vmin, vmax=vmax, cutoff=cutoff, palette=palette, step=step,
        )
        if bins is not None:
            clamp_low = legend.get("palette", "default") != "prec_meteo" and param not in ("gust6h", "gust24h", "wind10m")
            field_hi = base_mod.resample_field_bbox(field, fx0, fy0, fx1, fy1, rw, rh)
            rgba_hi = base_mod.apply_discrete_bins_rgba(field_hi, bins, cutoff=eff_cutoff, clamp_low=clamp_low)
        else:
            rgba = base_mod.apply_colormap_rgba(field, legend["stops"], cutoff=eff_cutoff)
            img_tmp = base_mod.resample_rgba_bbox(rgba, fx0, fy0, fx1, fy1, rw, rh)
            rgba_hi = np.asarray(img_tmp, dtype=np.uint8).copy()

        img = Image.fromarray(rgba_hi, mode="RGBA")
        buf = io.BytesIO()
        img.save(buf, format="PNG", compress_level=1)
        result = (buf.getvalue(), legend)
        with self._mem_lock:
            self._overlay_png_cache[okey] = result
            self._overlay_png_cache.move_to_end(okey)
            while len(self._overlay_png_cache) > 160:
                self._overlay_png_cache.popitem(last=False)
        return result

    def render_mean_contours_png(
        self,
        run_id: str,
        ref_run_ids: Sequence[str],
        param: str,
        hour: int,
        bbox: Optional[Tuple[float, float, float, float]] = None,
        out_w: int = 1000,
        scale: float = 1.0,
    ) -> bytes:
        if param not in ("t2m", "tmax24h", "tmin24h", "tot_prec", "prec3h", "prec6h", "prec12h", "prec24h", "prec48h", "gust6h", "gust24h", "wind10m", "pmsl"):
            return base_mod._EMPTY_PNG_1X1
        sc = max(0.5, min(2.5, float(scale)))
        fx0, fy0, fx1, fy1, is_full = eu_mod.eu_parse_bbox_fractions(bbox)
        rw, rh = eu_mod.eu_compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if is_full else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        runs_key = tuple(list(dict.fromkeys([run_id] + [str(r).strip() for r in ref_run_ids if str(r or "").strip()]))[:5])
        ckey = ("mean", runs_key, param, int(hour), bbox_key, rw, rh, round(sc, 2))
        with self._mem_lock:
            hit = self._contour_png_cache.get(ckey)
            if hit is not None:
                self._contour_png_cache.move_to_end(ckey)
                return hit

        field, _leg, _cut, _bins = self.compute_mean_layer(
            run_id=run_id, ref_run_ids=ref_run_ids, param=param, hour=hour
        )
        png_out = base_mod.render_scalar_contours_from_field(self._mpl_lock, field, param, fx0, fy0, fx1, fy1, rw, rh, sigma=1.15, scale=sc)
        with self._mem_lock:
            self._contour_png_cache[ckey] = png_out
            self._contour_png_cache.move_to_end(ckey)
            while len(self._contour_png_cache) > 256:
                self._contour_png_cache.popitem(last=False)
        return png_out

    # ---------------- Kombi-Lauf (Multi-Run Det) ----------------

    def compute_merged_layer(
        self,
        run_id: str,
        merge_run_ids: Sequence[str],
        param: str,
        hour: int,
        vmin: Optional[float] = None,
        vmax: Optional[float] = None,
        cutoff: Optional[float] = None,
        palette: str = "default",
        step: Optional[float] = None,
    ) -> Tuple[np.ndarray, Dict[str, Any], Optional[float], Optional[List[Tuple[float, float, int, int, int, int]]]]:
        if param not in AICON_PARAM_CONFIG:
            raise ValueError(f"Unbekannter AICON-Parameter: {param}")
        cfg = AICON_PARAM_CONFIG[param]
        all_runs, common_start_dt, ov_min_h, ov_max_h = base_mod.compute_merge_overlap(
            run_id, merge_run_ids, self.get_run_max_hour
        )
        if ov_max_h < ov_min_h:
            raise ValueError("Die gewählten AICON-Läufe haben keinen gemeinsamen Überlappungszeitraum.")
        if int(hour) < ov_min_h or int(hour) > ov_max_h:
            raise ValueError(f"Zielzeitpunkt +{hour}h liegt außerhalb des gemeinsamen Zeitfensters (+{ov_min_h}..+{ov_max_h}h).")

        need_align = param in ("tot_prec", "snow_prec") and len(all_runs) > 1
        newest_rid = max(all_runs, key=lambda r: base_mod.parse_run_dt(r))
        aligned_from: Optional[str] = None
        fields: List[np.ndarray] = []
        for rid in all_runs:
            rmax = self.get_run_max_hour(rid)
            rh, _dh = base_mod.compute_ref_hour(run_id, rid, hour, rmax)
            if rh is None or rh % AICON_STEP_H != 0:
                raise ValueError(f"Zielzeitpunkt +{hour}h ist im AICON-Lauf {base_mod.format_run_short(rid)} nicht verfügbar.")
            align_h = 0
            if need_align:
                cand = int(round((common_start_dt - base_mod.parse_run_dt(rid)).total_seconds() / 3600.0))
                if 0 < cand <= rh and cand % AICON_STEP_H == 0:
                    align_h = cand
                    aligned_from = newest_rid
            if align_h > 0 and rh == align_h:
                cur = self.get_det_grid(rid, param, rh)
                fields.append(np.where(np.isfinite(cur), 0.0, np.nan).astype(np.float32))
            else:
                fields.append(self._get_aligned_field(rid, param, rh, align_start_h=align_h))

        mean_field = base_mod.compute_nanmean_fields(fields)
        legend, eff_cutoff, bins = _build_legend_and_bins(
            param=param, vmin=vmin, vmax=vmax, cutoff=cutoff, palette=palette, step=step
        )
        base_mod.annotate_merged_legend(
            legend=legend, label=cfg["label"], unit=cfg["unit"], mode="aicon",
            threshold=cfg["default_threshold"], op=cfg["default_op"],
            used_runs=all_runs, det_count=len(all_runs), eps_member_count=0,
            overlap_min_h=ov_min_h, overlap_max_h=ov_max_h, aligned_from_run=aligned_from,
        )
        return mean_field, legend, eff_cutoff, bins

    def render_merged_overlay_png(
        self,
        run_id: str,
        merge_run_ids: Sequence[str],
        param: str,
        hour: int,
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
            run_id, "merge", runs_key, param, int(hour),
            round(float(vmin), 3) if vmin is not None else None,
            round(float(vmax), 3) if vmax is not None else None,
            round(float(cutoff), 3) if cutoff is not None else None,
            palette or "default",
            round(float(step), 3) if step is not None else None,
            bbox_key, rw, rh,
        )
        with self._mem_lock:
            hit = self._overlay_png_cache.get(okey)
            if hit is not None:
                self._overlay_png_cache.move_to_end(okey)
                return hit

        field, legend, eff_cutoff, bins = self.compute_merged_layer(
            run_id=run_id, merge_run_ids=merge_run_ids, param=param, hour=hour,
            vmin=vmin, vmax=vmax, cutoff=cutoff, palette=palette, step=step,
        )
        if bins is not None:
            clamp_low = legend.get("palette", "default") != "prec_meteo" and param not in ("gust6h", "gust24h", "wind10m")
            field_hi = base_mod.resample_field_bbox(field, fx0, fy0, fx1, fy1, rw, rh)
            rgba_hi = base_mod.apply_discrete_bins_rgba(field_hi, bins, cutoff=eff_cutoff, clamp_low=clamp_low)
        else:
            rgba = base_mod.apply_colormap_rgba(field, legend["stops"], cutoff=eff_cutoff)
            img_tmp = base_mod.resample_rgba_bbox(rgba, fx0, fy0, fx1, fy1, rw, rh)
            rgba_hi = np.asarray(img_tmp, dtype=np.uint8).copy()

        img = Image.fromarray(rgba_hi, mode="RGBA")
        buf = io.BytesIO()
        img.save(buf, format="PNG", compress_level=1)
        result = (buf.getvalue(), legend)
        with self._mem_lock:
            self._overlay_png_cache[okey] = result
            self._overlay_png_cache.move_to_end(okey)
            while len(self._overlay_png_cache) > 160:
                self._overlay_png_cache.popitem(last=False)
        return result

    def render_merged_contours_png(
        self,
        run_id: str,
        merge_run_ids: Sequence[str],
        param: str,
        hour: int,
        bbox: Optional[Tuple[float, float, float, float]] = None,
        out_w: int = 1000,
        scale: float = 1.0,
    ) -> bytes:
        if param not in ("t2m", "tmax24h", "tmin24h", "tot_prec", "prec3h", "prec6h", "prec12h", "prec24h", "prec48h", "gust6h", "gust24h", "wind10m", "pmsl"):
            return base_mod._EMPTY_PNG_1X1
        sc = max(0.5, min(2.5, float(scale)))
        fx0, fy0, fx1, fy1, is_full = eu_mod.eu_parse_bbox_fractions(bbox)
        rw, rh = eu_mod.eu_compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if is_full else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        runs_key = tuple(list(dict.fromkeys([run_id] + [str(r).strip() for r in merge_run_ids if str(r or "").strip()]))[:5])
        ckey = ("merge", runs_key, param, int(hour), bbox_key, rw, rh, round(sc, 2))
        with self._mem_lock:
            hit = self._contour_png_cache.get(ckey)
            if hit is not None:
                self._contour_png_cache.move_to_end(ckey)
                return hit

        field, _leg, _cut, _bins = self.compute_merged_layer(
            run_id=run_id, merge_run_ids=merge_run_ids, param=param, hour=hour
        )
        png_out = base_mod.render_scalar_contours_from_field(self._mpl_lock, field, param, fx0, fy0, fx1, fy1, rw, rh, sigma=1.15, scale=sc)
        with self._mem_lock:
            self._contour_png_cache[ckey] = png_out
            self._contour_png_cache.move_to_end(ckey)
            while len(self._contour_png_cache) > 256:
                self._contour_png_cache.popitem(last=False)
        return png_out

    # ---------------- Metadaten & Punkt-Abfrage ----------------

    def get_cache_summary(self, run_id: str) -> Dict[str, Dict[str, List[int]]]:
        summary: Dict[str, Dict[str, List[int]]] = {}
        max_h = self.get_run_max_hour(run_id)
        u00 = base_mod.utc00_hours_for_run(run_id, max_h)
        all_h = list(range(0, max_h + 1, AICON_STEP_H))
        files_set = self._list_run_files(run_id)
        for p in AICON_PARAM_CONFIG:
            hrs = u00 if p in base_mod.PARAMS_24H else all_h
            det_h = [h for h in hrs if self.is_det_cached(run_id, p, h, files_set=files_set)]
            summary[p] = {"det": det_h, "eps": []}
        return summary

    def get_meta(self, force_run_refresh: bool = False, run_id: Optional[str] = None) -> Dict[str, Any]:
        avail = self.list_complete_runs(force=force_run_refresh, limit=AICON_MAX_AVAILABLE_RUNS)
        if run_id and run_id in avail:
            selected_run = run_id
        else:
            selected_run = next((r for r in avail if self.get_run_max_hour(r) >= 180), avail[0])
        self.ensure_grid_cache()
        run_dt = base_mod.parse_run_dt(selected_run)
        max_h = self.get_run_max_hour(selected_run)
        hours_meta = []
        for h in range(0, max_h + 1, AICON_STEP_H):
            vdt = run_dt + dt.timedelta(hours=h)
            hours_meta.append(
                {
                    "hour": h,
                    "eps_step": False,
                    "time_utc": vdt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "time_local": base_mod.format_local_dt(vdt, short=False),
                    "time_short": base_mod.format_local_dt(vdt, short=True),
                }
            )
        available_runs = []
        for i, r in enumerate(avail):
            dt_r = base_mod.parse_run_dt(r)
            mh = self.get_run_max_hour(r)
            tag = f"{mh}h" + (", aktuell" if i == 0 else "")
            available_runs.append(
                {
                    "run_id": r,
                    "label": f"{dt_r.strftime('%d.%m. %H')}Z ({tag})",
                    "run_local": base_mod.format_local_dt(dt_r, short=False),
                    "is_latest": (i == 0),
                    "max_hour": mh,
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
                "det_ny": AICON_NY,
                "det_nx": AICON_NX,
                "aspect_ratio": round(EU_ASPECT_RATIO, 5),
            },
            "eps_members": 0,
            "max_hour": max_h,
            "hours": hours_meta,
            "utc00_hours": base_mod.utc00_hours_for_run(selected_run, max_h),
            "params_24h": [p for p in AICON_PARAM_CONFIG if p in base_mod.PARAMS_24H],
            "params": AICON_PARAM_CONFIG,
            "palettes": [{"id": k, "label": v["label"]} for k, v in base_mod.CUSTOM_PALETTES.items()],
            "cities": eu_mod.EUROPE_CITIES,
            "extra_cities": base_mod.EXTRA_CITIES,
            "cached": self.get_cache_summary(selected_run),
            "cache_mb": self.get_cache_mb(),
            "max_cache_mb": MAX_CACHE_MB,
            "preload": self.get_preload_status(selected_run)["status"],
        }

    def query_point(
        self,
        run_id: str,
        param: str,
        hour: int,
        lat: float,
        lon: float,
        skip_ts: bool = False,
    ) -> Dict[str, Any]:
        if param not in AICON_PARAM_CONFIG:
            raise ValueError(f"Unbekannter AICON-Parameter: {param}")
        cfg = AICON_PARAM_CONFIG[param]
        grid = self.ensure_grid_cache()
        rd = int(np.clip(round((EU_LAT_MAX - lat) / AICON_RES), 0, AICON_NY - 1))
        cd = int(np.clip(round((lon - EU_LON_MIN) / AICON_RES), 0, AICON_NX - 1))
        snap_lat = float(AICON_LATS[rd])
        snap_lon = float(AICON_LONS[cd])
        hsurf_val = grid["hsurf_grid"][rd, cd]
        fr_land_val = grid["fr_land_grid"][rd, cd]
        decs = int(cfg.get("decimals", 1))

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
        det_val = _fmt(self.get_det_grid(run_id, param, hour)[rd, cd], nd=1 if decs == 0 else 2) if det_cached_now else None

        max_h = self.get_run_max_hour(run_id)
        timeseries: Optional[List[Dict[str, Any]]] = None
        if not skip_ts:
            run_dt = base_mod.parse_run_dt(run_id)
            ts_hours = base_mod.utc00_hours_for_run(run_id, max_h) if param in base_mod.PARAMS_24H else list(range(0, max_h + 1, AICON_STEP_H))
            timeseries = []
            for h in ts_hours:
                vdt = run_dt + dt.timedelta(hours=h)
                det_c = self.is_det_cached(run_id, param, h, files_set=files_set)
                d_pt = _fmt(self.get_det_grid(run_id, param, h)[rd, cd], nd=1 if decs == 0 else 2) if det_c else None
                timeseries.append(
                    {
                        "hour": h,
                        "time_local": base_mod.format_local_dt(vdt, short=False),
                        "time_short": base_mod.format_local_dt(vdt, short=True),
                        "det": d_pt,
                        "eps_mean": None,
                        "eps_p10": None,
                        "eps_p50": None,
                        "eps_p90": None,
                    }
                )

        return {
            "run_id": run_id,
            "max_hour": max_h,
            "param": param,
            "unit": cfg["unit"],
            "label": cfg["label"],
            "decimals": decs,
            "eps_supported": False,
            "hour": hour,
            "lat": round(snap_lat, 4),
            "lon": round(snap_lon, 4),
            "hsurf_m": _fmt(hsurf_val, nd=0 if decs == 0 else 1),
            "is_land": bool(fr_land_val >= 0.5),
            "nearest_city": nearest_city[0] if nearest_city else None,
            "nearest_km": round(nearest_city[1], 1) if nearest_city else None,
            "det": det_val,
            "timeseries": timeseries,
            "ts_skipped": bool(skip_ts),
        }

    def get_point_overlay_series(
        self,
        run_id: str,
        param: str,
        hour: int,
        lat: float,
        lon: float,
        skip_ts: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Liest gecachte AICON-Werte für ein kombiniertes ICON-EU+AICON-Diagramm (ohne Downloads!)."""
        if param not in AICON_PARAM_CONFIG or not self.grid_cache_path.exists():
            return None
        cfg = AICON_PARAM_CONFIG[param]
        decs = int(cfg.get("decimals", 1))
        nd = 1 if decs == 0 else 2
        grid = self.ensure_grid_cache()
        rd = int(np.clip(round((EU_LAT_MAX - lat) / AICON_RES), 0, AICON_NY - 1))
        cd = int(np.clip(round((lon - EU_LON_MIN) / AICON_RES), 0, AICON_NX - 1))

        def _fmt(v: Any) -> Optional[float]:
            if v is None:
                return None
            fv = float(v)
            return round(fv, nd) if math.isfinite(fv) else None

        files_set = self._list_run_files(run_id)
        max_h = self.get_run_max_hour(run_id)
        no_zero = param in ("tot_prec", "snow_prec") or param in AICON_PREC_WINDOWS or param in AICON_SNOW_WINDOWS
        det_at_h = None
        if 0 <= int(hour) <= max_h and int(hour) % AICON_STEP_H == 0 and self.is_det_cached(run_id, param, int(hour), files_set=files_set):
            if not (no_zero and int(hour) == 0):
                det_at_h = _fmt(self.get_det_grid(run_id, param, int(hour))[rd, cd])
            else:
                det_at_h = 0.0

        if skip_ts:
            return {
                "run_id": run_id,
                "max_hour": max_h,
                "det": det_at_h,
                "cached_count": None,
                "timeseries": None,
                "ts_skipped": True,
            }

        run_dt = base_mod.parse_run_dt(run_id)
        ts_hours = base_mod.utc00_hours_for_run(run_id, max_h) if param in base_mod.PARAMS_24H else list(range(0, max_h + 1, AICON_STEP_H))
        series: List[Dict[str, Any]] = []
        cached_cnt = 0
        for h in ts_hours:
            vdt = run_dt + dt.timedelta(hours=h)
            val = None
            if self.is_det_cached(run_id, param, h, files_set=files_set):
                if not (no_zero and h == 0):
                    val = _fmt(self.get_det_grid(run_id, param, h)[rd, cd])
                    if val is not None:
                        cached_cnt += 1
                else:
                    val = 0.0
            series.append(
                {
                    "hour": h,
                    "time_local": base_mod.format_local_dt(vdt, short=False),
                    "time_short": base_mod.format_local_dt(vdt, short=True),
                    "val": val,
                }
            )
        # Wenn gar nichts (außer +0h=0) gecacht ist, leeren Null-Startpunkt nicht als geladen zählen
        if cached_cnt == 0 and no_zero:
            for item in series:
                item["val"] = None
            if int(hour) == 0:
                det_at_h = None

        return {
            "run_id": run_id,
            "max_hour": max_h,
            "det": det_at_h,
            "cached_count": cached_cnt,
            "timeseries": series,
            "ts_skipped": False,
        }

    def query_point_compare(
        self,
        run_id: str,
        compare_runs: Sequence[str],
        param: str,
        hour: int,
        lat: float,
        lon: float,
    ) -> Dict[str, Any]:
        """Liefert zeitlich (valid_utc) abgeglichene Standort-Zeitreihen für bis zu 4 AICON-Läufe."""
        if param not in AICON_PARAM_CONFIG:
            raise ValueError(f"Unbekannter AICON-Parameter: {param}")
        cfg = AICON_PARAM_CONFIG[param]
        decs = int(cfg.get("decimals", 1))
        nd = 1 if decs == 0 else 2

        grid = self.ensure_grid_cache()
        rd = int(np.clip(round((EU_LAT_MAX - lat) / AICON_RES), 0, AICON_NY - 1))
        cd = int(np.clip(round((lon - EU_LON_MIN) / AICON_RES), 0, AICON_NX - 1))
        snap_lat = float(AICON_LATS[rd])
        snap_lon = float(AICON_LONS[cd])
        hsurf_val = grid["hsurf_grid"][rd, cd]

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
        max_h = self.get_run_max_hour(run_id)
        all_runs: List[str] = [run_id]
        for cr in compare_runs:
            crs = str(cr or "").strip()
            if crs and crs not in all_runs and len(all_runs) < 5:
                all_runs.append(crs)

        ts_hours = base_mod.utc00_hours_for_run(run_id, max_h) if param in base_mod.PARAMS_24H else list(range(0, max_h + 1, AICON_STEP_H))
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

        files_by_run: Dict[str, set] = {rid_i: self._list_run_files(rid_i) for rid_i in all_runs}
        runs_payload: List[Dict[str, Any]] = []
        for idx_r, rid in enumerate(all_runs):
            fs_r = files_by_run[rid]
            r_max = self.get_run_max_hour(rid)
            delta_h = int(round((base_dt - base_mod.parse_run_dt(rid)).total_seconds() / 3600.0))
            det_vals: List[Optional[float]] = []
            c_det = 0

            need_align = delta_h > 0 and param in ("tot_prec", "snow_prec") and (delta_h % 3 == 0)
            det_align_val: Optional[float] = None
            if need_align and delta_h <= r_max and self.is_det_cached(rid, param, delta_h, files_set=fs_r):
                det_align_val = float(self.get_det_grid(rid, param, delta_h)[rd, cd])

            for h in ts_hours:
                rh = h + delta_h
                dv = None
                if 0 <= rh <= r_max and (rh % 3 == 0) and self.is_det_cached(rid, param, rh, files_set=fs_r):
                    c_det += 1
                    if need_align and det_align_val is not None and math.isfinite(det_align_val):
                        raw_v = float(self.get_det_grid(rid, param, rh)[rd, cd])
                        if math.isfinite(raw_v):
                            dv = _fmt(max(0.0, raw_v - det_align_val))
                    else:
                        dv = _fmt(self.get_det_grid(rid, param, rh)[rd, cd])
                det_vals.append(dv)

            runs_payload.append(
                {
                    "run_id": rid,
                    "label": base_mod.format_run_short(rid),
                    "delta_h": delta_h,
                    "is_base": (idx_r == 0),
                    "cached_det": c_det,
                    "cached_eps": 0,
                    "det": det_vals,
                    "eps_mean": [None] * len(ts_hours),
                    "eps_p50": [None] * len(ts_hours),
                    "eps_p10": [None] * len(ts_hours),
                    "eps_p90": [None] * len(ts_hours),
                    "eps_spread": [None] * len(ts_hours),
                    "eps_prob": [None] * len(ts_hours),
                }
            )

        return {
            "base_run": run_id,
            "param": param,
            "label": cfg["label"],
            "unit": cfg["unit"],
            "decimals": decs,
            "eps_supported": False,
            "hour": int(hour),
            "threshold": cfg["default_threshold"],
            "op": cfg["default_op"],
            "lat": round(snap_lat, 4),
            "lon": round(snap_lon, 4),
            "hsurf_m": _fmt(hsurf_val, digits=0),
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
        skip_ts: bool = False,
    ) -> Dict[str, Any]:
        if param not in AICON_PARAM_CONFIG:
            raise ValueError(f"Unbekannter AICON-Parameter: {param}")
        cfg = AICON_PARAM_CONFIG[param]
        decs = int(cfg.get("decimals", 1))
        nd = 1 if decs == 0 else 2

        all_runs, common_start_dt, ov_min_h, ov_max_h = base_mod.compute_merge_overlap(
            run_id, merge_run_ids, self.get_run_max_hour
        )
        if ov_max_h < ov_min_h:
            raise ValueError("Die gewählten AICON-Läufe haben keinen gemeinsamen Überlappungszeitraum.")
        eff_hour = max(ov_min_h, min(ov_max_h, int(hour)))

        grid = self.ensure_grid_cache()
        rd = int(np.clip(round((EU_LAT_MAX - lat) / AICON_RES), 0, AICON_NY - 1))
        cd = int(np.clip(round((lon - EU_LON_MIN) / AICON_RES), 0, AICON_NX - 1))
        snap_lat = float(AICON_LATS[rd])
        snap_lon = float(AICON_LONS[cd])
        hsurf_val = grid["hsurf_grid"][rd, cd]
        fr_land_val = grid["fr_land_grid"][rd, cd]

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

        det_bases: List[Optional[float]] = []
        for rid, ah in zip(all_runs, align_hs):
            db: Optional[float] = None
            rmax = self.get_run_max_hour(rid)
            if 0 < ah <= rmax and ah % AICON_STEP_H == 0 and self.is_det_cached(rid, param, ah):
                db = float(self.get_det_grid(rid, param, ah)[rd, cd])
            det_bases.append(db)

        def _det_at(idx_r: int, rh: int) -> Optional[float]:
            rid = all_runs[idx_r]
            ah = align_hs[idx_r]
            rmax = self.get_run_max_hour(rid)
            if rh < 0 or rh > rmax or rh % AICON_STEP_H != 0:
                return None
            if not self.is_det_cached(rid, param, rh):
                return None
            if ah > 0:
                if rh == ah:
                    return 0.0
                db = det_bases[idx_r]
                if db is None or not math.isfinite(db):
                    return None
                raw_v = float(self.get_det_grid(rid, param, rh)[rd, cd])
                return _fmt(max(0.0, raw_v - db)) if math.isfinite(raw_v) else None
            return _fmt(self.get_det_grid(rid, param, rh)[rd, cd])

        det_values: List[Dict[str, Any]] = []
        det_finite: List[float] = []
        for idx_r, rid in enumerate(all_runs):
            rh, _dh = base_mod.compute_ref_hour(run_id, rid, eff_hour, self.get_run_max_hour(rid))
            dv = _det_at(idx_r, rh) if rh is not None else None
            det_values.append({"run_id": rid, "label": base_mod.format_run_short(rid), "value": dv})
            if dv is not None:
                det_finite.append(dv)

        det_val = _fmt(sum(det_finite) / len(det_finite)) if det_finite else None

        timeseries: Optional[List[Dict[str, Any]]] = None
        if not skip_ts:
            run_dt = base_mod.parse_run_dt(run_id)
            max_h = self.get_run_max_hour(run_id)
            raw_ts = base_mod.utc00_hours_for_run(run_id, max_h) if param in base_mod.PARAMS_24H else list(range(0, max_h + 1, AICON_STEP_H))
            ts_hours = [h for h in raw_ts if ov_min_h <= h <= ov_max_h]
            timeseries = []
            for h in ts_hours:
                vdt = run_dt + dt.timedelta(hours=h)
                det_runs_h: List[Optional[float]] = []
                det_fin_h: List[float] = []
                for idx_r, rid in enumerate(all_runs):
                    rh, _dh = base_mod.compute_ref_hour(run_id, rid, h, self.get_run_max_hour(rid))
                    dv = _det_at(idx_r, rh) if rh is not None else None
                    det_runs_h.append(dv)
                    if dv is not None:
                        det_fin_h.append(dv)
                d_pt = _fmt(sum(det_fin_h) / len(det_fin_h)) if det_fin_h else None
                timeseries.append(
                    {
                        "hour": h,
                        "time_local": base_mod.format_local_dt(vdt, short=False),
                        "time_short": base_mod.format_local_dt(vdt, short=True),
                        "det": d_pt,
                        "det_runs": det_runs_h,
                        "eps_mean": None,
                        "eps_p10": None,
                        "eps_p50": None,
                        "eps_p90": None,
                    }
                )

        return {
            "run_id": run_id,
            "param": param,
            "unit": cfg["unit"],
            "label": cfg["label"],
            "decimals": decs,
            "eps_supported": False,
            "hour": eff_hour,
            "threshold": cfg["default_threshold"],
            "op": cfg["default_op"],
            "lat": round(snap_lat, 4),
            "lon": round(snap_lon, 4),
            "hsurf_m": _fmt(hsurf_val, digits=0 if decs == 0 else 2),
            "is_land": bool(fr_land_val >= 0.5),
            "nearest_city": nearest_city[0] if nearest_city else None,
            "nearest_km": round(nearest_city[1], 1) if nearest_city else None,
            "det": det_val,
            "eps_available": False,
            "eps_members": [],
            "eps_stats": {
                "mean": None, "p50": None, "p10": None, "p90": None,
                "min": None, "max": None, "spread": None, "prob": None,
            },
            "height_analysis": None,
            "timeseries": timeseries,
            "ts_skipped": bool(skip_ts),
            "merged_info": {
                "runs": [{"run_id": rid, "label": base_mod.format_run_short(rid)} for rid in all_runs],
                "det_count": len(all_runs),
                "eps_member_count": 0,
                "eps_runs_used": 0,
                "overlap_min_h": ov_min_h,
                "overlap_max_h": ov_max_h,
                "aligned_from": aligned_from,
                "det_values": det_values,
                "eps_member_runs": [],
            },
        }

    # ---------------- Non-blocking Hintergrund-Preloader ----------------

    def _build_preload_tasks(
        self,
        run_id: str,
        scope: str,
        param: Optional[str] = None,
        custom_det: Optional[Sequence[str]] = None,
        det_step_h: int = 3,
    ) -> Tuple[str, List[Tuple[str, int]]]:
        max_h = self.get_run_max_hour(run_id)
        fast_surface = ["t2m", "tot_prec", "wind10m", "pmsl"]
        all_base = ["t2m", "tot_prec", "snow_prec", "gust6h", "pmsl"]

        def _expand(params_list: Sequence[str], step_h: int) -> List[Tuple[str, int]]:
            out: List[Tuple[str, int]] = []
            hrs = list(range(0, max_h + 1, step_h))
            has_gust = any(p in ("gust6h", "gust24h") for p in params_list)
            for p in params_list:
                if p == "wind10m" and has_gust:
                    continue
                if p in ("tmax24h", "tmin24h"):
                    out += [("t2m", h) for h in range(0, max_h + 1, 3)]
                elif p in AICON_PREC_WINDOWS:
                    out += [("tot_prec", h) for h in hrs if h > 0]
                elif p == "snow_prec" or p in AICON_SNOW_WINDOWS:
                    out += [("snow3h", h) for h in range(3, max_h + 1, 3)]
                elif p == "gust24h":
                    out += [("gust3h", h) for h in range(0, max_h + 1, 3)]
                elif p == "gust6h":
                    if step_h >= 6:
                        g_hrs = sorted({sh for h in hrs for sh in ([0] if h == 0 else [max(0, h - 3), h])})
                        out += [("gust3h", h) for h in g_hrs]
                    else:
                        out += [("gust3h", h) for h in range(0, max_h + 1, 3)]
                elif p == "tot_prec":
                    out += [("tot_prec", h) for h in hrs if h > 0]
                elif p in AICON_PARAM_CONFIG:
                    out += [(p, h) for h in hrs]
            return list(dict.fromkeys(out))

        if scope == "custom":
            d_step = det_step_h if det_step_h in (3, 6, 12) else 3
            tasks = _expand([p for p in (custom_det or []) if p in AICON_PARAM_CONFIG], d_step)
            if not tasks:
                raise ValueError("Keine AICON-Parameter für das Vorladen ausgewählt.")
            return f"AICON Det ({d_step}h, 0–{max_h}h)", tasks

        if scope == "surface_3h":
            return f"AICON Basis-Oberfläche 3h (T2M, NS, Wind, Druck, 0–{max_h}h)", _expand(fast_surface, 3)

        if scope == "all_det_6h":
            return f"AICON Alle Parameter 6h (inkl. Böen & Schnee, 0–{max_h}h)", _expand(all_base, 6)

        if scope == "all_det":
            return f"AICON Alle Parameter 3h (0–{max_h}h)", _expand(all_base, 3)

        if scope == "param_det":
            p = param if param in AICON_PARAM_CONFIG else "t2m"
            return f"AICON {AICON_PARAM_CONFIG[p]['label']} 3h (0–{max_h}h)", _expand([p], 3)

        raise ValueError(f"Unbekannter AICON-Preload-Umfang: {scope}")

    def start_preload_job(
        self,
        run_id: str,
        scope: str = "surface_3h",
        param: Optional[str] = None,
        custom_det: Optional[Sequence[str]] = None,
        det_step_h: int = 3,
    ) -> Dict[str, Any]:
        if not self._preload_lock.acquire(blocking=False):
            return {"ok": False, "error": "Es läuft bereits ein AICON-Preload.", "status": dict(self.preload_status)}
        try:
            label, tasks = self._build_preload_tasks(
                run_id, scope, param=param, custom_det=custom_det, det_step_h=det_step_h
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
                done = 0
                skipped = 0
                files_set = self._list_run_files(run_id)
                to_fetch: List[Tuple[str, int]] = []
                for p, h in tasks:
                    if self.is_det_cached(run_id, p, h, files_set=files_set):
                        done += 1
                        skipped += 1
                    else:
                        to_fetch.append((p, h))
                self._update_status(done=done, skipped=skipped)

                snow_hrs = [h for p, h in to_fetch if p == "snow3h"]
                gust_tasks = [(p, h) for p, h in to_fetch if p == "gust3h"]
                other_tasks = [(p, h) for p, h in to_fetch if p not in ("snow3h", "gust3h")]

                if other_tasks and not cancel_event.is_set():
                    self._update_status(current_item=f"Oberflächenfelder ({len(other_tasks)})…")
                    pool = concurrent.futures.ThreadPoolExecutor(max_workers=min(DEFAULT_DOWNLOAD_WORKERS, len(other_tasks)))
                    cancelled = False
                    futs = {pool.submit(self.get_det_grid, run_id, p, h, False, cancel_event): (p, h) for p, h in other_tasks}
                    try:
                        for fut in base_mod._iter_completed_cancellable(list(futs.keys()), cancel_event):
                            p, h = futs[fut]
                            fut.result()
                            done += 1
                            if done % 15 == 0:
                                self.enforce_cache_limit(keep_run_id=run_id)
                            self._update_status(
                                done=done,
                                current_item=f"Det {p} +{h:03d}h",
                                elapsed_s=round(time.time() - t0, 1),
                                cache_mb=self.get_cache_mb(),
                            )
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
                        base_mod._shutdown_pool(pool, cancel_event, cancelled)
                    self.enforce_cache_limit(keep_run_id=run_id)

                if gust_tasks and not cancel_event.is_set():
                    self._update_status(current_item=f"Böenfelder ({len(gust_tasks)})…")
                    pool = concurrent.futures.ThreadPoolExecutor(max_workers=min(3, len(gust_tasks)))
                    cancelled = False
                    futs = {pool.submit(self.get_det_grid, run_id, p, h, False, cancel_event): (p, h) for p, h in gust_tasks}
                    try:
                        for fut in base_mod._iter_completed_cancellable(list(futs.keys()), cancel_event):
                            p, h = futs[fut]
                            fut.result()
                            done += 1
                            if done % 8 == 0:
                                self.enforce_cache_limit(keep_run_id=run_id)
                            self._update_status(
                                done=done,
                                current_item=f"Det {p} +{h:03d}h",
                                elapsed_s=round(time.time() - t0, 1),
                                cache_mb=self.get_cache_mb(),
                            )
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
                        base_mod._shutdown_pool(pool, cancel_event, cancelled)
                    self.enforce_cache_limit(keep_run_id=run_id)

                if snow_hrs and not cancel_event.is_set():
                    self._update_status(current_item=f"Schneefall-Phase ({len(snow_hrs)} Blöcke)…")

                    def _sn_cb(sh: int) -> None:
                        nonlocal done
                        done += 1
                        self._update_status(
                            done=done,
                            current_item=f"Schnee +{sh:03d}h",
                            elapsed_s=round(time.time() - t0, 1),
                            cache_mb=self.get_cache_mb(),
                        )

                    self._ensure_snow_3h_hours(run_id, snow_hrs, enforce_cache=False, progress_cb=_sn_cb, cancel_event=cancel_event)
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
