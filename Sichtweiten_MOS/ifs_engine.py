#!/usr/bin/env python3
"""
ECMWF IFS Engine für Europa (Hybrid: Hauptlauf oper 0.1° & 50-Member-Ensemble enfo 0.25°).

Exakt gleicher Europa-Ausschnitt wie ICON-EU:
  - Norden: Norddänemark (57.8°N)
  - Süden : ca. Rom (41.5°N)
  - Westen: Atlantikküste (-5.0°E)
  - Osten : Warschau (22.0°E)

Zyklen, Horizonte & Schrittweiten:
  - 00Z / 12Z : bis +240h (3h-Schritte 0..144h, 6h-Schritte 150..240h im Hauptlauf; 6h im EPS)
  - 06Z / 18Z : bis +144h (3h-Schritte im Hauptlauf; 6h im EPS)
  - Böen (gust6h, gust24h): max. +180h (bei +144h über GRIB-Kurzname 10fg3, sonst 10fg)
  - 3h-Intervalle (prec3h, snow3h): Det-only, max. +144h

Datenquellen (ECMWF Open Data, Byte-Range über .index-Dateien):
  - Det SFC (0.1°) : {ymd}/{hh}z/ifs/0p1/oper/{ymd}{hh}0000-{h}h-oper-fc-sfc.{index,grib2}
  - Det PL (0.25°): {ymd}/{hh}z/ifs/0p25/oper/{ymd}{hh}0000-{h}h-oper-fc.{index,grib2}
  - EPS (0.25°)   : {ymd}/{hh}z/ifs/0p25/enfo/{ymd}{hh}0000-{h}h-enfo-ef.{index,grib2} (50 pf-Member)

Parameter (deckungsgleich zu ICON-EU, plus EPS-Support für pmsl & tmax24h/tmin24h):
  t2m, tmax24h, tmin24h, hzerocl,
  tot_prec, prec3h, prec6h, prec12h, prec24h, prec48h,
  h_snow, snowlmt, snow_prec, snow3h, snow6h, snow12h, snow24h, snow48h,
  gust6h (≤180h), gust24h (≤180h),
  clct, sun12h, sun24h, pmsl (Det & EPS + optionales 5-hPa-Isobaren-Overlay).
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
import weakref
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

import aicon_engine as aicon_mod
import aifs_engine as aifs_mod
import icon_d2_engine as base_mod
import icon_eu_engine as eu_mod

IFS_MIRRORS: Tuple[str, ...] = aifs_mod.AIFS_MIRRORS

MAX_CACHE_BYTES = base_mod.MAX_CACHE_BYTES
SOFT_CACHE_BYTES = base_mod.SOFT_CACHE_BYTES
MAX_CACHE_MB = base_mod.MAX_CACHE_MB
SHARED_CACHE_LOCK = base_mod.SHARED_CACHE_LOCK
PROTECTED_CACHE_FILES = base_mod.PROTECTED_CACHE_FILES

IFS_MAX_HOUR_LONG = 240
IFS_MAX_HOUR_SHORT = 144
IFS_MAX_HOUR = IFS_MAX_HOUR_LONG
IFS_GUST_MAX_HOUR = 180
IFS_EPS_MEMBERS = 50
IFS_MAX_AVAILABLE_RUNS = 6
IFS_DOWNLOAD_WORKERS = 16
IFS_USER_AGENT = "WetterPortal-IFS/1.0"

_IFS_CLIENT = ecmwf_http.EcmwfMirrorClient(
    IFS_MIRRORS,
    user_agent=IFS_USER_AGENT,
    label="ECMWF IFS",
    maxsize=36,
)

# Exakt gleicher Europa-Ausschnitt wie ICON-EU / AIFS
EU_LAT_MIN = eu_mod.EU_LAT_MIN
EU_LAT_MAX = eu_mod.EU_LAT_MAX
EU_LON_MIN = eu_mod.EU_LON_MIN
EU_LON_MAX = eu_mod.EU_LON_MAX
EU_REF_LAT = eu_mod.EU_REF_LAT
EU_ASPECT_RATIO = eu_mod.EU_ASPECT_RATIO

# Hybrid-Gitter: Det 0.10° (164x271), EPS 0.25° (66x109)
IFS_DET_LATS = eu_mod.EU_LATS_EPS
IFS_DET_LONS = eu_mod.EU_LONS_EPS
IFS_DET_NY = eu_mod.EU_NY_EPS
IFS_DET_NX = eu_mod.EU_NX_EPS
IFS_DET_RES = eu_mod.EU_RES_EPS

IFS_EPS_LATS = aifs_mod.AIFS_LATS
IFS_EPS_LONS = aifs_mod.AIFS_LONS
IFS_EPS_NY = aifs_mod.AIFS_NY
IFS_EPS_NX = aifs_mod.AIFS_NX
IFS_EPS_DLAT = aifs_mod.AIFS_DLAT
IFS_EPS_DLON = aifs_mod.AIFS_DLON

IFS_PL_LEVELS = (1000, 925, 850, 700, 600, 500)
IFS_ISOBAR_LEVELS = list(range(940, 1065, 5))

IFS_PREC_WINDOWS: Dict[str, int] = {
    "prec3h": 3,
    "prec6h": 6,
    "prec12h": 12,
    "prec24h": 24,
    "prec48h": 48,
}
IFS_SNOW_WINDOWS: Dict[str, int] = {
    "snow3h": 3,
    "snow6h": 6,
    "snow12h": 12,
    "snow24h": 24,
    "snow48h": 48,
}

IFS_GUST_PARAMS = ("gust6h", "gust24h")
IFS_3H_PARAMS = ("prec3h", "snow3h")
IFS_CONTOUR_PARAMS = (
    "t2m", "tmax24h", "tmin24h",
    "tot_prec", "prec3h", "prec6h", "prec12h", "prec24h", "prec48h",
    "snowlmt", "hzerocl", "gust6h", "gust24h", "pmsl", "sun12h", "sun24h",
)

IFS_PARAM_CONFIG: Dict[str, Dict[str, Any]] = {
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
        "label": "Höchsttemp. (24h)",
        "unit": "°C",
        "cache_key": "TMAX_2M_24H",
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
        "cache_key": "TMIN_2M_24H",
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
    "hzerocl": {
        "label": "Nullgradgrenze (0 °C)",
        "unit": "m",
        "cache_key": "HZEROCL",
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
    "prec3h": {
        "label": "Niederschlag (3h)",
        "unit": "mm",
        "cache_key": "TOT_PREC",
        "derived_from": "tot_prec",
        "eps_supported": False,
        "max_hour_cap": 144,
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
    "h_snow": {
        "label": "Schneehöhe",
        "unit": "cm",
        "cache_key": "H_SNOW",
        "eps_supported": False,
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
        ],
    },
    "snowlmt": {
        "label": "Schneefallgrenze",
        "unit": "m",
        "cache_key": "SNOWLMT",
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
    "snow3h": {
        "label": "Schneefall 3h (mm WÄ)",
        "unit": "mm",
        "cache_key": "SNOW_TOT",
        "derived_from": "snow_prec",
        "eps_supported": False,
        "max_hour_cap": 144,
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
    "gust6h": {
        "label": "Windböen (6h)",
        "unit": "km/h",
        "cache_key": "VMAX_10M_6H",
        "eps_supported": True,
        "max_hour_cap": IFS_GUST_MAX_HOUR,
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
        "cache_key": "VMAX_10M_24H",
        "derived_from": "gust6h",
        "eps_supported": True,
        "max_hour_cap": IFS_GUST_MAX_HOUR,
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
    "pmsl": {
        "label": "Luftdruck (NN)",
        "unit": "hPa",
        "cache_key": "PMSL",
        "eps_supported": True,
        "decimals": 1,
        "default_threshold": 1013.0,
        "default_op": "le",
        "default_min": 965.0,
        "default_max": 1050.0,
        "default_cutoff": None,
        "presets": [
            {"label": "≤ 990 hPa (Sturmtief)", "value": 990.0, "op": "le"},
            {"label": "≤ 1000 hPa (Tief)", "value": 1000.0, "op": "le"},
            {"label": "≤ 1013 hPa", "value": 1013.0, "op": "le"},
            {"label": "≥ 1020 hPa (Hoch)", "value": 1020.0, "op": "ge"},
            {"label": "≥ 1030 hPa (Starkes Hoch)", "value": 1030.0, "op": "ge"},
        ],
    },
}


def expected_max_hour(run_id: str) -> int:
    try:
        rdt = base_mod.parse_run_dt(run_id)
        return IFS_MAX_HOUR_LONG if rdt.hour in (0, 12) else IFS_MAX_HOUR_SHORT
    except Exception:
        return IFS_MAX_HOUR_SHORT


def det_hours_for_max(max_h: int) -> List[int]:
    mh = max(0, int(max_h))
    hrs = list(range(0, min(144, mh) + 1, 3))
    if mh > 144:
        hrs.extend(range(150, mh + 1, 6))
    return hrs


def eps_hours_for_max(max_h: int) -> List[int]:
    return list(range(0, max(0, int(max_h)) + 1, 6))


def is_valid_det_hour(hour: int, max_h: int) -> bool:
    h = int(hour)
    if h < 0 or h > max_h:
        return False
    return (h % 3 == 0) if h <= 144 else (h % 6 == 0)


def is_valid_eps_hour(hour: int, max_h: int) -> bool:
    h = int(hour)
    return 0 <= h <= max_h and (h % 6 == 0)


def _atomic_save_npy(path: pathlib.Path, arr: np.ndarray) -> None:
    base_mod._atomic_save_npy(path, arr)


def _decode_ecmwf_europe_with_units(
    raw_bytes: bytes,
    target_lats: np.ndarray,
    target_lons: np.ndarray,
) -> Tuple[np.ndarray, str]:
    """Dekodiert eine globale GRIB2-Nachricht auf das Ziel-Europa-Gitter (bilinear in Lat/Lon) inkl. units.

    Schneidet zuerst die benötigten Europa-Zeilen/-Spalten aus, bevor float32/NaN-Maskierung erfolgt.
    """
    gid = eccodes.codes_new_from_message(raw_bytes)
    try:
        try:
            units = str(eccodes.codes_get(gid, "units") or "").strip()
        except Exception:
            units = ""
        ni = int(eccodes.codes_get_long(gid, "Ni"))
        nj = int(eccodes.codes_get_long(gid, "Nj"))
        lat0 = float(eccodes.codes_get_double(gid, "latitudeOfFirstGridPointInDegrees"))
        lat1 = float(eccodes.codes_get_double(gid, "latitudeOfLastGridPointInDegrees"))
        lon0 = float(eccodes.codes_get_double(gid, "longitudeOfFirstGridPointInDegrees"))
        dlat = float(eccodes.codes_get_double(gid, "jDirectionIncrementInDegrees"))
        dlon = float(eccodes.codes_get_double(gid, "iDirectionIncrementInDegrees"))
        has_bitmap = False
        missing_val = 9999.0
        try:
            has_bitmap = eccodes.codes_get_long(gid, "bitmapPresent") != 0
            if has_bitmap:
                missing_val = float(eccodes.codes_get_double(gid, "missingValue"))
        except Exception:
            has_bitmap = False

        r_frac = ((lat0 - target_lats) / dlat) if (lat0 >= lat1) else ((target_lats - lat0) / dlat)
        r_frac = np.clip(r_frac, 0.0, float(nj - 1))
        r_lo = np.floor(r_frac).astype(np.int32)
        r_hi = np.minimum(nj - 1, r_lo + 1)
        wy = (r_frac - r_lo).astype(np.float32)[:, None]

        c_frac = ((target_lons - lon0) % 360.0) / dlon
        c_lo = np.floor(c_frac).astype(np.int32) % ni
        c_hi = (c_lo + 1) % ni
        wx = (c_frac - np.floor(c_frac)).astype(np.float32)[None, :]

        arr2d = eccodes.codes_get_values(gid).reshape(nj, ni)
        v00 = arr2d[r_lo][:, c_lo].astype(np.float32, copy=True)
        v01 = arr2d[r_lo][:, c_hi].astype(np.float32, copy=True)
        v10 = arr2d[r_hi][:, c_lo].astype(np.float32, copy=True)
        v11 = arr2d[r_hi][:, c_hi].astype(np.float32, copy=True)
        if has_bitmap:
            mv = np.float32(missing_val)
            v00[v00 == mv] = np.nan
            v01[v01 == mv] = np.nan
            v10[v10 == mv] = np.nan
            v11[v11 == mv] = np.nan

        top = v00 * (np.float32(1.0) - wx) + v01 * wx
        bot = v10 * (np.float32(1.0) - wx) + v11 * wx
        out = (top * (np.float32(1.0) - wy) + bot * wy).astype(np.float32)
        return out, units
    finally:
        eccodes.codes_release(gid)


def _upsample_eps_to_det(arr_eps: np.ndarray, nan_safe: bool = False) -> np.ndarray:
    """Bilineare Skalierung vom 0.25°-Gitter (66x109) auf das 0.10°-Det-Gitter (164x271)."""
    if nan_safe and not bool(np.all(np.isfinite(arr_eps))):
        return base_mod.resample_field_bbox(arr_eps, 0.0, 0.0, 1.0, 1.0, IFS_DET_NX, IFS_DET_NY).astype(np.float32)
    ny_s, nx_s = arr_eps.shape
    r_frac = np.clip((EU_LAT_MAX - IFS_DET_LATS) / IFS_EPS_DLAT, 0.0, float(ny_s - 1))
    r_lo = np.floor(r_frac).astype(np.int32)
    r_hi = np.minimum(ny_s - 1, r_lo + 1)
    wy = (r_frac - r_lo).astype(np.float32)[:, None]

    c_frac = np.clip((IFS_DET_LONS - EU_LON_MIN) / IFS_EPS_DLON, 0.0, float(nx_s - 1))
    c_lo = np.floor(c_frac).astype(np.int32)
    c_hi = np.minimum(nx_s - 1, c_lo + 1)
    wx = (c_frac - c_lo).astype(np.float32)[None, :]

    top = arr_eps[r_lo][:, c_lo] * (np.float32(1.0) - wx) + arr_eps[r_lo][:, c_hi] * wx
    bot = arr_eps[r_hi][:, c_lo] * (np.float32(1.0) - wx) + arr_eps[r_hi][:, c_hi] * wx
    return (top * (np.float32(1.0) - wy) + bot * wy).astype(np.float32)


def _normalize_precip_mm(arr: np.ndarray, units: str) -> np.ndarray:
    u = (units or "").lower()
    if u in ("m", "m of water equivalent", "m of water"):
        out = arr * np.float32(1000.0)
    else:
        # kg m**-2 entspricht 1:1 mm
        out = arr
    return np.where(np.isfinite(out) & (out < 0.0), np.float32(0.0), out).astype(np.float32)


def _normalize_cloud_pct(arr: np.ndarray, units: str) -> np.ndarray:
    u = (units or "").lower()
    finite_vals = arr[np.isfinite(arr)]
    if ("0 - 1" in u) or ("fraction" in u) or (finite_vals.size > 0 and float(np.nanmax(finite_vals)) <= 1.05 and "%" not in u):
        out = arr * np.float32(100.0)
    else:
        out = arr
    return np.where(np.isfinite(out), np.clip(out, np.float32(0.0), np.float32(100.0)), np.nan).astype(np.float32)


def _normalize_gh_m(arr: np.ndarray, units: str) -> np.ndarray:
    u = (units or "").lower()
    if "s**-2" in u or "m**2" in u:
        return (arr / np.float32(9.80665)).astype(np.float32)
    return arr.astype(np.float32)


def _normalize_snow_depth_cm(sd_arr: np.ndarray, sd_units: str, rsn_arr: np.ndarray) -> np.ndarray:
    u = (sd_units or "").lower()
    if "kg" in u:
        swe_mm = sd_arr
    else:
        # Standard ECMWF sd ist m Wasseräquivalent -> * 1000 = kg/m² (mm WÄ)
        swe_mm = sd_arr * np.float32(1000.0)
    rsn_safe = np.clip(np.where(np.isfinite(rsn_arr), rsn_arr, np.float32(250.0)), np.float32(50.0), np.float32(600.0))
    # (kg/m²) / (kg/m³) = m * 100 = cm
    h_cm = (np.maximum(np.float32(0.0), swe_mm) / rsn_safe) * np.float32(100.0)
    h_cm = np.where(np.isfinite(sd_arr) & (swe_mm <= np.float32(0.0)), np.float32(0.0), h_cm)
    return np.where(np.isfinite(sd_arr), h_cm, np.nan).astype(np.float32)


def _rh_from_t_td(t_c: np.ndarray, td_c: np.ndarray) -> np.ndarray:
    es_t = np.exp((np.float32(17.625) * t_c) / (np.float32(243.04) + t_c))
    es_td = np.exp((np.float32(17.625) * td_c) / (np.float32(243.04) + td_c))
    return np.clip((es_td / np.maximum(es_t, np.float32(1e-6))) * np.float32(100.0), np.float32(1.0), np.float32(100.0)).astype(np.float32)


def _find_isotherm_height(
    vals_stack: np.ndarray,  # (L, NY, NX) aufsteigend nach Höhe (1000 -> 500 hPa)
    gh_stack: np.ndarray,    # (L, NY, NX) in m
    sfc_val: np.ndarray,     # (NY, NX)
    hsurf: np.ndarray,       # (NY, NX) in m
    target: float,
    ground_as_nan: bool = False,
) -> np.ndarray:
    """Höchste Durchgangshöhe (m über NN) von `vals_stack` bei `target`.

    Bei `ground_as_nan=True` (Schneefallgrenze) wird Schnee bis zum Boden als `NaN`
    kodiert (verhindert bilineare Regenbogen-Ringe und verzerrte Multi-Run-Mittel).
    """
    ny, nx = sfc_val.shape
    out = np.full((ny, nx), np.nan, dtype=np.float32)
    n_lev = vals_stack.shape[0]
    tgt = np.float32(target)

    for k in range(n_lev - 1, 0, -1):
        v_hi = vals_stack[k]
        v_lo = vals_stack[k - 1]
        g_hi = gh_stack[k]
        g_lo = gh_stack[k - 1]
        valid = np.isfinite(v_hi) & np.isfinite(v_lo) & np.isfinite(g_hi) & np.isfinite(g_lo) & np.isnan(out)
        cross = valid & (v_hi <= tgt) & (v_lo > tgt) & (g_lo >= hsurf)
        if np.any(cross):
            denom = v_lo[cross] - v_hi[cross]
            frac = np.clip((tgt - v_hi[cross]) / np.maximum(denom, np.float32(1e-4)), np.float32(0.0), np.float32(1.0))
            h_interp = g_hi[cross] + frac * (g_lo[cross] - g_hi[cross])
            out[cross] = np.maximum(np.float32(0.0), h_interp)

    for k in range(n_lev):
        vk = vals_stack[k]
        gk = gh_stack[k]
        valid = np.isnan(out) & np.isfinite(vk) & np.isfinite(gk) & np.isfinite(sfc_val) & (gk > hsurf)
        cross = valid & (vk <= tgt) & (sfc_val > tgt)
        if np.any(cross):
            denom = sfc_val[cross] - vk[cross]
            frac = np.clip((tgt - vk[cross]) / np.maximum(denom, np.float32(1e-4)), np.float32(0.0), np.float32(1.0))
            out[cross] = np.maximum(np.float32(0.0), gk[cross] + frac * (hsurf[cross] - gk[cross]))

    # Falls Boden bereits <= target (und kein höheres Warmband gefunden)
    if not ground_as_nan:
        cold_sfc = np.isnan(out) & np.isfinite(sfc_val) & (sfc_val <= tgt)
        out[cold_sfc] = np.float32(0.0)
    # Falls gesamte Säule bis 500 hPa > target -> Höhe des höchsten Niveaus
    warm_all = np.isnan(out) & np.isfinite(vals_stack[-1]) & (vals_stack[-1] > tgt)
    out[warm_all] = np.maximum(np.float32(0.0), gh_stack[-1][warm_all])
    return np.round(out, 1).astype(np.float32)


def _normalize_legacy_snowlmt(arr: np.ndarray) -> np.ndarray:
    """Konvertiert veraltete `det_SNOWLMT`-Cache-Dateien (Boden = 0.0) on-the-fly zu NaN."""
    if arr is None:
        return arr
    return np.where(np.isfinite(arr) & (arr <= np.float32(0.5)), np.nan, arr).astype(np.float32)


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
    cfg = IFS_PARAM_CONFIG[param]
    if mode == "eps_prob":
        sym = "≥" if op == "ge" else "≤"
        title = f"Wahrsch. {cfg['label']} {sym} {threshold:g} {cfg['unit']} (%)"
        unit = "%"
    elif mode == "eps_spread":
        title = f"Ensemble-Spread P90−P10 ({cfg['label']}, {cfg['unit']})"
        unit = cfg["unit"]
    else:
        mode_labels = {
            "det": "Hauptlauf (IFS 0,1°)",
            "eps_mean": f"EPS Mittel ({IFS_EPS_MEMBERS})",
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

    if param in ("snowlmt", "hzerocl") and mode == "det" and pal_key == "default" and (step is None or not math.isfinite(step) or step <= 0):
        base_bins = base_mod.SNOWLMT_BINS if param == "snowlmt" else base_mod.HZEROCL_BINS
        bins = base_mod.build_height_bins(base_bins, vmin=vmin, vmax=vmax)
        ticks = [base_mod._fmt_tick_num(b[0]) for b in bins]
        if bins[-1][1] < 9000:
            ticks.append(base_mod._fmt_tick_num(bins[-1][1]))
        leg: Dict[str, Any] = {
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
            "vmax": base_mod._fmt_tick_num(bins[-1][1] if bins[-1][1] < 9000 else base_bins[-2][1]),
            "cutoff": eff_cutoff,
            "palette": pal_key,
            "custom": (vmin is not None or vmax is not None or cutoff is not None),
        }
        if param == "snowlmt":
            gs = base_mod.SNOWLMT_GROUND_RGBA
            leg["ground_chip"] = {
                "label": "≤ Boden (Schnee)",
                "color": f"rgba({gs[0]},{gs[1]},{gs[2]},{round(gs[3]/255.0, 2)})",
            }
        return leg, eff_cutoff, bins

    if param in ("gust6h", "gust24h") and mode not in ("eps_prob", "eps_spread") and pal_key == "default" and (step is None or not math.isfinite(step) or step <= 0):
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
                "hzerocl": [0, 500, 1000, 1500, 2000, 2500, 3000, 4000],
                "tot_prec": [0, 0.5, 2, 5, 10, 20, 35, 55],
                "prec3h": [0, 0.5, 2, 5, 10, 20, 30],
                "prec6h": [0, 0.5, 2, 5, 10, 20, 30, 40],
                "prec12h": [0, 0.5, 2, 5, 10, 20, 35, 50],
                "prec24h": [0, 0.5, 2, 5, 10, 20, 35, 60],
                "prec48h": [0, 1, 5, 10, 20, 40, 60, 80],
                "h_snow": [0, 1, 3, 5, 10, 20, 35, 60, 100],
                "snowlmt": [0, 400, 800, 1200, 1600, 2000, 2600, 3200],
                "snow_prec": [0, 0.5, 1, 3, 6, 12, 20, 32, 45],
                "snow3h": [0, 0.2, 0.5, 1, 2, 5, 10, 15],
                "snow6h": [0, 0.2, 0.5, 1.5, 3, 6, 10, 15, 20],
                "snow12h": [0, 0.2, 1, 2, 5, 10, 15, 22, 30],
                "snow24h": [0, 0.5, 1, 2.5, 5, 10, 18, 28, 40],
                "snow48h": [0, 0.5, 1, 3, 8, 15, 25, 40, 60],
                "gust6h": [20, 30, 40, 50, 60, 70, 80, 90, 100, 115, 130, 150],
                "gust24h": [20, 30, 40, 50, 60, 70, 80, 90, 100, 115, 130, 150],
                "clct": [0, 10, 25, 50, 75, 90, 100],
                "sun12h": [0, 1, 2, 4, 6, 8, 10, 12],
                "sun24h": [0, 1, 2, 4, 6, 8, 10, 12, 14, 16],
                "pmsl": [965, 980, 995, 1005, 1013, 1020, 1030, 1040, 1050],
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


class IfsEngine:
    def __init__(
        self,
        base_dir: pathlib.Path,
        eu_engine: Optional[eu_mod.IconEuEngine] = None,
        skip_init_cache_check: bool = False,
    ) -> None:
        self.base_dir = base_dir.resolve()
        self.data_dir = self.base_dir / "data"
        self.cache_dir = self.base_dir / "cache" / "ifs"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)

        self._eu_engine = eu_engine
        self._eu_lock = threading.Lock()
        self.borders_path = self.data_dir / "europe_borders.geo.json"
        self.de_states_path = self.data_dir / "bundeslaender_de.geo.json"
        self._eu_grid_cache_path = self.data_dir / "icon_eu_grid_cache.npz"

        self._topo_lock = threading.Lock()
        self._hsurf_det: Optional[np.ndarray] = None
        self._land_det: Optional[np.ndarray] = None
        self._hsurf_eps: Optional[np.ndarray] = None
        self._land_eps: Optional[np.ndarray] = None
        self._hsurf_hires: Optional[np.ndarray] = None
        self._land_hires: Optional[np.ndarray] = None
        self._topo_from_fallback: bool = False

        self._key_locks_guard = threading.Lock()
        self._key_locks: "weakref.WeakValueDictionary[str, threading.Lock]" = weakref.WeakValueDictionary()
        self._run_lock = threading.Lock()
        self._active_run: Optional[str] = None
        self._available_runs: List[str] = []
        self._run_max_hours: Dict[str, int] = {}
        self._active_run_checked_at: float = 0.0

        self._cache_guard = SHARED_CACHE_LOCK
        self._mem_lock = threading.Lock()
        self._index_cache: "OrderedDict[Tuple[str, str, int], Dict[Tuple[str, str, str], List[Tuple[int, int, int]]]]" = OrderedDict()
        self._det_mem_cache: "OrderedDict[Tuple[str, str, int], np.ndarray]" = OrderedDict()
        self._det_ssrd_cache: "OrderedDict[Tuple[str, int], np.ndarray]" = OrderedDict()
        self._det_gust3_cache: "OrderedDict[Tuple[str, int], np.ndarray]" = OrderedDict()
        self._eps_raw_cache: "OrderedDict[Tuple[str, str, int], np.ndarray]" = OrderedDict()
        self._eps_ssrd_cache: "OrderedDict[Tuple[str, int], np.ndarray]" = OrderedDict()
        self._eps_summary_cache: "OrderedDict[Tuple[Any, ...], Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]]" = OrderedDict()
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

    def get_run_max_hour(self, run_id: str) -> int:
        if run_id in self._run_max_hours:
            return int(self._run_max_hours[run_id])
        return expected_max_hour(run_id)

    def param_max_hour(self, run_id: str, param: str) -> int:
        rmax = self.get_run_max_hour(run_id)
        cap = IFS_PARAM_CONFIG.get(param, {}).get("max_hour_cap")
        if cap is not None:
            return min(rmax, int(cap))
        return rmax

    def valid_hours_for_param(self, run_id: str, param: str, mode: str = "det") -> List[int]:
        mh = self.param_max_hour(run_id, param)
        if param in base_mod.PARAMS_24H:
            return base_mod.utc00_hours_for_run(run_id, mh)
        if mode != "det":
            return eps_hours_for_max(mh)
        if param in IFS_3H_PARAMS:
            return list(range(0, min(144, mh) + 1, 3))
        if param in ("gust6h", "sun12h"):
            return [h for h in det_hours_for_max(mh) if (param != "sun12h" or (h > 0 and h % 6 == 0))]
        if param == "sun24h":
            return [h for h in det_hours_for_max(mh) if h > 0 and h % 6 == 0]
        return det_hours_for_max(mh)

    # ---------------- Topographie & Relief ----------------

    def _ensure_topo(self) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        with self._topo_lock:
            if (
                self._hsurf_det is not None
                and self._land_det is not None
                and self._hsurf_eps is not None
                and self._land_eps is not None
                and (not self._topo_from_fallback or not self._eu_grid_cache_path.exists())
            ):
                return self._hsurf_det, self._land_det, self._hsurf_eps, self._land_eps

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
                for tag, lats, lons in (
                    ("det", IFS_DET_LATS, IFS_DET_LONS),
                    ("eps", IFS_EPS_LATS, IFS_EPS_LONS),
                ):
                    r_idx = np.clip(np.round((EU_LAT_MAX - lats) / (EU_LAT_MAX - EU_LAT_MIN) * (ny_hi - 1)), 0, ny_hi - 1).astype(np.int32)
                    c_idx = np.clip(np.round((lons - EU_LON_MIN) / (EU_LON_MAX - EU_LON_MIN) * (nx_hi - 1)), 0, nx_hi - 1).astype(np.int32)
                    hs = np.where(np.isfinite(hsurf_hi[np.ix_(r_idx, c_idx)]), hsurf_hi[np.ix_(r_idx, c_idx)], 0.0).astype(np.float32)
                    ld = (land_hi[np.ix_(r_idx, c_idx)] >= 0.5)
                    if tag == "det":
                        self._hsurf_det, self._land_det = hs, ld
                    else:
                        self._hsurf_eps, self._land_eps = hs, ld
                self._topo_from_fallback = False
            else:
                self._hsurf_det = np.zeros((IFS_DET_NY, IFS_DET_NX), dtype=np.float32)
                self._land_det = np.ones((IFS_DET_NY, IFS_DET_NX), dtype=bool)
                self._hsurf_eps = np.zeros((IFS_EPS_NY, IFS_EPS_NX), dtype=np.float32)
                self._land_eps = np.ones((IFS_EPS_NY, IFS_EPS_NX), dtype=bool)
                self._topo_from_fallback = True
            return self._hsurf_det, self._land_det, self._hsurf_eps, self._land_eps

    def _lookup_point_topo(self, lat: float, lon: float) -> Tuple[Optional[float], bool]:
        self._ensure_topo()
        if self._hsurf_hires is not None and self._land_hires is not None:
            ny, nx = self._hsurf_hires.shape
            r = int(np.clip(round((EU_LAT_MAX - lat) / (EU_LAT_MAX - EU_LAT_MIN) * (ny - 1)), 0, ny - 1))
            c = int(np.clip(round((lon - EU_LON_MIN) / (EU_LON_MAX - EU_LON_MIN) * (nx - 1)), 0, nx - 1))
            hv = float(self._hsurf_hires[r, c])
            lv = bool(self._land_hires[r, c] >= 0.5)
            return (round(hv, 1) if math.isfinite(hv) else None), lv
        r = int(np.clip(round((EU_LAT_MAX - lat) / IFS_DET_RES), 0, IFS_DET_NY - 1))
        c = int(np.clip(round((lon - EU_LON_MIN) / IFS_DET_RES), 0, IFS_DET_NX - 1))
        hv = float(self._hsurf_det[r, c]) if self._hsurf_det is not None else 0.0
        lv = bool(self._land_det[r, c]) if self._land_det is not None else True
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

    # ---------------- Cache-Verwaltung ----------------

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
                self._det_gust3_cache.clear()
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
                    self._det_gust3_cache,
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
                            if k[0] in ("std", "isobars") and len(k) > 1:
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
        target_dtype = np.float32 if param == "pmsl" else np.float16
        stored = arr.astype(target_dtype, copy=False) if arr.dtype != target_dtype else arr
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
        return arr.astype(np.float32, copy=False) if arr is not None else None

    def _put_eps_summary_mem(
        self,
        key: Tuple[Any, ...],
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
        gust_fast: bool = False,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        h = int(hour)
        if param in IFS_GUST_PARAMS and h > 0:
            has_exact = self.is_eps_cached(run_id, param, h, gust_fast=False, allow_fast_fallback=False)
            has_fast = (
                self.is_eps_cached(run_id, param, h, gust_fast=True, allow_fast_fallback=True)
                if not has_exact
                else False
            )
            use_fast = bool(not has_exact and (gust_fast or has_fast))
        else:
            use_fast = False
        key = (run_id, param, h, use_fast)
        with self._mem_lock:
            hit = self._eps_summary_cache.get(key)
            if hit is not None:
                self._eps_summary_cache.move_to_end(key)
                return hit

        lock = self._get_lock(f"ifs:epssum:{run_id}:{param}:{h}:{int(use_fast)}")
        with lock:
            with self._mem_lock:
                hit = self._eps_summary_cache.get(key)
                if hit is not None:
                    self._eps_summary_cache.move_to_end(key)
                    return hit
            run_dir = self._run_dir(run_id, create=False)
            sum_stem = f"{param}_fast_h{h:03d}" if use_fast else f"{param}_h{h:03d}"
            disk_hit = base_mod.load_eps_summary(run_dir, sum_stem)
            if disk_hit is not None:
                self._put_eps_summary_mem(key, disk_hit)
                return disk_hit

            stack = self.get_eps_grid(
                run_id, param, h, gust_fast=use_fast, allow_fast_fallback=use_fast
            )
            sum_dtype = np.float32 if param == "pmsl" else np.float16
            if h == 0 and param in ("tot_prec", "snow_prec", "gust6h", "gust24h", "sun6h", "sun12h", "sun24h"):
                summary = tuple(a.astype(sum_dtype) for a in base_mod.fast_nan_stats(stack))  # type: ignore[assignment]
            else:
                summary = base_mod.compute_and_save_eps_summary(
                    self._run_dir(run_id), sum_stem, stack, dtype=sum_dtype
                )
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

    def _http_fetch(
        self,
        rel_path: str,
        byte_range: Optional[Tuple[int, int]] = None,
        timeout: int = 30,
        retries: int = 3,
        cancel_event: Optional[threading.Event] = None,
    ) -> bytes:
        return _IFS_CLIENT.fetch(
            rel_path,
            byte_range=byte_range,
            timeout=timeout,
            retries=retries,
            cancel_event=cancel_event,
        )

    def _http_exists_rel(self, rel_path: str, timeout: int = 6, fast_404: bool = True) -> bool:
        return _IFS_CLIENT.exists_rel(rel_path, timeout=timeout, fast_404=fast_404)

    @staticmethod
    def _rel_path(run_id: str, kind: str, step: int, ext: str) -> str:
        run_dt = base_mod.parse_run_dt(run_id)
        ymd = run_dt.strftime("%Y%m%d")
        hh = run_dt.strftime("%H")
        h = int(step)
        if kind == "oper0p1_sfc":
            return f"{ymd}/{hh}z/ifs/0p1/oper/{ymd}{hh}0000-{h}h-oper-fc-sfc.{ext}"
        if kind == "oper0p25":
            return f"{ymd}/{hh}z/ifs/0p25/oper/{ymd}{hh}0000-{h}h-oper-fc.{ext}"
        # EPS 0.25° enfo nutzt -enfo-ef (NICHT -enfo-pf!)
        return f"{ymd}/{hh}z/ifs/0p25/enfo/{ymd}{hh}0000-{h}h-enfo-ef.{ext}"

    def _get_index_map(
        self,
        run_id: str,
        kind: str,
        step: int,
        cancel_event: Optional[threading.Event] = None,
    ) -> Dict[Tuple[str, str, str], List[Tuple[int, int, int]]]:
        """Liefert Index-Map (levtype, param, levelist) -> [(number, offset, length), ...]."""
        key = (run_id, kind, int(step))
        with self._mem_lock:
            hit = self._index_cache.get(key)
            if hit is not None:
                self._index_cache.move_to_end(key)
                return hit

        lock = self._get_lock(f"ifs:idx:{run_id}:{kind}:{int(step)}")
        base_mod._acquire_lock_cancellable(lock, cancel_event)
        try:
            with self._mem_lock:
                hit = self._index_cache.get(key)
                if hit is not None:
                    self._index_cache.move_to_end(key)
                    return hit

            rel = self._rel_path(run_id, kind, step, "index")
            raw = self._http_fetch(rel, timeout=25, retries=3, cancel_event=cancel_event)
            idx_map: Dict[Tuple[str, str, str], List[Tuple[int, int, int]]] = {}
            for line in raw.decode("utf-8", "replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                lt = str(rec.get("levtype") or "")
                pm = str(rec.get("param") or "")
                lv = str(rec.get("levelist") or "")
                off = int(rec.get("_offset", 0))
                ln = int(rec.get("_length", 0))
                num_raw = rec.get("number")
                num = int(num_raw) if num_raw is not None and str(num_raw).isdigit() else 0
                if kind == "pf":
                    # enfo-ef enthält auch Kontrolllauf cf (num=0) -> nicht herunterladen & verwerfen
                    rec_type = str(rec.get("type") or "").strip().lower()
                    if rec_type != "pf" or not (1 <= num <= IFS_EPS_MEMBERS):
                        continue
                idx_map.setdefault((lt, pm, lv), []).append((num, off, ln))
            for lst in idx_map.values():
                lst.sort(key=lambda t: t[0])

            with self._mem_lock:
                self._index_cache[key] = idx_map
                self._index_cache.move_to_end(key)
                while len(self._index_cache) > 240:
                    self._index_cache.popitem(last=False)
            return idx_map
        finally:
            lock.release()

    def _fetch_det_var(
        self,
        run_id: str,
        step: int,
        param_codes: Sequence[str] | str,
        levtype: str = "sfc",
        levelist: str = "",
        kind: str = "oper0p1_sfc",
        target_lats: Optional[np.ndarray] = None,
        target_lons: Optional[np.ndarray] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> Tuple[np.ndarray, str]:
        codes = (param_codes,) if isinstance(param_codes, str) else tuple(param_codes)
        idx_map = self._get_index_map(run_id, kind, step, cancel_event=cancel_event)
        entries = None
        chosen = ""
        for code in codes:
            cand = idx_map.get((levtype, code, str(levelist)))
            if cand:
                entries = cand
                chosen = code
                break
        if not entries:
            raise RuntimeError(
                f"ECMWF IFS Feld {codes} (levtype={levtype}, level={levelist}, kind={kind}) fehlt in {run_id} +{step}h."
            )
        _num, off, ln = entries[0]
        rel_grib = self._rel_path(run_id, kind, step, "grib2")
        raw = self._http_fetch(rel_grib, byte_range=(off, off + ln - 1), timeout=35, retries=3, cancel_event=cancel_event)
        tlats = IFS_DET_LATS if target_lats is None else target_lats
        tlons = IFS_DET_LONS if target_lons is None else target_lons
        return _decode_ecmwf_europe_with_units(raw, tlats, tlons)

    def _fetch_eps_var(
        self,
        run_id: str,
        step: int,
        param_codes: Sequence[str] | str,
        levtype: str = "sfc",
        workers: int = IFS_DOWNLOAD_WORKERS,
        cancel_event: Optional[threading.Event] = None,
        progress_cb: Optional[Callable[[int, int], None]] = None,
        pool: Optional[concurrent.futures.ThreadPoolExecutor] = None,
    ) -> Tuple[np.ndarray, str]:
        codes = (param_codes,) if isinstance(param_codes, str) else tuple(param_codes)
        idx_map = self._get_index_map(run_id, "pf", step, cancel_event=cancel_event)
        entries = None
        for code in codes:
            cand = idx_map.get((levtype, code, ""))
            if cand:
                entries = cand
                break
        if not entries:
            raise RuntimeError(f"ECMWF IFS-EPS Feld {codes} fehlt in {run_id} +{step}h (enfo).")

        valid_entries = [(num, off, ln) for num, off, ln in entries if 1 <= num <= IFS_EPS_MEMBERS]
        if not valid_entries:
            raise RuntimeError(f"ECMWF IFS-EPS Feld {codes} hat keine gültigen pf-Member in {run_id} +{step}h.")
        chunks = ecmwf_http.coalesce_ranges(valid_entries, max_gap=65536, max_chunk=4 * 1024 * 1024)

        rel_grib = self._rel_path(run_id, "pf", step, "grib2")
        stack = np.full((IFS_EPS_MEMBERS, IFS_EPS_NY, IFS_EPS_NX), np.nan, dtype=np.float32)
        units_lock = threading.Lock()
        units_val = ""
        total_members = len(valid_entries)
        done_members = 0
        done_lock = threading.Lock()

        def _fetch_chunk(chunk: Tuple[int, int, List[Tuple[Any, int, int]]]) -> None:
            nonlocal done_members, units_val
            c_start, c_end, c_items = chunk
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("Preload abgebrochen")
            blob = self._http_fetch(rel_grib, byte_range=(c_start, c_end), timeout=35, retries=3, cancel_event=cancel_event)
            raw_items = [
                (int(num), blob[off - c_start : off - c_start + ln])
                for num, off, ln in c_items
                if 1 <= int(num) <= IFS_EPS_MEMBERS
            ]
            decoded = grib_mp_worker.decode_aifs_messages_parallel(
                raw_items, IFS_EPS_LATS, IFS_EPS_LONS, use_mp=(len(raw_items) >= 2), return_units=True
            )
            local_u = ""
            for num, arr_eu, u_item in decoded:
                stack[num - 1] = arr_eu
                if not local_u and u_item:
                    local_u = u_item
            if local_u:
                with units_lock:
                    if not units_val:
                        units_val = local_u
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
        return stack, units_val

    # ---------------- Lauf-Erkennung ----------------

    def list_complete_runs(self, force: bool = False, limit: int = IFS_MAX_AVAILABLE_RUNS) -> List[str]:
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

            max_h_map: Dict[str, int] = dict(self._run_max_hours)

            def _check_run(rid: str) -> Tuple[str, int]:
                exp_h = expected_max_hour(rid)
                op_sfc = self._rel_path(rid, "oper0p1_sfc", exp_h, "index")
                enfo = self._rel_path(rid, "pf", exp_h, "index")
                if self._http_exists_rel(op_sfc) and self._http_exists_rel(enfo):
                    return rid, exp_h
                return rid, 0

            found: List[str] = []
            batch1 = candidates[: min(len(candidates), limit + 3)]
            batch2 = candidates[len(batch1):]
            try:
                with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                    for batch in (batch1, batch2):
                        if not batch or len(found) >= limit:
                            break
                        for rid, mh in pool.map(_check_run, batch):
                            if mh > 0:
                                found.append(rid)
                                max_h_map[rid] = mh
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
                            max_h_map.setdefault(rid_c, expected_max_hour(rid_c))
                if found:
                    found.sort(reverse=True)
                    found = found[:limit]

            if not found:
                if self._available_runs:
                    return list(self._available_runs[:limit])
                if self._active_run:
                    return [self._active_run]
                raise RuntimeError("Kein vollständiger ECMWF IFS / IFS-EPS Lauf verfügbar.")

            newest = found[0]
            if self._active_run and self._active_run != newest and newest not in self._available_runs:
                self._clear_mem_caches(keep_run_id=newest)
            self._available_runs = list(found)
            self._run_max_hours = max_h_map
            self._active_run = newest
            self._active_run_checked_at = time.time()
            desc = ", ".join(f"{r} ({max_h_map.get(r, 144)}h)" for r in found)
            print(f"[IFS] Verfügbare Läufe ({len(found)}): {desc}", flush=True)
            return list(found[:limit])

    def find_latest_complete_run(self, force: bool = False) -> str:
        return self.list_complete_runs(force=force, limit=IFS_MAX_AVAILABLE_RUNS)[0]

    def _run_dir(self, run_id: str, create: bool = True) -> pathlib.Path:
        d = self.cache_dir / base_mod.run_to_slug(run_id)
        if create:
            d.mkdir(parents=True, exist_ok=True)
        return d

    # ---------------- Cache-Prüfung & Hilfs-Stunden ----------------

    @staticmethod
    def _window_sub_hours(hour: int, win_h: int, max_h: int) -> List[int]:
        h = int(hour)
        if h <= 0:
            return [0]
        lo = max(0, h - int(win_h))
        return [sh for sh in det_hours_for_max(max_h) if lo < sh <= h]

    @staticmethod
    def _temp24h_eps_sub_hours(hour: int) -> List[int]:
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
        if param in IFS_PREC_WINDOWS:
            if h == 0:
                return True
            prev_h = max(0, h - IFS_PREC_WINDOWS[param])
            return self.is_det_cached(run_id, "tot_prec", h, files_set=files_set) and self.is_det_cached(run_id, "tot_prec", prev_h, files_set=files_set)
        if param in IFS_SNOW_WINDOWS:
            if h == 0:
                return True
            prev_h = max(0, h - IFS_SNOW_WINDOWS[param])
            return self.is_det_cached(run_id, "snow_prec", h, files_set=files_set) and self.is_det_cached(run_id, "snow_prec", prev_h, files_set=files_set)
        if param == "gust24h":
            if h > IFS_GUST_MAX_HOUR:
                return False
            if h == 0:
                return True
            rmax = min(self.get_run_max_hour(run_id), IFS_GUST_MAX_HOUR)
            subs = [sh for sh in self._window_sub_hours(h, 24, rmax) if (sh % 6 == 0 or sh == 3 or sh == h)]
            return bool(subs) and all(self.is_det_cached(run_id, "gust6h", sh, files_set=files_set) for sh in subs)
        if param == "gust6h":
            if h > IFS_GUST_MAX_HOUR:
                return False
            if h == 0:
                return True
            return (f"det_VMAX_10M_6H_h{h:03d}.npy" in files_set) if files_set is not None else (self._run_dir(run_id, create=False) / f"det_VMAX_10M_6H_h{h:03d}.npy").exists()
        if param == "sun6h":
            if h == 0:
                return True
            if h % 6 != 0:
                return False
            return (f"det_SUN_6H_h{h:03d}.npy" in files_set) if files_set is not None else (self._run_dir(run_id, create=False) / f"det_SUN_6H_h{h:03d}.npy").exists()
        if param in ("sun12h", "sun24h"):
            if h <= 0 or h % 6 != 0:
                return False
            win = 12 if param == "sun12h" else 24
            subs = self._sun_6h_sub_hours(h, win)
            if not subs:
                return False
            if files_set is not None:
                return all(f"det_SUN_6H_h{sh:03d}.npy" in files_set for sh in subs)
            rd = self._run_dir(run_id, create=False)
            return all((rd / f"det_SUN_6H_h{sh:03d}.npy").exists() for sh in subs)
        if param not in IFS_PARAM_CONFIG:
            return False
        ck = IFS_PARAM_CONFIG[param]["cache_key"]
        return (f"det_{ck}_h{h:03d}.npy" in files_set) if files_set is not None else (self._run_dir(run_id, create=False) / f"det_{ck}_h{h:03d}.npy").exists()

    def is_eps_cached(
        self,
        run_id: str,
        param: str,
        hour: int,
        files_set: Optional[set] = None,
        gust_fast: bool = False,
        allow_fast_fallback: bool = True,
    ) -> bool:
        if param != "sun6h" and param in IFS_PARAM_CONFIG and not IFS_PARAM_CONFIG[param].get("eps_supported", True):
            return False
        h = int(hour)
        if param in IFS_GUST_PARAMS and h > IFS_GUST_MAX_HOUR:
            return False
        if param in ("tot_prec", "snow_prec", "gust6h", "gust24h") and h == 0:
            return True
        if param in IFS_PREC_WINDOWS:
            prev_h = max(0, h - IFS_PREC_WINDOWS[param])
            return self.is_eps_cached(run_id, "tot_prec", h, files_set=files_set) and self.is_eps_cached(run_id, "tot_prec", prev_h, files_set=files_set)
        if param in IFS_SNOW_WINDOWS:
            prev_h = max(0, h - IFS_SNOW_WINDOWS[param])
            return self.is_eps_cached(run_id, "snow_prec", h, files_set=files_set) and self.is_eps_cached(run_id, "snow_prec", prev_h, files_set=files_set)
        if param in ("tmax24h", "tmin24h"):
            return all(self.is_eps_cached(run_id, "t2m", sh, files_set=files_set) for sh in self._temp24h_eps_sub_hours(h))
        if param == "gust24h":
            subs = [sh for sh in range(max(6, h - 18), h + 1, 6)]
            return bool(subs) and all(
                self.is_eps_cached(
                    run_id, "gust6h", sh, files_set=files_set,
                    gust_fast=gust_fast, allow_fast_fallback=allow_fast_fallback,
                )
                for sh in subs
            )
        if param == "gust6h":
            rd = self._run_dir(run_id, create=False)
            if base_mod.eps_cache_exists(rd, self._eps_stem("VMAX_10M_6H", h), files_set=files_set):
                return True
            if h <= 144 and (gust_fast or allow_fast_fallback):
                return base_mod.eps_cache_exists(rd, self._eps_stem("VMAX_10M_6H_FAST", h), files_set=files_set)
            return False
        if param == "sun6h":
            if h == 0:
                return True
            if h % 6 != 0:
                return False
            return base_mod.eps_cache_exists(self._run_dir(run_id, create=False), self._eps_stem("SUN_6H", h), files_set=files_set)
        if param in ("sun12h", "sun24h"):
            if h <= 0 or h % 6 != 0:
                return False
            win = 12 if param == "sun12h" else 24
            subs = self._sun_6h_sub_hours(h, win)
            rd = self._run_dir(run_id, create=False)
            return bool(subs) and all(
                base_mod.eps_cache_exists(rd, self._eps_stem("SUN_6H", sh), files_set=files_set) for sh in subs
            )
        if param not in IFS_PARAM_CONFIG:
            return False
        ck = IFS_PARAM_CONFIG[param]["cache_key"]
        return base_mod.eps_cache_exists(self._run_dir(run_id, create=False), self._eps_stem(ck, h), files_set=files_set)

    # ---------------- Hauptlauf-Abruf (oper 0p1 sfc + 0p25 pl) ----------------

    def _get_det_ssrd(self, run_id: str, hour: int, cancel_event: Optional[threading.Event] = None) -> np.ndarray:
        h = int(hour)
        if h <= 0:
            return np.zeros((IFS_DET_NY, IFS_DET_NX), dtype=np.float32)
        key = (run_id, h)
        with self._mem_lock:
            hit = self._det_ssrd_cache.get(key)
            if hit is not None:
                self._det_ssrd_cache.move_to_end(key)
                return hit
        lock = self._get_lock(f"ifs:det:ssrd:{run_id}:{h}")
        base_mod._acquire_lock_cancellable(lock, cancel_event)
        try:
            with self._mem_lock:
                hit = self._det_ssrd_cache.get(key)
                if hit is not None:
                    self._det_ssrd_cache.move_to_end(key)
                    return hit
            arr, _u = self._fetch_det_var(run_id, h, "ssrd", cancel_event=cancel_event)
            arr = np.where(np.isfinite(arr) & (arr < 0.0), 0.0, arr).astype(np.float32)
            with self._mem_lock:
                self._det_ssrd_cache[key] = arr
                self._det_ssrd_cache.move_to_end(key)
                while len(self._det_ssrd_cache) > 64:
                    self._det_ssrd_cache.popitem(last=False)
            return arr
        finally:
            lock.release()

    def _get_det_raw_gust_step(self, run_id: str, step: int, cancel_event: Optional[threading.Event] = None) -> np.ndarray:
        st = int(step)
        key = (run_id, st)
        with self._mem_lock:
            hit = self._det_gust3_cache.get(key)
            if hit is not None:
                self._det_gust3_cache.move_to_end(key)
                return hit
        lock = self._get_lock(f"ifs:det:gustraw:{run_id}:{st}")
        base_mod._acquire_lock_cancellable(lock, cancel_event)
        try:
            with self._mem_lock:
                hit = self._det_gust3_cache.get(key)
                if hit is not None:
                    self._det_gust3_cache.move_to_end(key)
                    return hit
            codes = ("10fg3", "10fg", "10fg6") if st <= 144 else ("10fg", "10fg6", "10fg3")
            arr_ms, _u = self._fetch_det_var(run_id, st, codes, cancel_event=cancel_event)
            arr = np.where(np.isfinite(arr_ms), np.maximum(0.0, arr_ms * np.float32(3.6)), np.nan).astype(np.float32)
            with self._mem_lock:
                self._det_gust3_cache[key] = arr
                self._det_gust3_cache.move_to_end(key)
                while len(self._det_gust3_cache) > 64:
                    self._det_gust3_cache.popitem(last=False)
            return arr
        finally:
            lock.release()

    def _compute_and_save_det_levels(
        self,
        run_id: str,
        hour: int,
        enforce_cache: bool = True,
        cancel_event: Optional[threading.Event] = None,
    ) -> Tuple[np.ndarray, np.ndarray]:
        """Lädt einmalig 0p25/oper Druckflächen (t, gh, r) + Boden (2t, 2d) gebündelt und speichert HZEROCL & SNOWLMT."""
        h = int(hour)
        hz_path = self._det_path(run_id, "HZEROCL", h)
        sn_path = self._det_path(run_id, "SNOWLMT", h)
        lock = self._get_lock(f"ifs:det:levels:{run_id}:{h}")
        base_mod._acquire_lock_cancellable(lock, cancel_event)
        try:
            if hz_path.exists() and sn_path.exists():
                hz = base_mod._safe_load_npy(hz_path)
                sn = base_mod._safe_load_npy(sn_path)
                if hz is not None and sn is not None:
                    sn = _normalize_legacy_snowlmt(sn)
                    self._put_det_mem(run_id, "hzerocl", h, hz)
                    self._put_det_mem(run_id, "snowlmt", h, sn)
                    return hz, sn

            _hd, _ld, hsurf_eps, _le = self._ensure_topo()
            tasks: List[Tuple[str, str, str]] = [
                ("sfc", "2t", ""),
                ("sfc", "2d", ""),
            ]
            for lv in IFS_PL_LEVELS:
                lv_s = str(lv)
                tasks.append(("pl", "t", lv_s))
                tasks.append(("pl", "gh", lv_s))
                tasks.append(("pl", "r", lv_s))

            # Gebündelter Download über wenige Range-Chunks statt 20 Einzel-Requests + 8-Thread-Pool
            idx_map = self._get_index_map(run_id, "oper0p25", h, cancel_event=cancel_event)
            index_entries: List[Tuple[Tuple[str, str, str], int, int]] = []
            for key_t in tasks:
                cand = idx_map.get(key_t)
                if not cand:
                    raise RuntimeError(f"ECMWF IFS Feld {key_t} fehlt in {run_id} +{h}h (oper0p25).")
                _num, off, ln = cand[0]
                index_entries.append((key_t, off, ln))

            rel_grib = self._rel_path(run_id, "oper0p25", h, "grib2")
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                raw_blobs = _IFS_CLIENT.fetch_det_vars_batched(
                    rel_grib,
                    index_entries,
                    max_gap=65536,
                    max_chunk=4 * 1024 * 1024,
                    timeout=35,
                    cancel_event=cancel_event,
                    pool=pool,
                )

            results: Dict[Tuple[str, str, str], Tuple[np.ndarray, str]] = {}
            for key_t in tasks:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("Preload abgebrochen")
                results[key_t] = _decode_ecmwf_europe_with_units(raw_blobs[key_t], IFS_EPS_LATS, IFS_EPS_LONS)

            t2m_c = (results[("sfc", "2t", "")][0] - np.float32(273.15)).astype(np.float32)
            td2m_c = (results[("sfc", "2d", "")][0] - np.float32(273.15)).astype(np.float32)
            rh2m = _rh_from_t_td(t2m_c, td2m_c)
            tw2m = aicon_mod._wet_bulb_stull(t2m_c, rh2m)

            t_list = []
            gh_list = []
            tw_list = []
            for lv in IFS_PL_LEVELS:
                lv_s = str(lv)
                t_c = (results[("pl", "t", lv_s)][0] - np.float32(273.15)).astype(np.float32)
                gh_raw, gh_u = results[("pl", "gh", lv_s)]
                gh_m = _normalize_gh_m(gh_raw, gh_u)
                r_pct = np.clip(results[("pl", "r", lv_s)][0], np.float32(1.0), np.float32(100.0)).astype(np.float32)
                tw_c = aicon_mod._wet_bulb_stull(t_c, r_pct)
                t_list.append(t_c)
                gh_list.append(gh_m)
                tw_list.append(tw_c)

            t_stack = np.stack(t_list, axis=0)
            gh_stack = np.stack(gh_list, axis=0)
            tw_stack = np.stack(tw_list, axis=0)

            hz_eps = _find_isotherm_height(t_stack, gh_stack, t2m_c, hsurf_eps, target=0.0, ground_as_nan=False)
            sn_eps = _find_isotherm_height(tw_stack, gh_stack, tw2m, hsurf_eps, target=0.5, ground_as_nan=True)
            hz_det = np.round(_upsample_eps_to_det(hz_eps, nan_safe=False), 1).astype(np.float32)
            sn_det = np.round(_upsample_eps_to_det(sn_eps, nan_safe=True), 1).astype(np.float32)

            _atomic_save_npy(hz_path, hz_det)
            _atomic_save_npy(sn_path, sn_det)
            self._put_det_mem(run_id, "hzerocl", h, hz_det)
            self._put_det_mem(run_id, "snowlmt", h, sn_det)
            if enforce_cache:
                self.enforce_cache_limit(keep_run_id=run_id)
            return hz_det, sn_det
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

        lock = self._get_lock(f"ifs:det:sun6h:{run_id}")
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

            hsurf_det, _ld, _he, _le = self._ensure_topo()
            lat2d, lon2d = np.meshgrid(IFS_DET_LATS, IFS_DET_LONS, indexing="ij")
            run_dt = base_mod.parse_run_dt(run_id)
            zeros = np.zeros((IFS_DET_NY, IFS_DET_NX), dtype=np.float32)

            solar_cache: Dict[int, Tuple[np.ndarray, np.ndarray]] = {}
            daylight_missing: List[int] = []
            for sh in still_missing:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("Preload abgebrochen")
                astro_h, ghi_cs, max_elev = aifs_mod._compute_solar_clearsky_6h(
                    lat2d, lon2d, hsurf_det, run_dt + dt.timedelta(hours=sh)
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
                    sun_6h = aifs_mod._sun_6h_from_ssrd(ssrd_map[sh - 6], ssrd_map[sh], astro_h, ghi_cs)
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
        rmax = self.get_run_max_hour(run_id)
        if not is_valid_det_hour(h, rmax):
            raise ValueError(f"ECMWF IFS Lauf {run_id} unterstützt +{h}h nicht (Horizont: {rmax}h, 3h bis 144h, 6h bis 240h).")
        if param in IFS_GUST_PARAMS and h > IFS_GUST_MAX_HOUR:
            raise ValueError(f"Windböen im IFS sind auf +{IFS_GUST_MAX_HOUR}h begrenzt (angefragt: +{h}h).")
        if param in IFS_3H_PARAMS and h > 144:
            raise ValueError(f"{param} ist im IFS nur bis +144h verfügbar (ab +150h nur 6h-Schritte).")

        if param in ("tot_prec", "snow_prec", "gust6h", "gust24h") and h == 0:
            return np.zeros((IFS_DET_NY, IFS_DET_NX), dtype=np.float32)

        if param in IFS_PREC_WINDOWS:
            if h == 0:
                return np.zeros((IFS_DET_NY, IFS_DET_NX), dtype=np.float32)
            prev_h = max(0, h - IFS_PREC_WINDOWS[param])
            cur = self.get_det_grid(run_id, "tot_prec", h, enforce_cache=enforce_cache, cancel_event=cancel_event)
            if prev_h == 0:
                return cur
            prev = self.get_det_grid(run_id, "tot_prec", prev_h, enforce_cache=enforce_cache, cancel_event=cancel_event)
            return np.where(np.isfinite(cur) & np.isfinite(prev), np.maximum(0.0, cur - prev), np.nan).astype(np.float32)

        if param in IFS_SNOW_WINDOWS:
            if h == 0:
                return np.zeros((IFS_DET_NY, IFS_DET_NX), dtype=np.float32)
            prev_h = max(0, h - IFS_SNOW_WINDOWS[param])
            cur = self.get_det_grid(run_id, "snow_prec", h, enforce_cache=enforce_cache, cancel_event=cancel_event)
            if prev_h == 0:
                return cur
            prev = self.get_det_grid(run_id, "snow_prec", prev_h, enforce_cache=enforce_cache, cancel_event=cancel_event)
            return np.where(np.isfinite(cur) & np.isfinite(prev), np.maximum(0.0, cur - prev), np.nan).astype(np.float32)

        if param == "gust24h":
            rmax_g = min(rmax, IFS_GUST_MAX_HOUR)
            subs = [sh for sh in self._window_sub_hours(h, 24, rmax_g) if (sh % 6 == 0 or sh == 3 or sh == h)]
            arrs = [self.get_det_grid(run_id, "gust6h", sh, enforce_cache=enforce_cache, cancel_event=cancel_event) for sh in subs]
            return np.fmax.reduce(arrs).astype(np.float32)

        if param == "sun6h":
            if h == 0:
                return np.zeros((IFS_DET_NY, IFS_DET_NX), dtype=np.float32)
            if h % 6 != 0:
                raise ValueError(f"sun6h ist im IFS nur in 6h-Schritten verfügbar (angefragt: +{h}h).")
            return self._ensure_det_sun_6h(run_id, [h], enforce_cache=enforce_cache, cancel_event=cancel_event)[h]

        if param in ("sun12h", "sun24h"):
            if h == 0:
                return np.zeros((IFS_DET_NY, IFS_DET_NX), dtype=np.float32)
            if h % 6 != 0:
                raise ValueError(f"{param} ist im IFS nur in 6h-Schritten verfügbar (angefragt: +{h}h).")
            win = 12 if param == "sun12h" else 24
            subs = self._sun_6h_sub_hours(h, win)
            blocks = self._ensure_det_sun_6h(run_id, subs, enforce_cache=enforce_cache, cancel_event=cancel_event)
            total = np.zeros((IFS_DET_NY, IFS_DET_NX), dtype=np.float32)
            for sh in subs:
                total = total + np.nan_to_num(blocks[sh], nan=0.0)
            return np.round(total, 2).astype(np.float32)

        if param not in IFS_PARAM_CONFIG:
            raise ValueError(f"Unbekannter IFS-Parameter: {param}")

        mem = self._get_det_mem(run_id, param, h)
        if mem is not None:
            return mem

        ck = IFS_PARAM_CONFIG[param]["cache_key"]
        path = self._det_path(run_id, ck, h)
        if path.exists():
            arr = base_mod._safe_load_npy(path)
            if arr is not None:
                if param == "snowlmt":
                    arr = _normalize_legacy_snowlmt(arr)
                self._put_det_mem(run_id, param, h, arr)
                return arr

        if param in ("hzerocl", "snowlmt"):
            hz_det, sn_det = self._compute_and_save_det_levels(run_id, h, enforce_cache=enforce_cache, cancel_event=cancel_event)
            return hz_det if param == "hzerocl" else sn_det

        lock = self._get_lock(f"ifs:det:{run_id}:{ck}:{h}")
        base_mod._acquire_lock_cancellable(lock, cancel_event)
        try:
            mem = self._get_det_mem(run_id, param, h)
            if mem is not None:
                return mem
            if path.exists():
                arr = base_mod._safe_load_npy(path)
                if arr is not None:
                    if param == "snowlmt":
                        arr = _normalize_legacy_snowlmt(arr)
                    self._put_det_mem(run_id, param, h, arr)
                    return arr

            if param == "t2m":
                raw, _u = self._fetch_det_var(run_id, h, "2t", cancel_event=cancel_event)
                arr = (raw - np.float32(273.15)).astype(np.float32)
            elif param in ("tmax24h", "tmin24h"):
                if h == 0:
                    raw, _u = self._fetch_det_var(run_id, 0, "2t", cancel_event=cancel_event)
                    arr = (raw - np.float32(273.15)).astype(np.float32)
                else:
                    subs = self._window_sub_hours(h, 24, rmax)
                    if not subs:
                        subs = [h]
                    is_max = param == "tmax24h"
                    # Versuche erst dedizierte Extrem-Shortnames; Fallback auf gecachtes t2m (verhindert 3x 2t-Download)
                    def _fetch_ext(sh: int) -> np.ndarray:
                        codes = ("mx2t3", "mx2t6", "mx2t") if (is_max and sh <= 144) else (
                            ("mx2t6", "mx2t3", "mx2t") if is_max else (
                                ("mn2t3", "mn2t6", "mn2t") if sh <= 144 else ("mn2t6", "mn2t3", "mn2t")
                            )
                        )
                        try:
                            raw_e, _u = self._fetch_det_var(run_id, sh, codes, cancel_event=cancel_event)
                            return (raw_e - np.float32(273.15)).astype(np.float32)
                        except Exception:
                            return self.get_det_grid(run_id, "t2m", sh, enforce_cache=False, cancel_event=cancel_event)

                    with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(subs))) as pool:
                        step_vals = list(pool.map(_fetch_ext, subs))
                    arr = (np.fmax.reduce(step_vals) if is_max else np.fmin.reduce(step_vals)).astype(np.float32)
            elif param == "tot_prec":
                raw, u = self._fetch_det_var(run_id, h, "tp", cancel_event=cancel_event)
                arr = _normalize_precip_mm(raw, u)
            elif param == "snow_prec":
                raw, u = self._fetch_det_var(run_id, h, "sf", cancel_event=cancel_event)
                arr = _normalize_precip_mm(raw, u)
            elif param == "h_snow":
                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                    fsd = pool.submit(self._fetch_det_var, run_id, h, "sd", "sfc", "", "oper0p1_sfc", None, None, cancel_event)
                    frsn = pool.submit(self._fetch_det_var, run_id, h, "rsn", "sfc", "", "oper0p1_sfc", None, None, cancel_event)
                    (sd_arr, sd_u), (rsn_arr, _rsn_u) = fsd.result(), frsn.result()
                arr = _normalize_snow_depth_cm(sd_arr, sd_u, rsn_arr)
            elif param == "clct":
                raw, u = self._fetch_det_var(run_id, h, "tcc", cancel_event=cancel_event)
                arr = _normalize_cloud_pct(raw, u)
            elif param == "pmsl":
                raw, _u = self._fetch_det_var(run_id, h, "msl", cancel_event=cancel_event)
                arr = np.round(raw / np.float32(100.0), 1).astype(np.float32)
            elif param == "gust6h":
                if h == 3:
                    arr = self._get_det_raw_gust_step(run_id, 3, cancel_event=cancel_event)
                elif h <= 144:
                    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                        fg_prev = pool.submit(self._get_det_raw_gust_step, run_id, h - 3, cancel_event)
                        fg_cur = pool.submit(self._get_det_raw_gust_step, run_id, h, cancel_event)
                        arr = np.fmax(fg_prev.result(), fg_cur.result()).astype(np.float32)
                else:
                    # 150..180h: 10fg ist bereits volle 6h-Maximalböe
                    arr = self._get_det_raw_gust_step(run_id, h, cancel_event=cancel_event)
            else:
                raise ValueError(f"Unbekannter IFS-Parameter: {param}")

            _atomic_save_npy(path, arr)
            self._put_det_mem(run_id, param, h, arr)
            if enforce_cache:
                self.enforce_cache_limit(keep_run_id=run_id)
            return arr
        finally:
            lock.release()

    # ---------------- 50-Member-Ensemble-Abruf (enfo 0p25) ----------------

    def _get_eps_ssrd(
        self,
        run_id: str,
        hour: int,
        workers: int = IFS_DOWNLOAD_WORKERS,
        cancel_event: Optional[threading.Event] = None,
        progress_cb: Optional[Callable[[int, int], None]] = None,
        pool: Optional[concurrent.futures.ThreadPoolExecutor] = None,
    ) -> np.ndarray:
        h = int(hour)
        if h <= 0:
            return np.zeros((IFS_EPS_MEMBERS, IFS_EPS_NY, IFS_EPS_NX), dtype=np.float32)
        key = (run_id, h)
        with self._mem_lock:
            hit = self._eps_ssrd_cache.get(key)
            if hit is not None:
                self._eps_ssrd_cache.move_to_end(key)
                return hit
        lock = self._get_lock(f"ifs:eps:ssrd:{run_id}:{h}")
        base_mod._acquire_lock_cancellable(lock, cancel_event)
        try:
            with self._mem_lock:
                hit = self._eps_ssrd_cache.get(key)
                if hit is not None:
                    self._eps_ssrd_cache.move_to_end(key)
                    return hit
            stack, _u = self._fetch_eps_var(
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
        workers: int = IFS_DOWNLOAD_WORKERS,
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

        lock = self._get_lock(f"ifs:eps:sun6h:{run_id}")
        base_mod._acquire_lock_cancellable(lock, cancel_event)
        try:
            still_missing: List[int] = []
            for sh in missing:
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
                        still_missing.append(sh)
            if not still_missing:
                return out

            _hd, _ld, hsurf_eps, _le = self._ensure_topo()
            lat2d, lon2d = np.meshgrid(IFS_EPS_LATS, IFS_EPS_LONS, indexing="ij")
            run_dt = base_mod.parse_run_dt(run_id)
            zeros_stack = np.zeros((IFS_EPS_MEMBERS, IFS_EPS_NY, IFS_EPS_NX), dtype=np.float32)

            solar_cache: Dict[int, Tuple[np.ndarray, np.ndarray]] = {}
            daylight_missing: List[int] = []
            for sh in still_missing:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("Preload abgebrochen")
                astro_h, ghi_cs, max_elev = aifs_mod._compute_solar_clearsky_6h(
                    lat2d, lon2d, hsurf_eps, run_dt + dt.timedelta(hours=sh)
                )
                if max_elev < 0.5:
                    base_mod.save_eps_stack(run_dir, self._eps_stem("SUN_6H", sh), zeros_stack)
                    if return_arrays:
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
                        sun_6h = aifs_mod._sun_6h_from_ssrd(ssrd_map[k - 6], ssrd_map[k], astro_h[None, :, :], ghi_cs[None, :, :])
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
                        sun_6h = aifs_mod._sun_6h_from_ssrd(ssrd_map[sh - 6], ssrd_map[sh], astro_h[None, :, :], ghi_cs[None, :, :])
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
        workers: int = IFS_DOWNLOAD_WORKERS,
        gust_fast: bool = False,
        allow_fast_fallback: bool = True,
        cancel_event: Optional[threading.Event] = None,
        progress_cb: Optional[Callable[[int, int], None]] = None,
        pool: Optional[concurrent.futures.ThreadPoolExecutor] = None,
        enforce_cache: bool = True,
    ) -> np.ndarray:
        h = int(hour)
        rmax = self.get_run_max_hour(run_id)
        if not is_valid_eps_hour(h, rmax):
            raise ValueError(f"ECMWF IFS-EPS Lauf {run_id} unterstützt +{h}h nicht (6h-Schritte bis +{rmax}h).")
        if param in IFS_GUST_PARAMS and h > IFS_GUST_MAX_HOUR:
            raise ValueError(f"Windböen im IFS-EPS sind auf +{IFS_GUST_MAX_HOUR}h begrenzt (angefragt: +{h}h).")

        # sun6h vor dem IFS_PARAM_CONFIG-Check behandeln!
        if param == "sun6h":
            if h == 0:
                return np.zeros((IFS_EPS_MEMBERS, IFS_EPS_NY, IFS_EPS_NX), dtype=np.float32)
            return self._ensure_eps_sun_6h(run_id, [h], workers=workers, cancel_event=cancel_event, progress_cb=progress_cb, enforce_cache=enforce_cache)[h]

        if param not in IFS_PARAM_CONFIG or not IFS_PARAM_CONFIG[param].get("eps_supported", True):
            raise ValueError(f"{param} ist im IFS-EPS nicht verfügbar (nur Hauptlauf).")

        if param in ("tot_prec", "snow_prec", "gust6h", "gust24h") and h == 0:
            return np.zeros((IFS_EPS_MEMBERS, IFS_EPS_NY, IFS_EPS_NX), dtype=np.float32)

        if param in IFS_PREC_WINDOWS:
            prev_h = max(0, h - IFS_PREC_WINDOWS[param])
            cur = self.get_eps_grid(run_id, "tot_prec", h, workers=workers, cancel_event=cancel_event, pool=pool, enforce_cache=enforce_cache)
            if prev_h == 0:
                return cur
            prev = self.get_eps_grid(run_id, "tot_prec", prev_h, workers=workers, cancel_event=cancel_event, pool=pool, enforce_cache=enforce_cache)
            return np.where(np.isfinite(cur) & np.isfinite(prev), np.maximum(0.0, cur - prev), np.nan).astype(np.float32)

        if param in IFS_SNOW_WINDOWS:
            prev_h = max(0, h - IFS_SNOW_WINDOWS[param])
            cur = self.get_eps_grid(run_id, "snow_prec", h, workers=workers, cancel_event=cancel_event, pool=pool, enforce_cache=enforce_cache)
            if prev_h == 0:
                return cur
            prev = self.get_eps_grid(run_id, "snow_prec", prev_h, workers=workers, cancel_event=cancel_event, pool=pool, enforce_cache=enforce_cache)
            return np.where(np.isfinite(cur) & np.isfinite(prev), np.maximum(0.0, cur - prev), np.nan).astype(np.float32)

        if param in ("tmax24h", "tmin24h"):
            subs = self._temp24h_eps_sub_hours(h)
            arrs = [
                self.get_eps_grid(run_id, "t2m", sh, workers=workers, cancel_event=cancel_event, pool=pool, enforce_cache=enforce_cache)
                for sh in subs
            ]
            stacked = np.stack(arrs, axis=0)
            return (np.nanmax(stacked, axis=0) if param == "tmax24h" else np.nanmin(stacked, axis=0)).astype(np.float32)

        if param == "gust24h":
            subs = [sh for sh in range(max(6, h - 18), h + 1, 6)]
            use_fast_24 = bool(
                gust_fast
                and not all(
                    self.is_eps_cached(run_id, "gust6h", k, gust_fast=False, allow_fast_fallback=False)
                    for k in subs
                )
            )
            arrs = [
                self.get_eps_grid(
                    run_id, "gust6h", sh, workers=workers,
                    gust_fast=use_fast_24, allow_fast_fallback=allow_fast_fallback,
                    cancel_event=cancel_event, pool=pool, enforce_cache=enforce_cache,
                )
                for sh in subs
            ]
            return np.fmax.reduce(arrs).astype(np.float32)

        if param in ("sun12h", "sun24h"):
            if h == 0:
                return np.zeros((IFS_EPS_MEMBERS, IFS_EPS_NY, IFS_EPS_NX), dtype=np.float32)
            win = 12 if param == "sun12h" else 24
            subs = self._sun_6h_sub_hours(h, win)
            blocks = self._ensure_eps_sun_6h(run_id, subs, workers=workers, cancel_event=cancel_event, enforce_cache=enforce_cache)
            total = np.zeros((IFS_EPS_MEMBERS, IFS_EPS_NY, IFS_EPS_NX), dtype=np.float32)
            for sh in subs:
                total = total + np.nan_to_num(blocks[sh], nan=0.0)
            return np.round(total, 2).astype(np.float32)

        ck = IFS_PARAM_CONFIG[param]["cache_key"]
        run_dir = self._run_dir(run_id)
        use_fast_gust = bool(param == "gust6h" and h <= 144 and gust_fast)
        if param == "gust6h" and h <= 144:
            exact_stem = self._eps_stem("VMAX_10M_6H", h)
            fast_stem = self._eps_stem("VMAX_10M_6H_FAST", h)
            # Immer exakte Datei bevorzugen, falls bereits gecacht
            exact_mem = self._get_eps_raw_mem(run_id, "gust6h", h)
            if exact_mem is not None:
                return exact_mem
            exact_disk = base_mod.load_eps_stack(run_dir, exact_stem)
            if exact_disk is not None:
                self._put_eps_raw_mem(run_id, "gust6h", h, exact_disk)
                return exact_disk
            if use_fast_gust or allow_fast_fallback:
                fast_mem = self._get_eps_raw_mem(run_id, "gust6h_fast", h)
                if fast_mem is not None:
                    return fast_mem
                fast_disk = base_mod.load_eps_stack(run_dir, fast_stem)
                if fast_disk is not None:
                    self._put_eps_raw_mem(run_id, "gust6h_fast", h, fast_disk)
                    return fast_disk
        else:
            mem = self._get_eps_raw_mem(run_id, param, h)
            if mem is not None:
                return mem
            stem = self._eps_stem(ck, h)
            disk = base_mod.load_eps_stack(run_dir, stem)
            if disk is not None:
                self._put_eps_raw_mem(run_id, param, h, disk)
                return disk

        cache_param = "gust6h_fast" if use_fast_gust else param
        cache_ck = "VMAX_10M_6H_FAST" if use_fast_gust else ck
        stem = self._eps_stem(cache_ck, h)
        lock = self._get_lock(f"ifs:eps:{run_id}:{cache_ck}:{h}")
        base_mod._acquire_lock_cancellable(lock, cancel_event)
        try:
            disk = base_mod.load_eps_stack(run_dir, stem)
            if disk is not None:
                self._put_eps_raw_mem(run_id, cache_param, h, disk)
                return disk

            t0 = time.time()
            if param == "t2m":
                raw, _u = self._fetch_eps_var(run_id, h, "2t", workers=workers, cancel_event=cancel_event, progress_cb=progress_cb, pool=pool)
                stack = (raw - np.float32(273.15)).astype(np.float32)
            elif param == "tot_prec":
                raw, u = self._fetch_eps_var(run_id, h, "tp", workers=workers, cancel_event=cancel_event, progress_cb=progress_cb, pool=pool)
                stack = _normalize_precip_mm(raw, u)
            elif param == "snow_prec":
                raw, u = self._fetch_eps_var(run_id, h, "sf", workers=workers, cancel_event=cancel_event, progress_cb=progress_cb, pool=pool)
                stack = _normalize_precip_mm(raw, u)
            elif param == "clct":
                raw, u = self._fetch_eps_var(run_id, h, "tcc", workers=workers, cancel_event=cancel_event, progress_cb=progress_cb, pool=pool)
                stack = _normalize_cloud_pct(raw, u)
            elif param == "pmsl":
                raw, _u = self._fetch_eps_var(run_id, h, "msl", workers=workers, cancel_event=cancel_event, progress_cb=progress_cb, pool=pool)
                stack = np.round(raw / np.float32(100.0), 1).astype(np.float32)
            elif param == "gust6h":
                if h <= 144 and not use_fast_gust:
                    raw_prev, _u1 = self._fetch_eps_var(run_id, h - 3, ("10fg3", "10fg", "10fg6"), workers=workers, cancel_event=cancel_event, pool=pool)
                    raw_cur, _u2 = self._fetch_eps_var(run_id, h, ("10fg3", "10fg", "10fg6"), workers=workers, cancel_event=cancel_event, progress_cb=progress_cb, pool=pool)
                    stack = np.fmax(raw_prev, raw_cur) * np.float32(3.6)
                elif h <= 144 and use_fast_gust:
                    raw, _u = self._fetch_eps_var(run_id, h, ("10fg6", "10fg", "10fg3"), workers=workers, cancel_event=cancel_event, progress_cb=progress_cb, pool=pool)
                    stack = (raw * np.float32(3.6)).astype(np.float32)
                else:
                    raw, _u = self._fetch_eps_var(run_id, h, ("10fg", "10fg6", "10fg3"), workers=workers, cancel_event=cancel_event, progress_cb=progress_cb, pool=pool)
                    stack = (raw * np.float32(3.6)).astype(np.float32)
                stack = np.where(np.isfinite(stack), np.maximum(0.0, stack), np.nan).astype(np.float32)
            else:
                raise ValueError(f"Unbekannter IFS-EPS-Parameter: {param}")

            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("Preload abgebrochen")
            eps_dtype = np.float32 if param == "pmsl" else np.float16
            base_mod.save_eps_stack(run_dir, stem, stack, dtype=eps_dtype)
            sum_stem = f"gust6h_fast_h{h:03d}" if use_fast_gust else f"{param}_h{h:03d}"
            summary = base_mod.compute_and_save_eps_summary(run_dir, sum_stem, stack, dtype=eps_dtype)
            sum_param = "gust6h" if use_fast_gust else param
            self._put_eps_summary_mem((run_id, sum_param, h, use_fast_gust), summary)
            self._put_eps_raw_mem(run_id, cache_param, h, stack)
            if enforce_cache:
                self.enforce_cache_limit(keep_run_id=run_id)
            mode_note = " [Fast]" if use_fast_gust else ""
            print(
                f"[IFS-EPS] {cache_ck}{mode_note} +{h:03d}h ({IFS_EPS_MEMBERS} Member) geladen in {time.time() - t0:.1f} s",
                flush=True,
            )
            return stack
        finally:
            lock.release()

    # ---------------- Layer, Konturen & Isobaren-Overlay ----------------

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
        if param not in IFS_PARAM_CONFIG:
            raise ValueError(f"Unbekannter IFS-Parameter: {param}")
        if mode not in base_mod.VALID_MODES:
            raise ValueError(f"Unbekannter Modus: {mode}")
        cfg = IFS_PARAM_CONFIG[param]
        if mode != "det" and not cfg.get("eps_supported", True):
            raise ValueError(f"{cfg['label']} ist im IFS-EPS nicht verfügbar (nur Hauptlauf).")
        thr = cfg["default_threshold"] if threshold is None else float(threshold)
        op_norm = "le" if op == "le" else "ge"
        use_fast_label = False

        if mode == "det":
            field = self.get_det_grid(run_id, param, hour)
        elif mode == "eps_prob":
            use_fast_label = bool(
                param in IFS_GUST_PARAMS
                and int(hour) > 0
                and not self.is_eps_cached(run_id, param, hour, gust_fast=False, allow_fast_fallback=False)
                and (gust_fast or self.is_eps_cached(run_id, param, hour, gust_fast=True, allow_fast_fallback=True))
            )
            eps = self.get_eps_grid(
                run_id, param, hour,
                gust_fast=use_fast_label, allow_fast_fallback=use_fast_label,
            )
            valid = np.isfinite(eps)
            denom = np.sum(valid, axis=0)
            hits = np.sum((eps <= thr) if op_norm == "le" else (eps >= thr), axis=0)
            field = np.where(denom > 0, (hits / np.maximum(denom, 1)) * 100.0, np.nan)
        else:
            use_fast_label = bool(
                param in IFS_GUST_PARAMS
                and int(hour) > 0
                and not self.is_eps_cached(run_id, param, hour, gust_fast=False, allow_fast_fallback=False)
                and (gust_fast or self.is_eps_cached(run_id, param, hour, gust_fast=True, allow_fast_fallback=True))
            )
            s_mean, s_p10, s_p50, s_p90 = self._get_eps_summary(run_id, param, hour, gust_fast=use_fast_label)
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
            param=param, mode=mode, threshold=thr, op=op_norm,
            vmin=vmin, vmax=vmax, cutoff=cutoff, palette=palette, step=step,
        )
        if use_fast_label:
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
        fx0, fy0, fx1, fy1, is_full = eu_mod.eu_parse_bbox_fractions(bbox)
        rw, rh = eu_mod.eu_compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if is_full else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        gf_key = bool(gust_fast and param in IFS_GUST_PARAMS and mode != "det")
        okey = (
            "std", run_id, param, int(hour), mode,
            None if threshold is None else round(float(threshold), 3),
            op,
            None if vmin is None else round(float(vmin), 3),
            None if vmax is None else round(float(vmax), 3),
            None if cutoff is None else round(float(cutoff), 3),
            palette,
            None if step is None else round(float(step), 3),
            gf_key,
            bbox_key, rw, rh,
        )
        with self._mem_lock:
            hit = self._overlay_png_cache.get(okey)
            if hit is not None:
                self._overlay_png_cache.move_to_end(okey)
                return hit

        field, legend, eff_cutoff, bins = self.compute_layer(
            run_id=run_id, param=param, hour=hour, mode=mode, threshold=threshold, op=op,
            vmin=vmin, vmax=vmax, cutoff=cutoff, palette=palette, step=step, gust_fast=gust_fast,
        )
        is_snowlmt_ground = bool(
            param == "snowlmt"
            and mode == "det"
            and legend.get("ground_chip")
            and (eff_cutoff is None or eff_cutoff <= 0.0)
        )
        if bins is not None:
            clamp_low = (
                legend.get("palette", "default") != "prec_meteo"
                and mode != "eps_prob"
                and param not in ("snowlmt", "hzerocl", "gust6h", "gust24h", "sun12h", "sun24h")
            )
            field_hi = base_mod.resample_field_bbox(field, fx0, fy0, fx1, fy1, rw, rh)
            rgba_hi = base_mod.apply_discrete_bins_rgba(field_hi, bins, cutoff=eff_cutoff, clamp_low=clamp_low)
        else:
            rgba = base_mod.apply_colormap_rgba(field, legend["stops"], cutoff=eff_cutoff)
            img_tmp = base_mod.resample_rgba_bbox(rgba, fx0, fy0, fx1, fy1, rw, rh)
            if not is_snowlmt_ground:
                buf = io.BytesIO()
                img_tmp.save(buf, format="PNG", compress_level=1)
                out = (buf.getvalue(), legend)
                with self._mem_lock:
                    self._overlay_png_cache[okey] = out
                    self._overlay_png_cache.move_to_end(okey)
                    while len(self._overlay_png_cache) > 160:
                        self._overlay_png_cache.popitem(last=False)
                return out
            rgba_hi = np.asarray(img_tmp, dtype=np.uint8).copy()

        if is_snowlmt_ground:
            ground_mask = (~np.isfinite(field)).astype(np.float32)
            if np.any(ground_mask > 0.5):
                ground_hi = base_mod.resample_field_bbox(ground_mask, fx0, fy0, fx1, fy1, rw, rh)
                rgba_hi[ground_hi > 0.5] = base_mod.SNOWLMT_GROUND_RGBA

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

    def render_contours_png(
        self,
        run_id: str,
        param: str,
        hour: int,
        mode: str,
        bbox: Optional[Tuple[float, float, float, float]] = None,
        out_w: int = 1000,
        scale: float = 1.0,
        gust_fast: bool = False,
    ) -> bytes:
        if param not in IFS_CONTOUR_PARAMS or mode in ("eps_prob", "eps_spread"):
            return base_mod._EMPTY_PNG_1X1
        sc = max(0.5, min(2.5, float(scale)))
        fx0, fy0, fx1, fy1, is_full = eu_mod.eu_parse_bbox_fractions(bbox)
        rw, rh = eu_mod.eu_compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if is_full else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        gf_key = bool(gust_fast and param in IFS_GUST_PARAMS and mode != "det")
        ckey = (run_id, param, int(hour), mode, gf_key, bbox_key, rw, rh, round(sc, 2))
        with self._mem_lock:
            hit = self._contour_png_cache.get(ckey)
            if hit is not None:
                self._contour_png_cache.move_to_end(ckey)
                return hit

        field, _legend, _cutoff, _bins = self.compute_layer(run_id, param, hour, mode, gust_fast=gust_fast)
        sigma = 1.2 if mode == "det" else 0.85
        png_out = base_mod.render_scalar_contours_from_field(self._mpl_lock, field, param, fx0, fy0, fx1, fy1, rw, rh, sigma=sigma, scale=sc)
        with self._mem_lock:
            self._contour_png_cache[ckey] = png_out
            self._contour_png_cache.move_to_end(ckey)
            while len(self._contour_png_cache) > 256:
                self._contour_png_cache.popitem(last=False)
        return png_out

    def render_isobar_overlay_png(
        self,
        run_id: str,
        hour: int,
        mode: str = "det",
        mean_runs: Optional[Sequence[str]] = None,
        merge_runs: Optional[Sequence[str]] = None,
        bbox: Optional[Tuple[float, float, float, float]] = None,
        out_w: int = 1000,
        scale: float = 1.0,
    ) -> bytes:
        """Rendert ein transparentes 5-hPa-Isobaren-Overlay über beliebige Parameterkarten."""
        sc = max(0.5, min(2.5, float(scale)))
        fx0, fy0, fx1, fy1, is_full = eu_mod.eu_parse_bbox_fractions(bbox)
        rw, rh = eu_mod.eu_compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if is_full else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        extra_runs = tuple(list(dict.fromkeys([str(r).strip() for r in (merge_runs or mean_runs or []) if str(r or "").strip() and str(r).strip() != run_id]))[:4])
        src_tag = "merge" if merge_runs else ("mean" if mean_runs else "std")
        use_eps_mean = (mode != "det") and (int(hour) % 6 == 0)
        ckey = ("isobars", run_id, src_tag, extra_runs, int(hour), "eps" if use_eps_mean else "det", bbox_key, rw, rh, round(sc, 2))
        with self._mem_lock:
            hit = self._contour_png_cache.get(ckey)
            if hit is not None:
                self._contour_png_cache.move_to_end(ckey)
                return hit

        pmsl_field: Optional[np.ndarray] = None
        if extra_runs:
            all_r = [run_id] + list(extra_runs)
            fields_list: List[np.ndarray] = []
            for rid in all_r:
                rh_v, _dh = base_mod.compute_ref_hour(run_id, rid, int(hour), self.get_run_max_hour(rid))
                if rh_v is None:
                    continue
                if use_eps_mean and is_valid_eps_hour(rh_v, self.get_run_max_hour(rid)) and self.is_eps_cached(rid, "pmsl", rh_v):
                    fields_list.append(self._get_eps_summary(rid, "pmsl", rh_v)[0].astype(np.float32))
                elif is_valid_det_hour(rh_v, self.get_run_max_hour(rid)):
                    try:
                        f_det = self.get_det_grid(rid, "pmsl", rh_v)
                        fields_list.append(f_det)
                    except Exception:
                        pass
            if fields_list:
                # Angleichen falls Mischgrößen (z. B. EPS 66x109 + Det 164x271)
                same_shape = all(f.shape == fields_list[0].shape for f in fields_list)
                if not same_shape:
                    fields_list = [f if f.shape == (IFS_DET_NY, IFS_DET_NX) else _upsample_eps_to_det(f) for f in fields_list]
                pmsl_field = base_mod.compute_nanmean_fields(fields_list)
        else:
            if use_eps_mean and self.is_eps_cached(run_id, "pmsl", int(hour)):
                pmsl_field = self._get_eps_summary(run_id, "pmsl", int(hour))[0].astype(np.float32)
            elif is_valid_det_hour(int(hour), self.get_run_max_hour(run_id)):
                pmsl_field = self.get_det_grid(run_id, "pmsl", int(hour))

        if pmsl_field is None:
            return base_mod._EMPTY_PNG_1X1

        valid = np.isfinite(pmsl_field)
        if not np.any(valid):
            return base_mod._EMPTY_PNG_1X1
        sigma = 1.6 if pmsl_field.shape[0] > 100 else 0.9
        if np.all(valid):
            sm = gaussian_filter(pmsl_field.astype(np.float32, copy=False), sigma=sigma)
        else:
            w = gaussian_filter(valid.astype(np.float32), sigma=sigma)
            filled = np.where(valid, pmsl_field, 0.0).astype(np.float32)
            sm = np.where(w > 0.5, gaussian_filter(filled, sigma=sigma) / np.maximum(w, 1e-6), np.nan)

        fmin, fmax = float(np.nanmin(sm)), float(np.nanmax(sm))
        levels = [lv for lv in IFS_ISOBAR_LEVELS if fmin < lv < fmax]
        if not levels:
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
            cs = ax.contour(
                sm,
                levels=levels,
                colors="#0f172a",
                linewidths=1.05 * sc,
                alpha=0.82,
            )
            if hasattr(cs, "set_path_effects"):
                cs.set_path_effects([pe.withStroke(linewidth=2.0 * sc, foreground="white", alpha=0.5)])
            elif hasattr(cs, "collections"):
                for col in cs.collections:
                    col.set_path_effects([pe.withStroke(linewidth=2.0 * sc, foreground="white", alpha=0.5)])
            label_levels = [lv for lv in levels if lv % 5 == 0]
            if label_levels:
                txts = ax.clabel(
                    cs,
                    levels=label_levels,
                    inline=True,
                    inline_spacing=5,
                    fmt="%d",
                    fontsize=8.2 * sc,
                    colors="#0f172a",
                )
                for txt in txts:
                    txt.set_fontweight("bold")
                    txt.set_path_effects([pe.withStroke(linewidth=2.4 * sc, foreground="white", alpha=0.92)])
            canvas.draw()
            rgba_arr = np.asarray(canvas.buffer_rgba(), dtype=np.uint8).copy()

        buf = io.BytesIO()
        Image.fromarray(rgba_arr, mode="RGBA").save(buf, format="PNG", compress_level=1)
        png_out = buf.getvalue()

        with self._mem_lock:
            self._contour_png_cache[ckey] = png_out
            self._contour_png_cache.move_to_end(ckey)
            while len(self._contour_png_cache) > 160:
                self._contour_png_cache.popitem(last=False)
        return png_out

    # ---------------- Lauf-Differenz, Mittel & Kombi ----------------

    def _get_aligned_field(
        self,
        run_id: str,
        param: str,
        hour: int,
        mode: str,
        threshold: float,
        op_norm: str,
        align_start_h: int = 0,
        gust_fast: bool = False,
    ) -> np.ndarray:
        use_align = align_start_h > 0 and param in ("tot_prec", "snow_prec")
        if mode == "det":
            if use_align:
                cur = self.get_det_grid(run_id, param, hour)
                base = self.get_det_grid(run_id, param, align_start_h)
                return np.where(np.isfinite(cur) & np.isfinite(base), np.maximum(0.0, cur - base), np.nan).astype(np.float32)
            return self.get_det_grid(run_id, param, hour)

        if use_align:
            cur = self.get_eps_grid(run_id, param, hour, gust_fast=gust_fast)
            base = self.get_eps_grid(run_id, param, align_start_h, gust_fast=gust_fast)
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
            eps = self.get_eps_grid(run_id, param, hour, gust_fast=gust_fast)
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

    def _hour_ok_for_run(self, run_id: str, param: str, h: int, mode: str) -> bool:
        mh = self.param_max_hour(run_id, param)
        if param in ("sun12h", "sun24h") and (h <= 0 or h % 6 != 0):
            return False
        if mode == "det":
            return is_valid_det_hour(h, mh)
        return is_valid_eps_hour(h, mh)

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
        if param not in IFS_PARAM_CONFIG:
            raise ValueError(f"Unbekannter IFS-Parameter: {param}")
        if mode not in base_mod.VALID_MODES:
            raise ValueError(f"Unbekannter Modus: {mode}")
        cfg = IFS_PARAM_CONFIG[param]
        if mode != "det" and not cfg.get("eps_supported", True):
            raise ValueError(f"{cfg['label']} ist im IFS-EPS nicht verfügbar (nur Hauptlauf).")
        ref_max = self.param_max_hour(ref_run_id, param)
        ref_hour, delta_h = base_mod.compute_ref_hour(run_id, ref_run_id, hour, ref_max)
        if ref_hour is None or not self._hour_ok_for_run(ref_run_id, param, ref_hour, mode):
            raise ValueError(
                f"Zielzeitpunkt +{hour}h liegt im Vergleichslauf {base_mod.format_run_short(ref_run_id)} außerhalb des gültigen Horizonts (max. +{ref_max}h)."
            )
        thr = cfg["default_threshold"] if threshold is None else float(threshold)
        op_norm = "le" if op == "le" else "ge"
        align_b = delta_h if (delta_h > 0 and param in ("tot_prec", "snow_prec") and self._hour_ok_for_run(ref_run_id, param, delta_h, mode) and delta_h <= ref_hour) else 0
        align_a = (-delta_h) if (delta_h < 0 and param in ("tot_prec", "snow_prec") and self._hour_ok_for_run(run_id, param, -delta_h, mode) and (-delta_h) <= hour) else 0
        field_a = self._get_aligned_field(run_id, param, hour, mode, thr, op_norm, align_start_h=align_a, gust_fast=gust_fast)
        field_b = self._get_aligned_field(ref_run_id, param, ref_hour, mode, thr, op_norm, align_start_h=align_b, gust_fast=gust_fast)
        diff = np.where(np.isfinite(field_a) & np.isfinite(field_b), field_a - field_b, np.nan).astype(np.float32)

        legend, eff_cut, _stops = base_mod.build_diff_legend_payload(
            param=param, label=cfg["label"], unit=cfg["unit"], mode=mode, threshold=thr, op=op_norm,
            run_id=run_id, ref_run_id=ref_run_id, delta_h=delta_h, vmin=vmin, vmax=vmax,
            cutoff=cutoff, palette=palette, aligned_from_base=(align_a > 0 or align_b > 0),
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
        fx0, fy0, fx1, fy1, is_full = eu_mod.eu_parse_bbox_fractions(bbox)
        rw, rh = eu_mod.eu_compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if is_full else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        gf_key = bool(gust_fast and param in IFS_GUST_PARAMS and mode != "det")
        okey = (
            "diff", run_id, ref_run_id, param, int(hour), mode,
            None if threshold is None else round(float(threshold), 3), op,
            None if vmin is None else round(float(vmin), 3),
            None if vmax is None else round(float(vmax), 3),
            None if cutoff is None else round(float(cutoff), 3),
            palette, gf_key, bbox_key, rw, rh,
        )
        with self._mem_lock:
            hit = self._overlay_png_cache.get(okey)
            if hit is not None:
                self._overlay_png_cache.move_to_end(okey)
                return hit

        diff, legend, eff_cut = self.compute_diff_layer(
            run_id=run_id, ref_run_id=ref_run_id, param=param, hour=hour, mode=mode,
            threshold=threshold, op=op, vmin=vmin, vmax=vmax, cutoff=cutoff, palette=palette, gust_fast=gust_fast,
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
        gust_fast: bool = False,
    ) -> bytes:
        sc = max(0.5, min(2.5, float(scale)))
        fx0, fy0, fx1, fy1, is_full = eu_mod.eu_parse_bbox_fractions(bbox)
        rw, rh = eu_mod.eu_compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if is_full else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        thr_key = round(float(threshold), 3) if (mode == "eps_prob" and threshold is not None) else None
        gf_key = bool(gust_fast and param in IFS_GUST_PARAMS and mode != "det")
        ckey = ("diff", run_id, ref_run_id, param, int(hour), mode, gf_key, thr_key, op if mode == "eps_prob" else "", bbox_key, rw, rh, round(sc, 2))
        with self._mem_lock:
            hit = self._contour_png_cache.get(ckey)
            if hit is not None:
                self._contour_png_cache.move_to_end(ckey)
                return hit

        diff, legend, _cut = self.compute_diff_layer(
            run_id=run_id, ref_run_id=ref_run_id, param=param, hour=hour, mode=mode, threshold=threshold, op=op, gust_fast=gust_fast,
        )
        valid = np.isfinite(diff)
        if not np.any(valid):
            return base_mod._EMPTY_PNG_1X1
        sigma = 1.2 if mode == "det" else 0.85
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
        if param not in IFS_PARAM_CONFIG:
            raise ValueError(f"Unbekannter IFS-Parameter: {param}")
        if mode not in base_mod.VALID_MODES:
            raise ValueError(f"Unbekannter Modus: {mode}")
        cfg = IFS_PARAM_CONFIG[param]
        if mode != "det" and not cfg.get("eps_supported", True):
            raise ValueError(f"{cfg['label']} ist im IFS-EPS nicht verfügbar (nur Hauptlauf).")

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
            rh, _dh = base_mod.compute_ref_hour(run_id, rid, hour, self.param_max_hour(rid, param))
            if rh is None or not self._hour_ok_for_run(rid, param, rh, mode):
                skipped_runs.append(rid)
                continue
            valid_entries.append((rid, rh, base_mod.parse_run_dt(rid)))
        if not valid_entries:
            raise ValueError(f"Keiner der gewählten IFS-Läufe deckt den Zielzeitpunkt +{hour}h ab.")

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
                if 0 < cand <= rh and self._hour_ok_for_run(rid, param, cand, mode):
                    align_h = cand
                    aligned_any = True
            fields.append(self._get_aligned_field(rid, param, rh, mode, thr, op_norm, align_start_h=align_h, gust_fast=gust_fast))
            used_runs.append(rid)

        mean_field = base_mod.compute_nanmean_fields(fields)
        legend, eff_cutoff, bins = _build_legend_and_bins(
            param=param, mode=mode, threshold=thr, op=op_norm,
            vmin=vmin, vmax=vmax, cutoff=cutoff, palette=palette, step=step,
        )
        base_mod.annotate_mean_legend(
            legend=legend, label=cfg["label"], unit=cfg["unit"], mode=mode, threshold=thr, op=op_norm,
            used_runs=used_runs, skipped_runs=skipped_runs, aligned_from_run=newest_rid if aligned_any else None,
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
        fx0, fy0, fx1, fy1, is_full = eu_mod.eu_parse_bbox_fractions(bbox)
        rw, rh = eu_mod.eu_compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if is_full else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        runs_key = tuple(list(dict.fromkeys([run_id] + [str(r).strip() for r in ref_run_ids if str(r or "").strip()]))[:5])
        gf_key = bool(gust_fast and param in IFS_GUST_PARAMS and mode != "det")
        okey = (
            "mean", runs_key, param, int(hour), mode, gf_key,
            None if threshold is None else round(float(threshold), 3), op,
            None if vmin is None else round(float(vmin), 3),
            None if vmax is None else round(float(vmax), 3),
            None if cutoff is None else round(float(cutoff), 3),
            palette, None if step is None else round(float(step), 3), bbox_key, rw, rh,
        )
        with self._mem_lock:
            hit = self._overlay_png_cache.get(okey)
            if hit is not None:
                self._overlay_png_cache.move_to_end(okey)
                return hit

        field, legend, eff_cutoff, bins = self.compute_mean_layer(
            run_id=run_id, ref_run_ids=ref_run_ids, param=param, hour=hour, mode=mode,
            threshold=threshold, op=op, vmin=vmin, vmax=vmax, cutoff=cutoff, palette=palette, step=step, gust_fast=gust_fast,
        )
        is_snowlmt_ground = bool(
            param == "snowlmt"
            and mode == "det"
            and legend.get("ground_chip")
            and (eff_cutoff is None or eff_cutoff <= 0.0)
        )
        if bins is not None:
            clamp_low = (
                legend.get("palette", "default") != "prec_meteo"
                and mode != "eps_prob"
                and param not in ("snowlmt", "hzerocl", "gust6h", "gust24h", "sun12h", "sun24h")
            )
            field_hi = base_mod.resample_field_bbox(field, fx0, fy0, fx1, fy1, rw, rh)
            rgba_hi = base_mod.apply_discrete_bins_rgba(field_hi, bins, cutoff=eff_cutoff, clamp_low=clamp_low)
        else:
            rgba = base_mod.apply_colormap_rgba(field, legend["stops"], cutoff=eff_cutoff)
            img_tmp = base_mod.resample_rgba_bbox(rgba, fx0, fy0, fx1, fy1, rw, rh)
            if not is_snowlmt_ground:
                buf = io.BytesIO()
                img_tmp.save(buf, format="PNG", compress_level=1)
                out = (buf.getvalue(), legend)
                with self._mem_lock:
                    self._overlay_png_cache[okey] = out
                    self._overlay_png_cache.move_to_end(okey)
                    while len(self._overlay_png_cache) > 160:
                        self._overlay_png_cache.popitem(last=False)
                return out
            rgba_hi = np.asarray(img_tmp, dtype=np.uint8).copy()
        if is_snowlmt_ground:
            ground_mask = (~np.isfinite(field)).astype(np.float32)
            if np.any(ground_mask > 0.5):
                ground_hi = base_mod.resample_field_bbox(ground_mask, fx0, fy0, fx1, fy1, rw, rh)
                rgba_hi[ground_hi > 0.5] = base_mod.SNOWLMT_GROUND_RGBA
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
        gust_fast: bool = False,
    ) -> bytes:
        if param not in IFS_CONTOUR_PARAMS or mode in ("eps_prob", "eps_spread"):
            return base_mod._EMPTY_PNG_1X1
        sc = max(0.5, min(2.5, float(scale)))
        fx0, fy0, fx1, fy1, is_full = eu_mod.eu_parse_bbox_fractions(bbox)
        rw, rh = eu_mod.eu_compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if is_full else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        runs_key = tuple(list(dict.fromkeys([run_id] + [str(r).strip() for r in ref_run_ids if str(r or "").strip()]))[:5])
        gf_key = bool(gust_fast and param in IFS_GUST_PARAMS and mode != "det")
        ckey = ("mean", runs_key, param, int(hour), mode, gf_key, bbox_key, rw, rh, round(sc, 2))
        with self._mem_lock:
            hit = self._contour_png_cache.get(ckey)
            if hit is not None:
                self._contour_png_cache.move_to_end(ckey)
                return hit

        field, _leg, _cut, _bins = self.compute_mean_layer(
            run_id=run_id, ref_run_ids=ref_run_ids, param=param, hour=hour, mode=mode, threshold=threshold, op=op, gust_fast=gust_fast,
        )
        sigma = 1.2 if mode == "det" else 0.85
        png_out = base_mod.render_scalar_contours_from_field(self._mpl_lock, field, param, fx0, fy0, fx1, fy1, rw, rh, sigma=sigma, scale=sc)
        with self._mem_lock:
            self._contour_png_cache[ckey] = png_out
            self._contour_png_cache.move_to_end(ckey)
            while len(self._contour_png_cache) > 256:
                self._contour_png_cache.popitem(last=False)
        return png_out

    def get_merged_eps_stack(
        self,
        run_id: str,
        merge_run_ids: Sequence[str],
        param: str,
        hour: int,
        gust_fast: bool = False,
    ) -> Tuple[np.ndarray, Dict[str, Any]]:
        if param not in IFS_PARAM_CONFIG or not IFS_PARAM_CONFIG[param].get("eps_supported", True):
            raise ValueError(f"{param} ist im IFS-EPS nicht verfügbar (nur Hauptlauf).")
        all_runs, common_start_dt, ov_min_h, ov_max_h = base_mod.compute_merge_overlap(
            run_id, merge_run_ids, lambda r: self.param_max_hour(r, param)
        )
        if ov_max_h < ov_min_h:
            raise ValueError("Die gewählten IFS-Läufe haben keinen gemeinsamen Überlappungszeitraum.")
        if int(hour) < ov_min_h or int(hour) > ov_max_h:
            raise ValueError(f"Zielzeitpunkt +{hour}h liegt außerhalb des gemeinsamen Zeitfensters (+{ov_min_h}..+{ov_max_h}h).")
        need_align = param in ("tot_prec", "snow_prec") and len(all_runs) > 1
        newest_rid = max(all_runs, key=lambda r: base_mod.parse_run_dt(r))
        aligned_any = False
        stacks: List[np.ndarray] = []
        used_runs: List[str] = []
        for rid in all_runs:
            rh, _dh = base_mod.compute_ref_hour(run_id, rid, int(hour), self.param_max_hour(rid, param))
            if rh is None or not self._hour_ok_for_run(rid, param, rh, "eps_mean"):
                raise ValueError(f"Zielzeitpunkt +{hour}h ist im IFS-Lauf {base_mod.format_run_short(rid)} nicht verfügbar.")
            align_h = 0
            if need_align:
                cand = int(round((common_start_dt - base_mod.parse_run_dt(rid)).total_seconds() / 3600.0))
                if 0 < cand <= rh and self._hour_ok_for_run(rid, param, cand, "eps_mean"):
                    align_h = cand
                    aligned_any = True
            st_cur = self.get_eps_grid(rid, param, rh, gust_fast=gust_fast)
            if align_h > 0:
                if rh == align_h:
                    st_cur = np.where(np.isfinite(st_cur), 0.0, np.nan).astype(np.float32)
                else:
                    st_base = self.get_eps_grid(rid, param, align_h, gust_fast=gust_fast)
                    st_cur = np.where(np.isfinite(st_cur) & np.isfinite(st_base), np.maximum(0.0, st_cur - st_base), np.nan).astype(np.float32)
            stacks.append(st_cur)
            used_runs.append(rid)
        pooled = np.concatenate(stacks, axis=0)
        return pooled, {
            "used_runs": used_runs,
            "det_count": len(used_runs),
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
        gust_fast: bool = False,
    ) -> Tuple[np.ndarray, Dict[str, Any], Optional[float], Optional[List[Tuple[float, float, int, int, int, int]]]]:
        if param not in IFS_PARAM_CONFIG:
            raise ValueError(f"Unbekannter IFS-Parameter: {param}")
        if mode not in base_mod.VALID_MODES:
            raise ValueError(f"Unbekannter Modus: {mode}")
        cfg = IFS_PARAM_CONFIG[param]
        if mode != "det" and not cfg.get("eps_supported", True):
            raise ValueError(f"{cfg['label']} ist im IFS-EPS nicht verfügbar (nur Hauptlauf).")

        all_runs, common_start_dt, ov_min_h, ov_max_h = base_mod.compute_merge_overlap(
            run_id, merge_run_ids, lambda r: self.param_max_hour(r, param)
        )
        if ov_max_h < ov_min_h:
            raise ValueError("Die gewählten IFS-Läufe haben keinen gemeinsamen Überlappungszeitraum.")
        if int(hour) < ov_min_h or int(hour) > ov_max_h:
            raise ValueError(f"Zielzeitpunkt +{hour}h liegt außerhalb des gemeinsamen Zeitfensters (+{ov_min_h}..+{ov_max_h}h).")
        eff_hour = int(hour)
        thr = cfg["default_threshold"] if threshold is None else float(threshold)
        op_norm = "le" if op == "le" else "ge"
        need_align = param in ("tot_prec", "snow_prec") and len(all_runs) > 1
        newest_rid = max(all_runs, key=lambda x: base_mod.parse_run_dt(x))
        aligned_any = False

        if mode == "det":
            fields: List[np.ndarray] = []
            used_runs: List[str] = []
            for rid in all_runs:
                rh, _dh = base_mod.compute_ref_hour(run_id, rid, eff_hour, self.param_max_hour(rid, param))
                if rh is None or not self._hour_ok_for_run(rid, param, rh, "det"):
                    continue
                align_h = 0
                if need_align:
                    cand = int(round((common_start_dt - base_mod.parse_run_dt(rid)).total_seconds() / 3600.0))
                    if 0 < cand <= rh and self._hour_ok_for_run(rid, param, cand, "det"):
                        align_h = cand
                        aligned_any = True
                fields.append(self._get_aligned_field(rid, param, rh, "det", thr, op_norm, align_start_h=align_h))
                used_runs.append(rid)
            if not fields:
                raise ValueError(f"Keine Daten im Überlappungsbereich bei +{eff_hour}h verfügbar.")
            merged_field = base_mod.compute_nanmean_fields(fields)
            eps_count = 0
        else:
            stacks: List[np.ndarray] = []
            used_runs = []
            for rid in all_runs:
                rh, _dh = base_mod.compute_ref_hour(run_id, rid, eff_hour, self.param_max_hour(rid, param))
                if rh is None or not self._hour_ok_for_run(rid, param, rh, mode):
                    continue
                align_h = 0
                if need_align:
                    cand = int(round((common_start_dt - base_mod.parse_run_dt(rid)).total_seconds() / 3600.0))
                    if 0 < cand <= rh and self._hour_ok_for_run(rid, param, cand, mode):
                        align_h = cand
                        aligned_any = True
                st_cur = self.get_eps_grid(rid, param, rh, gust_fast=gust_fast)
                if align_h > 0:
                    st_base = self.get_eps_grid(rid, param, align_h, gust_fast=gust_fast)
                    st_cur = np.where(np.isfinite(st_cur) & np.isfinite(st_base), np.maximum(0.0, st_cur - st_base), np.nan).astype(np.float32)
                stacks.append(st_cur)
                used_runs.append(rid)
            if not stacks:
                raise ValueError(f"Keine EPS-Daten im Überlappungsbereich bei +{eff_hour}h verfügbar.")
            pooled = np.concatenate(stacks, axis=0)
            eps_count = int(pooled.shape[0])
            if mode == "eps_prob":
                valid = np.isfinite(pooled)
                denom = np.sum(valid, axis=0)
                hits = np.sum((pooled <= thr) if op_norm == "le" else (pooled >= thr), axis=0)
                merged_field = np.where(denom > 0, (hits / np.maximum(denom, 1)) * 100.0, np.nan).astype(np.float32)
            else:
                s_mean, s_p10, s_p50, s_p90 = base_mod.fast_nan_stats(pooled)
                merged_field = (
                    s_mean if mode == "eps_mean" else
                    s_p50 if mode == "eps_p50" else
                    s_p10 if mode == "eps_p10" else
                    s_p90 if mode == "eps_p90" else
                    (s_p90 - s_p10)
                ).astype(np.float32)

        legend, eff_cutoff, bins = _build_legend_and_bins(
            param=param, mode=mode, threshold=thr, op=op_norm,
            vmin=vmin, vmax=vmax, cutoff=cutoff, palette=palette, step=step,
        )
        base_mod.annotate_merged_legend(
            legend=legend, label=cfg["label"], unit=cfg["unit"], mode=mode, threshold=thr, op=op_norm,
            used_runs=used_runs, det_count=len(used_runs), eps_member_count=eps_count,
            overlap_min_h=ov_min_h, overlap_max_h=ov_max_h, aligned_from_run=newest_rid if aligned_any else None,
        )
        return merged_field, legend, eff_cutoff, bins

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
        fx0, fy0, fx1, fy1, is_full = eu_mod.eu_parse_bbox_fractions(bbox)
        rw, rh = eu_mod.eu_compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if is_full else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        runs_key = tuple(list(dict.fromkeys([run_id] + [str(r).strip() for r in merge_run_ids if str(r or "").strip()]))[:5])
        gf_key = bool(gust_fast and param in IFS_GUST_PARAMS and mode != "det")
        okey = (
            "merge", runs_key, param, int(hour), mode, gf_key,
            None if threshold is None else round(float(threshold), 3), op,
            None if vmin is None else round(float(vmin), 3),
            None if vmax is None else round(float(vmax), 3),
            None if cutoff is None else round(float(cutoff), 3),
            palette, None if step is None else round(float(step), 3), bbox_key, rw, rh,
        )
        with self._mem_lock:
            hit = self._overlay_png_cache.get(okey)
            if hit is not None:
                self._overlay_png_cache.move_to_end(okey)
                return hit

        field, legend, eff_cutoff, bins = self.compute_merged_layer(
            run_id=run_id, merge_run_ids=merge_run_ids, param=param, hour=hour, mode=mode,
            threshold=threshold, op=op, vmin=vmin, vmax=vmax, cutoff=cutoff, palette=palette, step=step, gust_fast=gust_fast,
        )
        is_snowlmt_ground = bool(
            param == "snowlmt"
            and mode == "det"
            and legend.get("ground_chip")
            and (eff_cutoff is None or eff_cutoff <= 0.0)
        )
        if bins is not None:
            clamp_low = (
                legend.get("palette", "default") != "prec_meteo"
                and mode != "eps_prob"
                and param not in ("snowlmt", "hzerocl", "gust6h", "gust24h", "sun12h", "sun24h")
            )
            field_hi = base_mod.resample_field_bbox(field, fx0, fy0, fx1, fy1, rw, rh)
            rgba_hi = base_mod.apply_discrete_bins_rgba(field_hi, bins, cutoff=eff_cutoff, clamp_low=clamp_low)
        else:
            rgba = base_mod.apply_colormap_rgba(field, legend["stops"], cutoff=eff_cutoff)
            img_tmp = base_mod.resample_rgba_bbox(rgba, fx0, fy0, fx1, fy1, rw, rh)
            if not is_snowlmt_ground:
                buf = io.BytesIO()
                img_tmp.save(buf, format="PNG", compress_level=1)
                out = (buf.getvalue(), legend)
                with self._mem_lock:
                    self._overlay_png_cache[okey] = out
                    self._overlay_png_cache.move_to_end(okey)
                    while len(self._overlay_png_cache) > 160:
                        self._overlay_png_cache.popitem(last=False)
                return out
            rgba_hi = np.asarray(img_tmp, dtype=np.uint8).copy()
        if is_snowlmt_ground:
            ground_mask = (~np.isfinite(field)).astype(np.float32)
            if np.any(ground_mask > 0.5):
                ground_hi = base_mod.resample_field_bbox(ground_mask, fx0, fy0, fx1, fy1, rw, rh)
                rgba_hi[ground_hi > 0.5] = base_mod.SNOWLMT_GROUND_RGBA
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
        gust_fast: bool = False,
    ) -> bytes:
        if param not in IFS_CONTOUR_PARAMS or mode in ("eps_prob", "eps_spread"):
            return base_mod._EMPTY_PNG_1X1
        sc = max(0.5, min(2.5, float(scale)))
        fx0, fy0, fx1, fy1, is_full = eu_mod.eu_parse_bbox_fractions(bbox)
        rw, rh = eu_mod.eu_compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if is_full else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        runs_key = tuple(list(dict.fromkeys([run_id] + [str(r).strip() for r in merge_run_ids if str(r or "").strip()]))[:5])
        gf_key = bool(gust_fast and param in IFS_GUST_PARAMS and mode != "det")
        ckey = ("merge", runs_key, param, int(hour), mode, gf_key, bbox_key, rw, rh, round(sc, 2))
        with self._mem_lock:
            hit = self._contour_png_cache.get(ckey)
            if hit is not None:
                self._contour_png_cache.move_to_end(ckey)
                return hit

        field, _leg, _cut, _bins = self.compute_merged_layer(
            run_id=run_id, merge_run_ids=merge_run_ids, param=param, hour=hour, mode=mode, threshold=threshold, op=op, gust_fast=gust_fast,
        )
        sigma = 1.2 if mode == "det" else 0.85
        png_out = base_mod.render_scalar_contours_from_field(self._mpl_lock, field, param, fx0, fy0, fx1, fy1, rw, rh, sigma=sigma, scale=sc)
        with self._mem_lock:
            self._contour_png_cache[ckey] = png_out
            self._contour_png_cache.move_to_end(ckey)
            while len(self._contour_png_cache) > 256:
                self._contour_png_cache.popitem(last=False)
        return png_out

    # ---------------- Metadaten & Punkt-Abfrage ----------------

    def get_cache_summary(self, run_id: str, gust_fast: bool = False) -> Dict[str, Dict[str, List[int]]]:
        summary: Dict[str, Dict[str, List[int]]] = {}
        files_set = self._list_run_files(run_id)
        for p in IFS_PARAM_CONFIG:
            det_hrs = self.valid_hours_for_param(run_id, p, mode="det")
            eps_hrs = self.valid_hours_for_param(run_id, p, mode="eps_mean") if IFS_PARAM_CONFIG[p].get("eps_supported", True) else []
            det_h = [h for h in det_hrs if self.is_det_cached(run_id, p, h, files_set=files_set)]
            eps_h = [h for h in eps_hrs if self.is_eps_cached(run_id, p, h, files_set=files_set, gust_fast=gust_fast)]
            summary[p] = {"det": det_h, "eps": eps_h}
        return summary

    def get_meta(self, force_run_refresh: bool = False, run_id: Optional[str] = None, gust_fast: bool = False) -> Dict[str, Any]:
        avail = self.list_complete_runs(force=force_run_refresh, limit=IFS_MAX_AVAILABLE_RUNS)
        selected_run = run_id if (run_id and run_id in avail) else avail[0]
        self._ensure_topo()
        run_dt = base_mod.parse_run_dt(selected_run)
        max_h = self.get_run_max_hour(selected_run)
        det_hours = det_hours_for_max(max_h)
        hours_meta = []
        for h in det_hours:
            vdt = run_dt + dt.timedelta(hours=h)
            hours_meta.append(
                {
                    "hour": h,
                    "eps_step": (h % 6 == 0),
                    "time_utc": vdt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "time_local": base_mod.format_local_dt(vdt, short=False),
                    "time_short": base_mod.format_local_dt(vdt, short=True),
                }
            )
        available_runs = []
        for i, r in enumerate(avail):
            dt_r = base_mod.parse_run_dt(r)
            rmh = self.get_run_max_hour(r)
            available_runs.append(
                {
                    "run_id": r,
                    "max_hour": rmh,
                    "label": f"{dt_r.strftime('%d.%m. %H')}Z ({rmh}h" + (", aktuell)" if i == 0 else ")"),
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
                "det_ny": IFS_DET_NY,
                "det_nx": IFS_DET_NX,
                "eps_ny": IFS_EPS_NY,
                "eps_nx": IFS_EPS_NX,
                "aspect_ratio": round(EU_ASPECT_RATIO, 5),
            },
            "eps_members": IFS_EPS_MEMBERS,
            "max_hour": max_h,
            "gust_max_hour": min(max_h, IFS_GUST_MAX_HOUR),
            "hours": hours_meta,
            "utc00_hours": base_mod.utc00_hours_for_run(selected_run, max_h),
            "params_24h": [p for p in IFS_PARAM_CONFIG if p in base_mod.PARAMS_24H],
            "params": IFS_PARAM_CONFIG,
            "palettes": [{"id": k, "label": v["label"]} for k, v in base_mod.CUSTOM_PALETTES.items()],
            "cities": eu_mod.EUROPE_CITIES,
            "extra_cities": base_mod.EXTRA_CITIES,
            "cached": self.get_cache_summary(selected_run, gust_fast=gust_fast),
            "cache_mb": self.get_cache_mb(),
            "max_cache_mb": MAX_CACHE_MB,
            "preload": self._get_status_snapshot(),
        }

    @staticmethod
    def _snap_det(lat: float, lon: float) -> Tuple[int, int, float, float]:
        r = int(np.clip(round((EU_LAT_MAX - lat) / IFS_DET_RES), 0, IFS_DET_NY - 1))
        c = int(np.clip(round((lon - EU_LON_MIN) / IFS_DET_RES), 0, IFS_DET_NX - 1))
        return r, c, float(IFS_DET_LATS[r]), float(IFS_DET_LONS[c])

    @staticmethod
    def _snap_eps(lat: float, lon: float) -> Tuple[int, int]:
        r = int(np.clip(round((EU_LAT_MAX - lat) / IFS_EPS_DLAT), 0, IFS_EPS_NY - 1))
        c = int(np.clip(round((lon - EU_LON_MIN) / IFS_EPS_DLON), 0, IFS_EPS_NX - 1))
        return r, c

    def _nearest_city(self, lat: float, lon: float) -> Tuple[Optional[str], Optional[float]]:
        nearest = None
        min_d2 = 1e9
        cos_lat = math.cos(math.radians(lat))
        for city in eu_mod.EUROPE_CITIES:
            dlat = city["lat"] - lat
            dlon = (city["lon"] - lon) * cos_lat
            d2 = dlat * dlat + dlon * dlon
            if d2 < min_d2:
                min_d2 = d2
                nearest = (city["name"], math.sqrt(d2) * 111.32)
        return (nearest[0], round(nearest[1], 1)) if nearest else (None, None)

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
        gust_fast: bool = False,
    ) -> Dict[str, Any]:
        if param not in IFS_PARAM_CONFIG:
            raise ValueError(f"Unbekannter IFS-Parameter: {param}")
        cfg = IFS_PARAM_CONFIG[param]
        thr = cfg["default_threshold"] if threshold is None else float(threshold)
        op_norm = "le" if op == "le" else "ge"
        decs = int(cfg.get("decimals", 1))
        nd = 1 if decs == 0 else 2

        rd, cd, snap_lat, snap_lon = self._snap_det(lat, lon)
        re_i, ce_i = self._snap_eps(lat, lon)
        hsurf_val, is_land = self._lookup_point_topo(snap_lat, snap_lon)
        city_name, city_km = self._nearest_city(snap_lat, snap_lon)

        def _fmt(v: Any, digits: int = nd) -> Optional[float]:
            if v is None:
                return None
            fv = float(v)
            return round(fv, digits) if math.isfinite(fv) else None

        files_set = self._list_run_files(run_id)
        det_ok = self._hour_ok_for_run(run_id, param, hour, "det")
        det_val = _fmt(self.get_det_grid(run_id, param, hour)[rd, cd]) if (det_ok and self.is_det_cached(run_id, param, hour, files_set=files_set)) else None

        height_analysis: Optional[Dict[str, Any]] = None
        if param in ("snowlmt", "hzerocl") and det_ok:
            sfg_m = _fmt(self.get_det_grid(run_id, "snowlmt", hour)[rd, cd], digits=0) if self.is_det_cached(run_id, "snowlmt", hour, files_set=files_set) else None
            nf_m = _fmt(self.get_det_grid(run_id, "hzerocl", hour)[rd, cd], digits=0) if self.is_det_cached(run_id, "hzerocl", hour, files_set=files_set) else None
            if sfg_m is not None or nf_m is not None or (param == "snowlmt" and self.is_det_cached(run_id, "snowlmt", hour, files_set=files_set)):
                h_ref = hsurf_val if hsurf_val is not None else 0.0
                snow_to_ground = bool(self.is_det_cached(run_id, "snowlmt", hour, files_set=files_set) and (sfg_m is None or sfg_m <= h_ref))
                height_analysis = {
                    "hsurf_m": _fmt(hsurf_val, digits=0),
                    "snowlmt_m": sfg_m,
                    "hzerocl_m": nf_m,
                    "snow_to_ground": snow_to_ground,
                    "diff_snow_m": _fmt(sfg_m - h_ref, digits=0) if sfg_m is not None else None,
                    "diff_zero_m": _fmt(nf_m - h_ref, digits=0) if nf_m is not None else None,
                }

        eps_ok = self._hour_ok_for_run(run_id, param, hour, "eps_mean") and bool(cfg.get("eps_supported", True))
        eps_avail = eps_ok and self.is_eps_cached(run_id, param, hour, files_set=files_set, gust_fast=gust_fast)
        eps_members: List[Optional[float]] = []
        eps_stats: Dict[str, Optional[float]] = {
            "mean": None, "p50": None, "p10": None, "p90": None,
            "min": None, "max": None, "spread": None, "prob": None,
        }
        if eps_avail:
            vec = self.get_eps_grid(run_id, param, hour, gust_fast=gust_fast)[:, re_i, ce_i].astype(np.float64)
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
            ts_hours = self.valid_hours_for_param(run_id, param, mode="det")
            timeseries = []
            for h in ts_hours:
                vdt = run_dt + dt.timedelta(hours=h)
                det_c = self.is_det_cached(run_id, param, h, files_set=files_set)
                d_pt = _fmt(self.get_det_grid(run_id, param, h)[rd, cd]) if det_c else None
                e_mean = e_p10 = e_p50 = e_p90 = e_prob = None
                e_members: Optional[List[Optional[float]]] = None
                if cfg.get("eps_supported", True) and self._hour_ok_for_run(run_id, param, h, "eps_mean") and self.is_eps_cached(run_id, param, h, files_set=files_set, gust_fast=gust_fast):
                    s_mean, s_p10, s_p50, s_p90 = self._get_eps_summary(run_id, param, h, gust_fast=gust_fast)
                    e_mean = _fmt(s_mean[re_i, ce_i])
                    e_p10 = _fmt(s_p10[re_i, ce_i])
                    e_p50 = _fmt(s_p50[re_i, ce_i])
                    e_p90 = _fmt(s_p90[re_i, ce_i])
                    if include_members or include_prob_ts:
                        vec_h = self.get_eps_grid(run_id, param, h, gust_fast=gust_fast)[:, re_i, ce_i].astype(np.float64)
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
            "eps_members_count": IFS_EPS_MEMBERS,
            "hour": hour,
            "threshold": thr,
            "op": op_norm,
            "lat": round(snap_lat, 4),
            "lon": round(snap_lon, 4),
            "hsurf_m": hsurf_val,
            "is_land": is_land,
            "nearest_city": city_name,
            "nearest_km": city_km,
            "det": det_val,
            "eps_available": eps_avail,
            "eps_members": eps_members,
            "eps_stats": eps_stats,
            "height_analysis": height_analysis,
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
        gust_fast: bool = False,
    ) -> Dict[str, Any]:
        """Liefert zeitlich abgeglichene Standort-Zeitreihen für Aktuell + bis zu 4 IFS-Vergleichsläufe."""
        if param not in IFS_PARAM_CONFIG:
            raise ValueError(f"Unbekannter IFS-Parameter: {param}")
        cfg = IFS_PARAM_CONFIG[param]
        thr = cfg["default_threshold"] if threshold is None else float(threshold)
        op_norm = "le" if op == "le" else "ge"
        decs = int(cfg.get("decimals", 1))
        nd = 1 if decs == 0 else 2

        rd, cd, snap_lat, snap_lon = self._snap_det(lat, lon)
        re_i, ce_i = self._snap_eps(lat, lon)
        hsurf_val, _is_land = self._lookup_point_topo(snap_lat, snap_lon)
        city_name, city_km = self._nearest_city(snap_lat, snap_lon)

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

        ts_hours = self.valid_hours_for_param(run_id, param, mode="det")
        timeline = [
            {
                "hour": h,
                "valid_utc": (base_dt + dt.timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "time_short": base_mod.format_local_dt(base_dt + dt.timedelta(hours=h), short=True),
                "time_local": base_mod.format_local_dt(base_dt + dt.timedelta(hours=h), short=False),
            }
            for h in ts_hours
        ]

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

            need_align = delta_h != 0 and param in ("tot_prec", "snow_prec")
            det_align_val: Optional[float] = None
            eps_align_vec: Optional[np.ndarray] = None
            if need_align and delta_h > 0:
                if self._hour_ok_for_run(rid, param, delta_h, "det") and self.is_det_cached(rid, param, delta_h, files_set=files_set):
                    det_align_val = float(self.get_det_grid(rid, param, delta_h)[rd, cd])
                if cfg.get("eps_supported", True) and self._hour_ok_for_run(rid, param, delta_h, "eps_mean") and self.is_eps_cached(rid, param, delta_h, files_set=files_set, gust_fast=gust_fast):
                    eps_align_vec = self.get_eps_grid(rid, param, delta_h, gust_fast=gust_fast)[:, re_i, ce_i].astype(np.float64)

            for h in ts_hours:
                rh = h + delta_h
                dv = None
                mv = p50v = p10v = p90v = spv = prv = None
                if self._hour_ok_for_run(rid, param, rh, "det") and self.is_det_cached(rid, param, rh, files_set=files_set):
                    if need_align and delta_h > 0:
                        if det_align_val is not None and math.isfinite(det_align_val):
                            raw_v = float(self.get_det_grid(rid, param, rh)[rd, cd])
                            if math.isfinite(raw_v):
                                dv = _fmt(max(0.0, raw_v - det_align_val))
                                c_det += 1
                    else:
                        dv = _fmt(self.get_det_grid(rid, param, rh)[rd, cd])
                        c_det += 1
                if cfg.get("eps_supported", True) and self._hour_ok_for_run(rid, param, rh, "eps_mean") and self.is_eps_cached(rid, param, rh, files_set=files_set, gust_fast=gust_fast):
                    if need_align and delta_h > 0:
                        if eps_align_vec is not None:
                            vec = np.maximum(0.0, self.get_eps_grid(rid, param, rh, gust_fast=gust_fast)[:, re_i, ce_i].astype(np.float64) - eps_align_vec)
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
                        s_mean, s_p10, s_p50, s_p90 = self._get_eps_summary(rid, param, rh, gust_fast=gust_fast)
                        mv = _fmt(s_mean[re_i, ce_i])
                        p10v = _fmt(s_p10[re_i, ce_i])
                        p50v = _fmt(s_p50[re_i, ce_i])
                        p90v = _fmt(s_p90[re_i, ce_i])
                        if p10v is not None and p90v is not None:
                            spv = _fmt(float(s_p90[re_i, ce_i]) - float(s_p10[re_i, ce_i]))
                    else:
                        c_eps += 1
                        vec = self.get_eps_grid(rid, param, rh, gust_fast=gust_fast)[:, re_i, ce_i].astype(np.float64)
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
            "nearest_city": city_name,
            "nearest_km": city_km,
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
        gust_fast: bool = False,
    ) -> Dict[str, Any]:
        if param not in IFS_PARAM_CONFIG:
            raise ValueError(f"Unbekannter IFS-Parameter: {param}")
        cfg = IFS_PARAM_CONFIG[param]
        thr = cfg["default_threshold"] if threshold is None else float(threshold)
        op_norm = "le" if op == "le" else "ge"
        decs = int(cfg.get("decimals", 1))
        nd = 1 if decs == 0 else 2

        all_runs, common_start_dt, ov_min_h, ov_max_h = base_mod.compute_merge_overlap(
            run_id, merge_run_ids, lambda r: self.param_max_hour(r, param)
        )
        if ov_max_h < ov_min_h:
            raise ValueError("Die gewählten IFS-Läufe haben keinen gemeinsamen Überlappungszeitraum.")
        eff_hour = max(ov_min_h, min(ov_max_h, int(hour)))

        rd, cd, snap_lat, snap_lon = self._snap_det(lat, lon)
        re_i, ce_i = self._snap_eps(lat, lon)
        hsurf_val, is_land = self._lookup_point_topo(snap_lat, snap_lon)
        city_name, city_km = self._nearest_city(snap_lat, snap_lon)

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
            fs_r = files_by_run[idx_r]
            db = float(self.get_det_grid(rid, param, ah)[rd, cd]) if (ah > 0 and self._hour_ok_for_run(rid, param, ah, "det") and self.is_det_cached(rid, param, ah, files_set=fs_r)) else None
            eb = self.get_eps_grid(rid, param, ah, gust_fast=gust_fast)[:, re_i, ce_i].astype(np.float64) if (ah > 0 and cfg.get("eps_supported", True) and self._hour_ok_for_run(rid, param, ah, "eps_mean") and self.is_eps_cached(rid, param, ah, files_set=fs_r, gust_fast=gust_fast)) else None
            det_bases.append(db)
            eps_bases.append(eb)

        def _det_at(idx_r: int, rh: int) -> Optional[float]:
            rid = all_runs[idx_r]
            ah = align_hs[idx_r]
            if not self._hour_ok_for_run(rid, param, rh, "det") or not self.is_det_cached(rid, param, rh, files_set=files_by_run[idx_r]):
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

        def _eps_vec_at(idx_r: int, rh: int) -> Optional[np.ndarray]:
            rid = all_runs[idx_r]
            ah = align_hs[idx_r]
            if not cfg.get("eps_supported", True) or not self._hour_ok_for_run(rid, param, rh, "eps_mean") or not self.is_eps_cached(rid, param, rh, files_set=files_by_run[idx_r], gust_fast=gust_fast):
                return None
            if ah > 0:
                if rh == ah:
                    cur = self.get_eps_grid(rid, param, rh, gust_fast=gust_fast)[:, re_i, ce_i].astype(np.float64)
                    return np.where(np.isfinite(cur), 0.0, np.nan)
                eb = eps_bases[idx_r]
                if eb is None:
                    return None
                return np.maximum(0.0, self.get_eps_grid(rid, param, rh, gust_fast=gust_fast)[:, re_i, ce_i].astype(np.float64) - eb)
            return self.get_eps_grid(rid, param, rh, gust_fast=gust_fast)[:, re_i, ce_i].astype(np.float64)

        det_values: List[Dict[str, Any]] = []
        det_finite: List[float] = []
        eps_vecs: List[np.ndarray] = []
        eps_member_runs: List[int] = []
        eps_runs_used = 0
        for idx_r, rid in enumerate(all_runs):
            rh, _dh = base_mod.compute_ref_hour(run_id, rid, eff_hour, self.param_max_hour(rid, param))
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
            ts_hours = [h for h in self.valid_hours_for_param(run_id, param, mode="det") if ov_min_h <= h <= ov_max_h]
            timeseries = []
            for h in ts_hours:
                vdt = run_dt + dt.timedelta(hours=h)
                det_runs_h: List[Optional[float]] = []
                det_fin_h: List[float] = []
                eps_vecs_h: List[np.ndarray] = []
                for idx_r, rid in enumerate(all_runs):
                    rh, _dh = base_mod.compute_ref_hour(run_id, rid, h, self.param_max_hour(rid, param))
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
            "eps_members_count": len(eps_members) if eps_members else IFS_EPS_MEMBERS * len(all_runs),
            "hour": eff_hour,
            "threshold": thr,
            "op": op_norm,
            "lat": round(snap_lat, 4),
            "lon": round(snap_lon, 4),
            "hsurf_m": hsurf_val,
            "is_land": is_land,
            "nearest_city": city_name,
            "nearest_km": city_km,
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
        det_step_h: int = 3,
        eps_step_h: int = 6,
        eps_horizon: str = "240h",
        gust_horizon: str = "180h",
    ) -> Tuple[str, List[Tuple[str, str, int]]]:
        rmax = self.get_run_max_hour(run_id)
        base_det_params = ["t2m", "tmax24h", "tmin24h", "tot_prec", "snow_prec", "h_snow", "gust6h", "clct", "sun24h", "pmsl", "hzerocl"]
        base_eps_params = ["t2m", "tot_prec", "snow_prec", "gust6h", "clct", "pmsl"]

        def _parse_h(h_val: Optional[str], default_h: int) -> int:
            s = str(h_val or f"{default_h}h").strip().lower().rstrip("h")
            if s.isdigit():
                return min(rmax, max(24, int(s)))
            return min(rmax, default_h)

        def _canonical(p: str) -> str:
            if p in IFS_PREC_WINDOWS:
                return "tot_prec"
            if p in IFS_SNOW_WINDOWS:
                return "snow_prec"
            if p == "gust24h":
                return "gust6h"
            if p in ("sun12h", "sun24h"):
                return "sun6h"
            if p == "snowlmt":
                return "hzerocl"
            return p

        def _expand(kind: str, params_list: Sequence[str], step_h: int, max_h: int, g_max_h: int) -> List[Tuple[str, str, int]]:
            out: List[Tuple[str, str, int]] = []
            seen_cp = set()
            for p in params_list:
                cp = _canonical(p)
                if kind == "eps" and cp in ("tmax24h", "tmin24h"):
                    cp = "t2m"
                if kind == "eps" and not IFS_PARAM_CONFIG.get(cp, {}).get("eps_supported", True):
                    continue
                if cp in seen_cp:
                    continue
                seen_cp.add(cp)
                if cp == "sun6h":
                    out += [(kind, "sun6h", sh) for sh in range(6, max_h + 1, 6)]
                elif cp == "gust6h":
                    cap = min(max_h, g_max_h, IFS_GUST_MAX_HOUR)
                    hrs = det_hours_for_max(cap) if (kind == "det" and step_h == 3) else list(range(0, cap + 1, max(6, step_h)))
                    out += [(kind, "gust6h", h) for h in hrs if h > 0]
                elif cp in ("tmax24h", "tmin24h"):
                    u00 = base_mod.utc00_hours_for_run(run_id, max_h)
                    out += [(kind, cp, h) for h in u00 if h > 0]
                elif cp in ("tot_prec", "snow_prec"):
                    hrs = det_hours_for_max(max_h) if (kind == "det" and step_h == 3) else list(range(0, max_h + 1, max(6, step_h)))
                    out += [(kind, cp, h) for h in hrs if h > 0]
                else:
                    hrs = det_hours_for_max(max_h) if (kind == "det" and step_h == 3) else list(range(0, max_h + 1, max(6, step_h)))
                    out += [(kind, cp, h) for h in hrs]
            return list(dict.fromkeys(out))

        g_cap = min(_parse_h(gust_horizon, IFS_GUST_MAX_HOUR), IFS_GUST_MAX_HOUR)

        if scope == "custom":
            d_step = det_step_h if det_step_h in (3, 6, 12) else 3
            e_step = eps_step_h if eps_step_h in (6, 12) else 6
            max_h = _parse_h(eps_horizon, rmax)
            tasks = _expand("det", [p for p in (custom_det or []) if p in IFS_PARAM_CONFIG], d_step, rmax, g_cap)
            tasks += _expand(
                "eps",
                [p for p in (custom_eps or []) if p in IFS_PARAM_CONFIG and IFS_PARAM_CONFIG[p].get("eps_supported", True)],
                e_step,
                max_h,
                g_cap,
            )
            deduped = list(dict.fromkeys(tasks))
            if not deduped:
                raise ValueError("Keine IFS-Parameter für das Vorladen ausgewählt.")
            return f"IFS (Det {d_step}h 0–{rmax}h / EPS {e_step}h 0–{max_h}h, Böen ≤{g_cap}h)", deduped

        if scope == "all_det":
            return f"IFS Alle Hauptläufe (0–{rmax}h, Böen ≤{g_cap}h)", _expand("det", base_det_params, 3, rmax, g_cap)

        if scope in ("param_det", "param_eps", "param_eps_12h", "param_eps_120h"):
            p = param if param in IFS_PARAM_CONFIG else "t2m"
            if scope == "param_det":
                return f"IFS Det {IFS_PARAM_CONFIG[p]['label']} (0–{rmax}h)", _expand("det", [p], 3, rmax, g_cap)
            if not IFS_PARAM_CONFIG[p].get("eps_supported", True):
                raise ValueError(f"{IFS_PARAM_CONFIG[p]['label']} ist im IFS-EPS nicht verfügbar (nur Hauptlauf).")
            max_h = 120 if scope == "param_eps_120h" else _parse_h(eps_horizon, rmax)
            st_h = 12 if scope == "param_eps_12h" else 6
            tasks = _expand("eps", [p], st_h, max_h, g_cap)
            return f"IFS EPS {IFS_PARAM_CONFIG[p]['label']} {st_h}h (0–{max_h}h)", tasks

        if scope in ("all_eps_6h", "all_eps_12h"):
            max_h = _parse_h(eps_horizon, rmax)
            st_h = 12 if scope == "all_eps_12h" else 6
            tasks = _expand("det", base_det_params, 3, rmax, g_cap)
            tasks += _expand("eps", base_eps_params, st_h, max_h, g_cap)
            return f"IFS Alle Hauptläufe + EPS {st_h}h (0–{max_h}h, Böen ≤{g_cap}h)", tasks

        raise ValueError(f"Unbekannter IFS-Preload-Umfang: {scope}")

    def start_preload_job(
        self,
        run_id: str,
        scope: str = "all_det",
        param: Optional[str] = None,
        custom_det: Optional[Sequence[str]] = None,
        custom_eps: Optional[Sequence[str]] = None,
        det_step_h: int = 3,
        eps_step_h: int = 6,
        eps_horizon: str = "240h",
        gust_horizon: str = "180h",
        gust_fast: bool = True,
    ) -> Dict[str, Any]:
        if not self._preload_lock.acquire(blocking=False):
            return {"ok": False, "error": "Es läuft bereits ein IFS-Preload.", "status": dict(self.preload_status)}
        try:
            label, tasks = self._build_preload_tasks(
                run_id, scope, param,
                custom_det=custom_det, custom_eps=custom_eps,
                det_step_h=det_step_h, eps_step_h=eps_step_h,
                eps_horizon=eps_horizon, gust_horizon=gust_horizon,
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
                    if self.is_eps_cached(run_id, p, h, files_set=files_set, gust_fast=gust_fast, allow_fast_fallback=False):
                        done += 1
                        skipped += 1
                    else:
                        to_fetch_eps.append((p, h))
                self._update_status(done=done, skipped=skipped, elapsed_s=round(time.time() - t0, 1))

                if to_fetch_eps and not cancel_event.is_set():
                    sun_eps_h = [h for p, h in to_fetch_eps if p == "sun6h"]
                    other_eps = [(p, h) for p, h in to_fetch_eps if p != "sun6h"]

                    if sun_eps_h and not cancel_event.is_set():
                        self._update_status(current_item=f"EPS Sonnenschein ({len(sun_eps_h)} 6h-Blöcke, {IFS_EPS_MEMBERS} Member)…")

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
                            run_id, sun_eps_h, cancel_event=cancel_event,
                            progress_cb=_eps_sun_prog, hour_done_cb=_eps_sun_done,
                            enforce_cache=False, return_arrays=False,
                        )
                        self.enforce_cache_limit(keep_run_id=run_id)

                    if other_eps and not cancel_event.is_set():
                        dl_pool = concurrent.futures.ThreadPoolExecutor(max_workers=IFS_DOWNLOAD_WORKERS)
                        coord = concurrent.futures.ThreadPoolExecutor(max_workers=min(3, len(other_eps)))
                        eps_cancelled = False
                        step_futs: List[concurrent.futures.Future[Any]] = []

                        def _run_eps_step(p: str, h: int) -> None:
                            if cancel_event.is_set():
                                raise InterruptedError("Preload abgebrochen")
                            self._update_status(
                                current_item=f"EPS {p} +{h:03d}h ({IFS_EPS_MEMBERS} Member)…",
                                elapsed_s=round(time.time() - t0, 1),
                            )

                            def _eps_cb(cur_n: int, tot_n: int, _p: str = p, _h: int = h) -> None:
                                self._update_status(
                                    current_item=f"EPS {_p} +{_h:03d}h ({cur_n}/{tot_n})…",
                                    elapsed_s=round(time.time() - t0, 1),
                                )

                            self.get_eps_grid(
                                run_id, p, h, workers=IFS_DOWNLOAD_WORKERS,
                                gust_fast=gust_fast, allow_fast_fallback=False,
                                cancel_event=cancel_event, progress_cb=_eps_cb,
                                pool=dl_pool, enforce_cache=False,
                            )

                        fetched_eps = 0
                        try:
                            step_futs = [coord.submit(_run_eps_step, p, h) for p, h in other_eps]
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

    def get_preload_status(self, run_id: str, gust_fast: bool = False) -> Dict[str, Any]:
        return {
            "status": self._get_status_snapshot(),
            "cached": self.get_cache_summary(run_id, gust_fast=gust_fast),
            "cache_mb": self.get_cache_mb(),
            "max_cache_mb": MAX_CACHE_MB,
        }
