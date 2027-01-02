#!/usr/bin/env python3
"""
ICON-EU & ICON-EU-EPS Engine für Europa (Hauptlauf 3h bis +120h & 40-Member-Ensemble 6h).

Ausschnitt:
  - Norden: Norddänemark (57.8°N)
  - Süden : ca. Rom (41.5°N)
  - Westen: Atlantikküste (-5.0°E)
  - Osten : Warschau (22.0°E)

Parameter:
  - t2m       : Temperatur 2 m (°C) — Hauptlauf (3h) & EPS (6h, 40 Member)
  - tmax24h   : Echte 24h-Höchsttemperatur (TMAX_2M, °C) — nur Hauptlauf (aus 6h-Zeitschrittmaxima)
  - tmin24h   : Echte 24h-Tiefsttemperatur (TMIN_2M, °C) — nur Hauptlauf (aus 6h-Zeitschrittminima)
  - tot_prec  : Akk. Niederschlag (mm) — Hauptlauf (3h) & EPS (6h, 40 Member)
  - h_snow    : Schneehöhe (cm) — nur Hauptlauf (3h), im EPS nicht verfügbar
  - snow_prec : Schneefallniederschlag (SNOW_GSP + SNOW_CON, mm WÄ) — Hauptlauf (3h) & EPS (6h, 40 Member)
  - gust6h    : 6h Windböen (VMAX_10M, km/h) — Hauptlauf (3h, aus 1h-Einzeldateien) & EPS (6h, 40 Member)
  - clct      : Gesamtbedeckungsgrad (CLCT, %) — Hauptlauf (3h) & EPS (6h, 40 Member)
  - sun12h    : 12h Sonnenscheindauer (h) — nur Hauptlauf (3h, abgeleitet aus direkter Solarstrahlung ASWDIR_S)
  - sun24h    : 24h Sonnenscheindauer (h) — Hauptlauf (3h) & EPS (6h, 40 Member, aus 3h-ASWDIR_S-Blöcken)

Teilt sich das strikte 5-GB-Cache-Limit mit ICON-D2 über den gemeinsamen cache/-Ordner.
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
import urllib.error
import urllib.parse
from typing import Any, Dict, List, Optional, Sequence, Tuple

import matplotlib.patheffects as pe
import numpy as np
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from PIL import Image
from scipy.ndimage import gaussian_filter
from scipy.spatial import cKDTree

import icon_d2_engine as base_mod

DWD_NWP_BASE = base_mod.DWD_NWP_BASE
MAX_CACHE_BYTES = base_mod.MAX_CACHE_BYTES
SOFT_CACHE_BYTES = base_mod.SOFT_CACHE_BYTES
MAX_CACHE_MB = base_mod.MAX_CACHE_MB
EU_MAX_AVAILABLE_RUNS = 6
SHARED_CACHE_LOCK = base_mod.SHARED_CACHE_LOCK
DEFAULT_DOWNLOAD_WORKERS = base_mod.DEFAULT_DOWNLOAD_WORKERS
EPS_GUST_DOWNLOAD_WORKERS = base_mod.EPS_GUST_DOWNLOAD_WORKERS
PROTECTED_CACHE_FILES = base_mod.PROTECTED_CACHE_FILES

# Europa-Ausschnitt (Zeile 0 = Nord / EU_LAT_MAX)
EU_LAT_MIN = 41.5
EU_LAT_MAX = 57.8
EU_LON_MIN = -5.0
EU_LON_MAX = 22.0
EU_REF_LAT = 49.65
EU_ASPECT_RATIO = ((EU_LON_MAX - EU_LON_MIN) * math.cos(math.radians(EU_REF_LAT))) / (EU_LAT_MAX - EU_LAT_MIN)

EU_RES_DET = 0.0625
EU_LATS_DET = np.round(np.arange(EU_LAT_MAX, EU_LAT_MIN - EU_RES_DET * 0.5, -EU_RES_DET), 4)
EU_LONS_DET = np.round(np.arange(EU_LON_MIN, EU_LON_MAX + EU_RES_DET * 0.5, EU_RES_DET), 4)
EU_NY_DET = len(EU_LATS_DET)  # 261
EU_NX_DET = len(EU_LONS_DET)  # 433

EU_RES_EPS = 0.10
EU_LATS_EPS = np.round(np.arange(EU_LAT_MAX, EU_LAT_MIN - EU_RES_EPS * 0.5, -EU_RES_EPS), 4)
EU_LONS_EPS = np.round(np.arange(EU_LON_MIN, EU_LON_MAX + EU_RES_EPS * 0.5, EU_RES_EPS), 4)
EU_NY_EPS = len(EU_LATS_EPS)  # 164
EU_NX_EPS = len(EU_LONS_EPS)  # 271

EU_HOURS_DET = list(range(0, 121, 3))       # 41 Schritte
EU_HOURS_EPS = list(range(0, 121, 6))       # 21 Schritte
EU_HOURS_EPS_12H = list(range(0, 121, 12))  # 11 Schritte
EU_EPS_MEMBERS = 40

EUROPE_CITIES: List[Dict[str, Any]] = [
    {"name": "Berlin", "lat": 52.5200, "lon": 13.4050, "tier": 1},
    {"name": "Hamburg", "lat": 53.5511, "lon": 9.9937, "tier": 1},
    {"name": "München", "lat": 48.1351, "lon": 11.5820, "tier": 1},
    {"name": "Köln", "lat": 50.9375, "lon": 6.9603, "tier": 2},
    {"name": "Frankfurt", "lat": 50.1109, "lon": 8.6821, "tier": 2},
    {"name": "Stuttgart", "lat": 48.7758, "lon": 9.1829, "tier": 2},
    {"name": "Leipzig", "lat": 51.3397, "lon": 12.3731, "tier": 2},
    {"name": "Dresden", "lat": 51.0504, "lon": 13.7373, "tier": 2},
    {"name": "Hannover", "lat": 52.3759, "lon": 9.7320, "tier": 2},
    {"name": "Nürnberg", "lat": 49.4521, "lon": 11.0767, "tier": 2},
    {"name": "Erfurt", "lat": 50.9848, "lon": 11.0299, "tier": 2},
    {"name": "Wien", "lat": 48.2082, "lon": 16.3738, "tier": 1},
    {"name": "Zürich", "lat": 47.3769, "lon": 8.5417, "tier": 1},
    {"name": "Bern", "lat": 46.9480, "lon": 7.4474, "tier": 2},
    {"name": "Genf", "lat": 46.2044, "lon": 6.1432, "tier": 2},
    {"name": "Innsbruck", "lat": 47.2692, "lon": 11.4041, "tier": 2},
    {"name": "Salzburg", "lat": 47.8095, "lon": 13.0550, "tier": 2},
    {"name": "Graz", "lat": 47.0707, "lon": 15.4395, "tier": 2},
    {"name": "Prag", "lat": 50.0755, "lon": 14.4378, "tier": 1},
    {"name": "Warschau", "lat": 52.2297, "lon": 21.0122, "tier": 1},
    {"name": "Krakau", "lat": 50.0647, "lon": 19.9450, "tier": 2},
    {"name": "Danzig", "lat": 54.3520, "lon": 18.6466, "tier": 2},
    {"name": "Breslau", "lat": 51.1079, "lon": 17.0385, "tier": 2},
    {"name": "Posen", "lat": 52.4064, "lon": 16.9252, "tier": 2},
    {"name": "Stettin", "lat": 53.4285, "lon": 14.5528, "tier": 2},
    {"name": "Paris", "lat": 48.8566, "lon": 2.3522, "tier": 1},
    {"name": "Lyon", "lat": 45.7640, "lon": 4.8357, "tier": 2},
    {"name": "Marseille", "lat": 43.2965, "lon": 5.3698, "tier": 1},
    {"name": "Bordeaux", "lat": 44.8378, "lon": -0.5792, "tier": 2},
    {"name": "Nantes", "lat": 47.2184, "lon": -1.5536, "tier": 2},
    {"name": "Straßburg", "lat": 48.5734, "lon": 7.7521, "tier": 2},
    {"name": "Toulouse", "lat": 43.6047, "lon": 1.4442, "tier": 2},
    {"name": "London", "lat": 51.5072, "lon": -0.1276, "tier": 1},
    {"name": "Birmingham", "lat": 52.4862, "lon": -1.8904, "tier": 2},
    {"name": "Manchester", "lat": 53.4808, "lon": -2.2426, "tier": 2},
    {"name": "Edinburgh", "lat": 55.9533, "lon": -3.1883, "tier": 1},
    {"name": "Amsterdam", "lat": 52.3676, "lon": 4.9041, "tier": 1},
    {"name": "Brüssel", "lat": 50.8503, "lon": 4.3517, "tier": 1},
    {"name": "Luxemburg", "lat": 49.6116, "lon": 6.1319, "tier": 2},
    {"name": "Kopenhagen", "lat": 55.6761, "lon": 12.5683, "tier": 1},
    {"name": "Aarhus", "lat": 56.1629, "lon": 10.2039, "tier": 2},
    {"name": "Aalborg", "lat": 57.0488, "lon": 9.9217, "tier": 2},
    {"name": "Malmö", "lat": 55.6050, "lon": 13.0038, "tier": 2},
    {"name": "Göteborg", "lat": 57.7089, "lon": 11.9746, "tier": 2},
    {"name": "Rom", "lat": 41.9028, "lon": 12.4964, "tier": 1},
    {"name": "Mailand", "lat": 45.4642, "lon": 9.1900, "tier": 1},
    {"name": "Venedig", "lat": 45.4408, "lon": 12.3155, "tier": 2},
    {"name": "Florenz", "lat": 43.7696, "lon": 11.2558, "tier": 2},
    {"name": "Turin", "lat": 45.0703, "lon": 7.6869, "tier": 2},
    {"name": "Bratislava", "lat": 48.1486, "lon": 17.1077, "tier": 2},
    {"name": "Budapest", "lat": 47.4979, "lon": 19.0402, "tier": 1},
    {"name": "Zagreb", "lat": 45.8150, "lon": 15.9819, "tier": 2},
    {"name": "Ljubljana", "lat": 46.0569, "lon": 14.5058, "tier": 2},
    {"name": "Barcelona", "lat": 41.3874, "lon": 2.1686, "tier": 2},
    {"name": "Brocken", "lat": 51.7991, "lon": 10.6156, "tier": 3},
    {"name": "Zugspitze", "lat": 47.4211, "lon": 10.9854, "tier": 3},
]

EU_PARAM_CONFIG: Dict[str, Dict[str, Any]] = {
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
        "cache_key": "TMAX_2M_24H",
        "eps_supported": False,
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
        "eps_supported": False,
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
        "default_threshold": 5.0,
        "default_op": "ge",
        "default_min": 0.0,
        "default_max": 55.0,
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
    "gust6h": {
        "label": "Windböen (6h)",
        "unit": "km/h",
        "cache_key": "VMAX_10M_6H",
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
        "cache_key": "VMAX_10M_24H",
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
        "presets": [
            {"label": "≤ 990 hPa (Sturmtief)", "value": 990.0, "op": "le"},
            {"label": "≤ 1000 hPa (Tief)", "value": 1000.0, "op": "le"},
            {"label": "≤ 1013 hPa", "value": 1013.0, "op": "le"},
            {"label": "≥ 1020 hPa (Hoch)", "value": 1020.0, "op": "ge"},
            {"label": "≥ 1030 hPa (Starkes Hoch)", "value": 1030.0, "op": "ge"},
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
        "label": "Sonnenschein (12h)",
        "unit": "h",
        "cache_key": "SUN_12H",
        "eps_supported": False,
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
        "label": "Sonnenschein (24h)",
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


def eu_parse_bbox_fractions(
    bbox: Optional[Tuple[float, float, float, float]] = None,
) -> Tuple[float, float, float, float, bool]:
    if bbox is None:
        return 0.0, 0.0, 1.0, 1.0, True
    lat_min, lat_max, lon_min, lon_max = bbox
    lat_lo = max(EU_LAT_MIN, min(EU_LAT_MAX, float(lat_min)))
    lat_hi = max(EU_LAT_MIN, min(EU_LAT_MAX, float(lat_max)))
    lon_lo = max(EU_LON_MIN, min(EU_LON_MAX, float(lon_min)))
    lon_hi = max(EU_LON_MIN, min(EU_LON_MAX, float(lon_max)))
    if lat_hi <= lat_lo or lon_hi <= lon_lo:
        return 0.0, 0.0, 1.0, 1.0, True
    fx0 = (lon_lo - EU_LON_MIN) / (EU_LON_MAX - EU_LON_MIN)
    fx1 = (lon_hi - EU_LON_MIN) / (EU_LON_MAX - EU_LON_MIN)
    fy0 = (EU_LAT_MAX - lat_hi) / (EU_LAT_MAX - EU_LAT_MIN)
    fy1 = (EU_LAT_MAX - lat_lo) / (EU_LAT_MAX - EU_LAT_MIN)
    is_full = fx0 <= 0.002 and fy0 <= 0.002 and fx1 >= 0.998 and fy1 >= 0.998
    return fx0, fy0, fx1, fy1, is_full


def eu_compute_output_size(
    fx0: float,
    fy0: float,
    fx1: float,
    fy1: float,
    out_w: int = 1000,
) -> Tuple[int, int]:
    w = max(400, min(1600, int(out_w)))
    frac_w = max(1e-4, fx1 - fx0)
    frac_h = max(1e-4, fy1 - fy0)
    h = int(round(w * (frac_h / frac_w) / EU_ASPECT_RATIO))
    h = max(200, min(2200, h))
    return w, h


def _atomic_save_npy(path: pathlib.Path, arr: np.ndarray) -> None:
    base_mod._atomic_save_npy(path, arr)


def _atomic_save_npz(path: pathlib.Path, arr: np.ndarray) -> None:
    base_mod._atomic_save_npz(path, arr)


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
    cfg = EU_PARAM_CONFIG[param]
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
            "eps_mean": "EPS Mittel (40)",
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

    # Diskrete Höhen-Bins für Schneefallgrenze (SNOWLMT) und Nullgradgrenze (HZEROCL)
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

    # Diskrete 6h-/24h-Windböen-Bins (Standard-Palette, keine explizite Stufenbreite)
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

    # Diskrete 12h-/24h-Sonnenscheindauer-Bins (Standard-Palette)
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

    # Basis-Stops bestimmen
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
            ticks: List[float] = [0, 15, 30, 50, 70, 85, 100]
        elif mode == "eps_spread":
            ticks = [s[0] for s in base_stops]
        else:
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
                "h_snow": [0, 0.5, 2, 5, 10, 20, 35, 60, 100],
                "snow_prec": [0, 0.5, 1, 3, 6, 12, 20, 32, 45],
                "snow3h": [0, 0.2, 0.5, 1, 2.5, 5, 8, 12, 15],
                "snow6h": [0, 0.2, 0.5, 1.5, 3, 6, 10, 15, 20],
                "snow12h": [0, 0.2, 1, 2, 5, 10, 15, 22, 30],
                "snow24h": [0, 0.5, 1, 2.5, 5, 10, 18, 28, 40],
                "snow48h": [0, 0.5, 1, 3, 8, 15, 25, 40, 60],
                "snowlmt": [0, 400, 800, 1200, 1600, 2000, 2600, 3200],
                "hzerocl": [0, 500, 1000, 1500, 2000, 2500, 3200, 4000],
                "gust6h": [20, 30, 40, 50, 60, 70, 80, 90, 100, 115, 130, 150],
                "gust24h": [20, 30, 40, 50, 60, 70, 80, 90, 100, 115, 130, 150],
                "pmsl": [965, 980, 995, 1005, 1013, 1020, 1030, 1040, 1050],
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


import weakref

class IconEuEngine:
    def __init__(self, base_dir: pathlib.Path, skip_init_cache_check: bool = False) -> None:
        self.base_dir = base_dir.resolve()
        self.data_dir = self.base_dir / "data"
        self.cache_dir = self.base_dir / "cache" / "icon_eu"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)

        self.grid_cache_path = self.data_dir / "icon_eu_grid_cache.npz"
        self.relief_png_path = self.cache_dir / "base_relief.png"
        self.borders_path = self.data_dir / "europe_borders.geo.json"
        self.de_states_path = self.data_dir / "bundeslaender_de.geo.json"

        self._grid: Optional[Dict[str, np.ndarray]] = None
        self._relief_rgb: Optional[np.ndarray] = None
        self._relief_lock = threading.Lock()
        self._relief_png_cache: "OrderedDict[Tuple[Any, ...], Tuple[bytes, str]]" = OrderedDict()
        self._grid_lock = threading.Lock()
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

            base_mod.invalidate_cache_size(root_cache)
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

    def _put_det_mem(self, run_id: str, param: str, hour: int, arr: np.ndarray) -> None:
        key = (run_id, param, int(hour))
        with self._mem_lock:
            self._det_mem_cache[key] = arr
            self._det_mem_cache.move_to_end(key)
            while len(self._det_mem_cache) > 96:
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
        arr16 = arr if arr.dtype == np.float16 else arr.astype(np.float16)
        with self._mem_lock:
            self._eps_raw_cache[key] = arr16
            self._eps_raw_cache.move_to_end(key)
            while len(self._eps_raw_cache) > 16:
                self._eps_raw_cache.popitem(last=False)

    def _get_eps_raw_mem(self, run_id: str, param: str, hour: int) -> Optional[np.ndarray]:
        key = (run_id, param, int(hour))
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
            while len(self._eps_asw_cache) > 16:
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
            self.is_eps_cached(run_id, param, hour, gust_fast=False, allow_fast_fallback=False)
            if param in ("gust6h", "gust24h")
            else True
        )
        has_fast = (
            self.is_eps_cached(run_id, param, hour, gust_fast=True, allow_fast_fallback=True)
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
        sum_stem = f"{param}_fast_h{int(hour):03d}" if use_fast else f"{param}_h{int(hour):03d}"
        disk_hit = base_mod.load_eps_summary(run_dir, sum_stem)
        if disk_hit is not None:
            self._put_eps_summary_mem(key, disk_hit)
            return disk_hit

        stack = self.get_eps_grid(run_id, param, hour, gust_fast=gust_fast)
        summary = base_mod.compute_and_save_eps_summary(run_dir, sum_stem, stack)
        self._put_eps_summary_mem(key, summary)
        return summary

    def get_cache_inventory(self) -> Dict[str, Any]:
        current_slug = base_mod.run_to_slug(self._active_run) if self._active_run else None
        return base_mod.scan_model_cache_inventory(self.cache_dir, current_slug)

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
        keep_slug = base_mod.run_to_slug(keep_run_id)
        removed = 0
        with self._cache_guard:
            for p in self.cache_dir.iterdir():
                if p.is_dir() and p.name != keep_slug:
                    shutil.rmtree(p, ignore_errors=True)
                    removed += 1
            base_mod.invalidate_cache_size(self.base_dir / "cache")
        self._clear_mem_caches(keep_run_id=keep_run_id)
        return {
            "ok": True,
            "removed_runs": removed,
            "cache_mb": self.get_cache_mb(),
            "max_cache_mb": MAX_CACHE_MB,
        }

    # ---------------- Lauf-Erkennung & Doppel-Gitter-Cache ----------------

    def _list_runs(self) -> List[str]:
        url = f"{DWD_NWP_BASE}/icon-eu/p/T_2M/r/"
        html = base_mod.http_get_bytes(url, timeout=15, accept_gzip=True).decode("utf-8", "replace")
        links = [
            urllib.parse.unquote(x).strip("/")
            for x in re.findall(r'href="([^"]+/)"', html)
            if not x.startswith((".", "?"))
        ]
        # Nur 6h-Hauptläufe (00/06/12/18Z) -> 03/09/15/21Z reichen nur +30h und fehlen im EPS!
        main_links: List[str] = []
        for x in links:
            if "T" not in x:
                continue
            try:
                if base_mod.parse_run_dt(x).hour % 6 == 0:
                    main_links.append(x)
            except Exception:
                continue
        main_links.sort(reverse=True)
        return main_links

    def list_complete_runs(self, force: bool = False, limit: int = EU_MAX_AVAILABLE_RUNS) -> List[str]:
        with self._run_lock:
            if not force and self._available_runs and (time.time() - self._active_run_checked_at) < 300:
                return list(self._available_runs[:limit])

            runs = self._list_runs()
            found: List[str] = []
            if runs:
                candidates = runs[: min(12, len(runs))]

                def _is_locally_cached_run(r: str) -> bool:
                    d = self.cache_dir / base_mod.run_to_slug(r)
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
                    det_120 = f"{DWD_NWP_BASE}/icon-eu/p/T_2M/r/{r_enc}/s/PT120H00M.grib2"
                    eps_120 = f"{DWD_NWP_BASE}/icon-eu-eps/p/T_2M/r/{r_enc}/e/40/s/PT120H00M.grib2"
                    st_d = base_mod.http_exists_status(det_120, timeout=6)
                    if st_d == 404:
                        return False
                    st_e = base_mod.http_exists_status(eps_120, timeout=6)
                    if st_e == 404:
                        return False
                    if st_d == 200 and st_e == 200:
                        return True
                    time.sleep(0.25)
                    return base_mod.http_exists_status(det_120, timeout=6) == 200 and base_mod.http_exists_status(eps_120, timeout=6) == 200

                batch1 = candidates[: min(len(candidates), limit + 2)]
                batch2 = candidates[len(batch1):]
                with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                    for batch in (batch1, batch2):
                        if not batch or len(found) >= limit:
                            break
                        statuses = list(pool.map(_check_complete, batch))
                        for r, ok in zip(batch, statuses):
                            if ok:
                                found.append(r)
                                if len(found) >= limit:
                                    break

                if not found:
                    def _check_00(r: str) -> bool:
                        r_enc = urllib.parse.quote(r, safe="")
                        det_00 = f"{DWD_NWP_BASE}/icon-eu/p/T_2M/r/{r_enc}/s/PT000H00M.grib2"
                        eps_00 = f"{DWD_NWP_BASE}/icon-eu-eps/p/T_2M/r/{r_enc}/e/01/s/PT000H00M.grib2"
                        return base_mod.http_exists(det_00, timeout=6) and base_mod.http_exists(eps_00, timeout=6)

                    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                        for batch in (batch1, batch2):
                            if not batch or len(found) >= limit:
                                break
                            statuses0 = list(pool.map(_check_00, batch))
                            for r, ok in zip(batch, statuses0):
                                if ok:
                                    found.append(r)
                                    if len(found) >= limit:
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
                    found = found[:limit]

            if not found:
                if self._available_runs:
                    return list(self._available_runs[:limit])
                if self._active_run:
                    return [self._active_run]
                raise RuntimeError("Kein vollständiger ICON-EU / ICON-EU-EPS Lauf verfügbar.")

            newest = found[0]
            self._available_runs = list(found)
            self._active_run = newest
            self._active_run_checked_at = time.time()
            base_mod._cleanup_dwd_classic_caches_for_runs(set(found))
            print(f"[ICON-EU] Verfügbare Läufe ({len(found)}): {', '.join(found)}", flush=True)
            return list(found[:limit])

    def find_latest_complete_run(self, force: bool = False) -> str:
        return self.list_complete_runs(force=force, limit=EU_MAX_AVAILABLE_RUNS)[0]

    def _run_dir(self, run_id: str, create: bool = True) -> pathlib.Path:
        d = self.cache_dir / base_mod.run_to_slug(run_id)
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

            if run_id is None:
                run_id = self.find_latest_complete_run()
            r_enc = urllib.parse.quote(run_id, safe="")
            cos_ref = math.cos(math.radians(EU_REF_LAT))
            print(f"[ICON-EU] Erzeuge einmaligen Doppel-Gitter-Cache aus Lauf {run_id}...", flush=True)

            # 1. Det-Gitter (~6.5 km -> 0.0625° = 261x433)
            d_lat = base_mod.decode_grib_message(
                base_mod.http_get_bytes(f"{DWD_NWP_BASE}/icon-eu/p/CLAT/r/{r_enc}/s/PT000H00M.grib2")
            )
            d_lon = base_mod.decode_grib_message(
                base_mod.http_get_bytes(f"{DWD_NWP_BASE}/icon-eu/p/CLON/r/{r_enc}/s/PT000H00M.grib2")
            )
            d_hsurf = base_mod.decode_grib_message(
                base_mod.http_get_bytes(f"{DWD_NWP_BASE}/icon-eu/p/HSURF/r/{r_enc}/s/PT000H00M.grib2")
            )
            try:
                d_land = base_mod.decode_grib_message(
                    base_mod.http_get_bytes(f"{DWD_NWP_BASE}/icon-eu/p/FR_LAND/r/{r_enc}/s/PT000H00M.grib2")
                )
            except Exception:
                d_land = np.where(np.isfinite(d_hsurf) & (d_hsurf > 0.1), 1.0, 0.0)

            d_valid_raw = np.isfinite(d_lat) & np.isfinite(d_lon)
            d_src = np.column_stack([d_lat[d_valid_raw], d_lon[d_valid_raw] * cos_ref])
            d_vidx = np.flatnonzero(d_valid_raw)
            d_tree = cKDTree(d_src)
            lat2d_d, lon2d_d = np.meshgrid(EU_LATS_DET, EU_LONS_DET, indexing="ij")
            d_dist, d_nn = d_tree.query(np.column_stack([lat2d_d.ravel(), lon2d_d.ravel() * cos_ref]), workers=min(4, os.cpu_count() or 2))
            det_idx = d_vidx[d_nn].reshape(EU_NY_DET, EU_NX_DET).astype(np.int32)
            det_valid = d_dist.reshape(EU_NY_DET, EU_NX_DET) <= 0.18
            hsurf_grid = np.where(det_valid, d_hsurf[det_idx], np.nan).astype(np.float32)
            fr_land_grid = np.where(det_valid, d_land[det_idx], 0.0).astype(np.float32)

            # 2. EPS-Gitter (~13-20 km -> 0.10° = 164x271)
            e_lat = base_mod.decode_grib_message(
                base_mod.http_get_bytes(f"{DWD_NWP_BASE}/icon-eu-eps/p/CLAT/r/{r_enc}/e/01/s/PT000H00M.grib2")
            )
            e_lon = base_mod.decode_grib_message(
                base_mod.http_get_bytes(f"{DWD_NWP_BASE}/icon-eu-eps/p/CLON/r/{r_enc}/e/01/s/PT000H00M.grib2")
            )
            e_valid_raw = np.isfinite(e_lat) & np.isfinite(e_lon)
            e_src = np.column_stack([e_lat[e_valid_raw], e_lon[e_valid_raw] * cos_ref])
            e_vidx = np.flatnonzero(e_valid_raw)
            e_tree = cKDTree(e_src)
            lat2d_e, lon2d_e = np.meshgrid(EU_LATS_EPS, EU_LONS_EPS, indexing="ij")
            e_dist, e_nn = e_tree.query(np.column_stack([lat2d_e.ravel(), lon2d_e.ravel() * cos_ref]), workers=min(4, os.cpu_count() or 2))
            eps_idx = e_vidx[e_nn].reshape(EU_NY_EPS, EU_NX_EPS).astype(np.int32)
            eps_valid = e_dist.reshape(EU_NY_EPS, EU_NX_EPS) <= 0.35

            grid = {
                "det_idx": det_idx,
                "det_valid": det_valid,
                "eps_idx": eps_idx,
                "eps_valid": eps_valid,
                "hsurf_grid": hsurf_grid,
                "fr_land_grid": fr_land_grid,
            }
            tmp = self.grid_cache_path.parent / f"{self.grid_cache_path.stem}.{os.getpid()}.{threading.get_ident()}.tmp.npz"
            try:
                np.savez_compressed(tmp, **grid)
                os.replace(tmp, self.grid_cache_path)
            except Exception:
                tmp.unlink(missing_ok=True)
                raise
            self._grid = grid
            print(
                f"[ICON-EU] Gitter-Cache gespeichert: Det {EU_NY_DET}x{EU_NX_DET}, EPS {EU_NY_EPS}x{EU_NX_EPS}",
                flush=True,
            )
            return grid

    # ---------------- Höhenkarte ----------------

    def _get_relief_rgb(self, run_id: Optional[str] = None) -> np.ndarray:
        if self._relief_rgb is not None:
            return self._relief_rgb
        grid = self.ensure_grid_cache(run_id=run_id)
        hsurf = np.where(np.isfinite(grid["hsurf_grid"]), grid["hsurf_grid"], 0.0).astype(np.float32)
        is_sea = grid["fr_land_grid"] < 0.5

        xs = np.array([s[0] for s in base_mod.RELIEF_STOPS], dtype=np.float32)
        rs = np.array([s[1] for s in base_mod.RELIEF_STOPS], dtype=np.float32)
        gs = np.array([s[2] for s in base_mod.RELIEF_STOPS], dtype=np.float32)
        bs = np.array([s[3] for s in base_mod.RELIEF_STOPS], dtype=np.float32)

        r = np.interp(hsurf, xs, rs)
        g = np.interp(hsurf, xs, gs)
        b = np.interp(hsurf, xs, bs)

        dy, dx = np.gradient(hsurf, 6500.0)
        slope = np.arctan(np.sqrt(dx * dx + dy * dy) * 5.0)
        aspect = np.arctan2(-dy, dx)
        az = math.radians(315.0)
        alt = math.radians(42.0)
        shade = math.sin(alt) * np.cos(slope) + math.cos(alt) * np.sin(slope) * np.cos(az - aspect)
        shade = np.clip(0.84 + 0.24 * (shade - 0.65), 0.72, 1.12)

        r = np.where(is_sea, 200.0, r * shade)
        g = np.where(is_sea, 223.0, g * shade)
        b = np.where(is_sea, 241.0, b * shade)

        self._relief_rgb = np.clip(np.round(np.stack([r, g, b], axis=-1)), 0, 255).astype(np.uint8)
        return self._relief_rgb

    def ensure_relief_png(self, run_id: Optional[str] = None) -> pathlib.Path:
        with self._relief_lock:
            if self.relief_png_path.exists():
                try:
                    with Image.open(self.relief_png_path) as existing:
                        if existing.width >= 950:
                            return self.relief_png_path
                except Exception:
                    pass
            rgb = self._get_relief_rgb(run_id=run_id)
            rw, rh = eu_compute_output_size(0.0, 0.0, 1.0, 1.0, out_w=1000)
            img = Image.fromarray(rgb, mode="RGB").resize((rw, rh), Image.Resampling.BILINEAR)
            tmp = self.relief_png_path.parent / f"{self.relief_png_path.stem}.{os.getpid()}.{threading.get_ident()}.tmp.png"
            try:
                img.save(tmp, format="PNG", optimize=True)
                os.replace(tmp, self.relief_png_path)
            except Exception:
                tmp.unlink(missing_ok=True)
                raise
            print(f"[ICON-EU] Höhenkarte erzeugt: {self.relief_png_path} ({rw}x{rh})", flush=True)
            return self.relief_png_path

    def relief_etag(self, bbox: Optional[Tuple[float, float, float, float]] = None, out_w: int = 1000) -> str:
        fx0, fy0, fx1, fy1, is_full = eu_parse_bbox_fractions(bbox)
        rw, rh = eu_compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bkey = "full" if is_full else f"{round(fx0, 4)}-{round(fy0, 4)}-{round(fx1, 4)}-{round(fy1, 4)}"
        mt = 0
        try:
            mt = int(self.relief_png_path.stat().st_mtime)
        except OSError:
            pass
        return f'"rel-eu-{mt}-{bkey}-{rw}x{rh}"'

    def render_relief_png_with_etag(
        self,
        bbox: Optional[Tuple[float, float, float, float]] = None,
        out_w: int = 1000,
    ) -> Tuple[bytes, str]:
        fx0, fy0, fx1, fy1, is_full = eu_parse_bbox_fractions(bbox)
        rw, rh = eu_compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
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

    def _convert(
        self,
        param: str,
        arr: np.ndarray,
        hsurf_grid: Optional[np.ndarray] = None,
    ) -> np.ndarray:
        out = arr.astype(np.float32, copy=False)
        if param in ("t2m", "tmax24h", "tmin24h", "tmax_blk", "tmin_blk"):
            return out - np.float32(273.15)
        if param == "h_snow":
            return out * np.float32(100.0)
        if param == "snowlmt":
            cleaned = np.where(out < -500.0, np.nan, out)
            cleaned = np.where(np.isfinite(cleaned) & (cleaned < 0.0), 0.0, cleaned)
            return cleaned.astype(np.float32)
        if param == "hzerocl":
            # ICON-EU nutzt -999.0 als Sentinel bei durchgängigem Frost -> auf max(0, HSURF) setzen
            fallback = np.maximum(0.0, hsurf_grid).astype(np.float32) if hsurf_grid is not None else np.float32(0.0)
            cleaned = np.where(np.isfinite(out) & (out < -500.0), fallback, out)
            cleaned = np.where(np.isfinite(cleaned) & (cleaned < 0.0), 0.0, cleaned)
            return cleaned.astype(np.float32)
        if param in ("tot_prec", "snow_prec"):
            return np.where(np.isfinite(out) & (out < 0.0), 0.0, out).astype(np.float32)
        if param in ("gust6h", "gust24h", "gust1h"):
            cleaned = np.where(np.isfinite(out) & (out < 0.0), 0.0, out)
            return (cleaned * np.float32(3.6)).astype(np.float32)
        if param == "pmsl":
            return (out / np.float32(100.0)).astype(np.float32)
        if param == "clct":
            return np.where(np.isfinite(out), np.clip(out, 0.0, 100.0), np.nan).astype(np.float32)
        return out

    def _is_det_vmax_1h_cached(self, run_id: str, sub_h: int, files_set: Optional[set] = None) -> bool:
        name = f"det_VMAX_10M_1H_h{int(sub_h):03d}.npy"
        if files_set is not None:
            return name in files_set
        return (self._run_dir(run_id) / name).exists()

    def _is_det_sun_1h_cached(self, run_id: str, sub_h: int, files_set: Optional[set] = None) -> bool:
        name = f"det_SUN_1H_h{int(sub_h):03d}.npy"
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
            mem = self._get_det_mem(run_id, "sun1h", sh)
            if mem is not None:
                out[sh] = mem
            else:
                path = run_dir / f"det_SUN_1H_h{sh:03d}.npy"
                if path.exists():
                    arr = base_mod._safe_load_npy(path)
                    if arr is not None:
                        self._put_det_mem(run_id, "sun1h", sh, arr)
                        out[sh] = arr
                    else:
                        missing.append(sh)
                else:
                    missing.append(sh)

        if not missing:
            return out

        lock = self._get_lock(f"eu:sun1h:{run_id}")
        base_mod._acquire_lock_cancellable(lock, cancel_event)
        try:
            still_missing: List[int] = []
            for sh in missing:
                mem = self._get_det_mem(run_id, "sun1h", sh)
                if mem is not None:
                    out[sh] = mem
                else:
                    path = run_dir / f"det_SUN_1H_h{sh:03d}.npy"
                    if path.exists():
                        arr = base_mod._safe_load_npy(path)
                        if arr is not None:
                            self._put_det_mem(run_id, "sun1h", sh, arr)
                            out[sh] = arr
                        else:
                            still_missing.append(sh)
                    else:
                        still_missing.append(sh)

            if not still_missing:
                return out

            grid = self.ensure_grid_cache(run_id=run_id)
            valid_mask = grid["det_valid"]
            det_idx = grid["det_idx"]
            hsurf_grid = grid["hsurf_grid"]
            lat2d, lon2d = np.meshgrid(EU_LATS_DET, EU_LONS_DET, indexing="ij")
            run_dt = base_mod.parse_run_dt(run_id)

            solar_cache: Dict[int, Tuple[np.ndarray, np.ndarray]] = {}
            daylight_missing: List[int] = []
            zeros = np.where(valid_mask, 0.0, np.nan).astype(np.float32)

            for sh in still_missing:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("Preload abgebrochen")
                f_a, cs_h, max_elev = base_mod.compute_solar_clearsky_hour(
                    lat2d, lon2d, hsurf_grid, run_dt + dt.timedelta(hours=sh)
                )
                if max_elev < 0.5:
                    path = run_dir / f"det_SUN_1H_h{sh:03d}.npy"
                    _atomic_save_npy(path, zeros)
                    self._put_det_mem(run_id, "sun1h", sh, zeros)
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
                    hit = self._get_det_mem(run_id, "aswdir_s", k)
                    if hit is not None:
                        asw_map[k] = hit
                    else:
                        to_fetch_asw.append(k)

                if to_fetch_asw:
                    r_enc = urllib.parse.quote(run_id, safe="")

                    def _fetch_asw(k: int) -> Tuple[int, np.ndarray]:
                        if cancel_event is not None and cancel_event.is_set():
                            raise InterruptedError("Preload abgebrochen")
                        url = f"{DWD_NWP_BASE}/icon-eu/p/ASWDIR_S/r/{r_enc}/s/PT{k:03d}H00M.grib2"
                        vals = base_mod.decode_grib_message(
                            base_mod.http_get_bytes(url, timeout=20, retries=3, cancel_event=cancel_event)
                        )
                        reg = np.where(valid_mask, vals[det_idx], np.nan).astype(np.float32)
                        reg = np.where(np.isfinite(reg) & (reg < 0.0), 0.0, reg).astype(np.float32)
                        return k, reg

                    pool = concurrent.futures.ThreadPoolExecutor(
                        max_workers=min(DEFAULT_DOWNLOAD_WORKERS, len(to_fetch_asw))
                    )
                    cancelled = False
                    futs = [pool.submit(_fetch_asw, k) for k in to_fetch_asw]
                    try:
                        for fut in base_mod._iter_completed_cancellable(futs, cancel_event):
                            k, reg = fut.result()
                            asw_map[k] = reg
                            self._put_det_mem(run_id, "aswdir_s", k, reg)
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
                        base_mod._shutdown_pool(pool, cancel_event, cancelled)

                for sh in daylight_missing:
                    if cancel_event is not None and cancel_event.is_set():
                        raise InterruptedError("Preload abgebrochen")
                    f_a, cs_h = solar_cache[sh]
                    sun_1h = base_mod.compute_sun_1h_from_aswdir(
                        asw_map[sh - 1], asw_map[sh], sh, valid_mask, f_a, cs_h
                    )
                    path = run_dir / f"det_SUN_1H_h{sh:03d}.npy"
                    _atomic_save_npy(path, sun_1h)
                    self._put_det_mem(run_id, "sun1h", sh, sun_1h)
                    out[sh] = sun_1h
                    if progress_cb is not None:
                        progress_cb(sh)

            if enforce_cache:
                self.enforce_cache_limit(keep_run_id=run_id)
        finally:
            lock.release()
        return out

    @staticmethod
    def _sun_3h_sub_hours(hour: int, win_h: int) -> List[int]:
        h = int(hour)
        return [sh for sh in range(3, h + 1, 3) if sh > h - int(win_h)]

    def _is_eps_sun_3h_cached(self, run_id: str, sub_h: int, files_set: Optional[set] = None) -> bool:
        return base_mod.eps_cache_exists(self._run_dir(run_id), f"eps_SUN_3H_h{int(sub_h):03d}", files_set=files_set)

    def _ensure_eps_sun_3h_hours(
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
        req_hours = sorted({int(sh) for sh in sub_hours if int(sh) >= 3 and int(sh) % 3 == 0})
        out: Dict[int, np.ndarray] = {}
        missing: List[int] = []
        run_dir = self._run_dir(run_id)
        for sh in req_hours:
            if not return_arrays and self._is_eps_sun_3h_cached(run_id, sh):
                continue
            mem = self._get_eps_raw_mem(run_id, "sun3h", sh)
            if mem is not None:
                if return_arrays:
                    out[sh] = mem
            else:
                cached = base_mod.load_eps_stack(run_dir, f"eps_SUN_3H_h{sh:03d}")
                if cached is not None:
                    if return_arrays:
                        self._put_eps_raw_mem(run_id, "sun3h", sh, cached)
                        out[sh] = cached
                else:
                    missing.append(sh)

        if not missing:
            return out

        grid = self.ensure_grid_cache(run_id=run_id)
        eps_valid = grid["eps_valid"]
        eps_idx = grid["eps_idx"]
        iy = np.round(np.linspace(0, EU_NY_DET - 1, EU_NY_EPS)).astype(np.intp)
        ix = np.round(np.linspace(0, EU_NX_DET - 1, EU_NX_EPS)).astype(np.intp)
        hsurf_eps = grid["hsurf_grid"][np.ix_(iy, ix)]
        lat2d, lon2d = np.meshgrid(EU_LATS_EPS, EU_LONS_EPS, indexing="ij")
        run_dt = base_mod.parse_run_dt(run_id)

        solar_cache: Dict[int, Tuple[np.ndarray, np.ndarray]] = {}
        daylight_missing: List[int] = []
        zeros_3d = np.broadcast_to(
            np.where(eps_valid, 0.0, np.nan).astype(np.float32),
            (EU_EPS_MEMBERS, EU_NY_EPS, EU_NX_EPS),
        ).copy()

        saved_any = False
        try:
            for sh in missing:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("Preload abgebrochen")
                f_a1, cs1, e1 = base_mod.compute_solar_clearsky_hour(
                    lat2d, lon2d, hsurf_eps, run_dt + dt.timedelta(hours=sh - 2)
                )
                f_a2, cs2, e2 = base_mod.compute_solar_clearsky_hour(
                    lat2d, lon2d, hsurf_eps, run_dt + dt.timedelta(hours=sh - 1)
                )
                f_a3, cs3, e3 = base_mod.compute_solar_clearsky_hour(
                    lat2d, lon2d, hsurf_eps, run_dt + dt.timedelta(hours=sh)
                )
                max_elev_3h = max(e1, e2, e3)
                if max_elev_3h < 0.5:
                    h_lock = self._get_lock(f"eu:eps_sun3h:{run_id}:{sh}")
                    base_mod._acquire_lock_cancellable(h_lock, cancel_event)
                    try:
                        cached = base_mod.load_eps_stack(run_dir, f"eps_SUN_3H_h{sh:03d}")
                        if cached is not None:
                            sun_3h = cached
                        else:
                            base_mod.save_eps_stack(run_dir, f"eps_SUN_3H_h{sh:03d}", zeros_3d)
                            saved_any = True
                            sun_3h = zeros_3d
                        if return_arrays:
                            self._put_eps_raw_mem(run_id, "sun3h", sh, sun_3h)
                            out[sh] = sun_3h
                    finally:
                        h_lock.release()
                    if hour_done_cb is not None:
                        hour_done_cb(sh)
                else:
                    f_astro_3h = (f_a1 + f_a2 + f_a3).astype(np.float32)
                    cs_hor_3h = ((cs1 + cs2 + cs3) / np.float32(3.0)).astype(np.float32)
                    solar_cache[sh] = (f_astro_3h, cs_hor_3h)
                    daylight_missing.append(sh)

            if daylight_missing:
                req_asw = sorted({sh for sh in daylight_missing} | {sh - 3 for sh in daylight_missing if sh > 3})
                asw_refcount: Dict[int, int] = {}
                for sh in daylight_missing:
                    asw_refcount[sh] = asw_refcount.get(sh, 0) + 1
                    if sh - 3 > 0:
                        asw_refcount[sh - 3] = asw_refcount.get(sh - 3, 0) + 1
                asw_map: Dict[int, np.ndarray] = {0: zeros_3d}
                to_fetch_asw: List[int] = []
                for k in req_asw:
                    hit = self._get_eps_asw_mem(run_id, k)
                    if hit is not None:
                        asw_map[k] = hit
                    else:
                        to_fetch_asw.append(k)

                remaining_daylight = list(daylight_missing)

                def _save_ready_blocks() -> None:
                    nonlocal saved_any
                    still_pending: List[int] = []
                    for sh in remaining_daylight:
                        if (sh - 3) in asw_map and sh in asw_map:
                            if cancel_event is not None and cancel_event.is_set():
                                raise InterruptedError("Preload abgebrochen")
                            h_lock = self._get_lock(f"eu:eps_sun3h:{run_id}:{sh}")
                            base_mod._acquire_lock_cancellable(h_lock, cancel_event)
                            try:
                                cached = base_mod.load_eps_stack(run_dir, f"eps_SUN_3H_h{sh:03d}")
                                if cached is not None:
                                    sun_3h = cached
                                else:
                                    f_astro_3h, cs_hor_3h = solar_cache[sh]
                                    dir_3h = np.maximum(
                                        np.float32(0.0),
                                        (np.float32(sh) * asw_map[sh] - np.float32(sh - 3) * asw_map[sh - 3]) / np.float32(3.0),
                                    )
                                    ratio = np.divide(
                                        dir_3h,
                                        cs_hor_3h,
                                        out=np.zeros_like(dir_3h, dtype=np.float32),
                                        where=cs_hor_3h > np.float32(3.0),
                                    )
                                    frac = np.clip((ratio - np.float32(0.03)) / np.float32(0.92), np.float32(0.0), np.float32(1.0))
                                    sun_3h = np.round(np.where(eps_valid, f_astro_3h * frac, np.nan), 2).astype(np.float32)
                                    base_mod.save_eps_stack(run_dir, f"eps_SUN_3H_h{sh:03d}", sun_3h)
                                    saved_any = True
                                if return_arrays:
                                    self._put_eps_raw_mem(run_id, "sun3h", sh, sun_3h)
                                    out[sh] = sun_3h
                            finally:
                                h_lock.release()
                            for ref_k in (sh - 3, sh):
                                if ref_k > 0 and ref_k in asw_refcount:
                                    asw_refcount[ref_k] -= 1
                                    if asw_refcount[ref_k] <= 0:
                                        asw_map.pop(ref_k, None)
                            if hour_done_cb is not None:
                                hour_done_cb(sh)
                        else:
                            still_pending.append(sh)
                    remaining_daylight[:] = still_pending

                _save_ready_blocks()

                if to_fetch_asw and remaining_daylight:
                    t0 = time.time()
                    r_enc = urllib.parse.quote(run_id, safe="")
                    asw_classic_urls = base_mod.resolve_dwd_classic_eps_urls(
                        "icon-eu-eps", run_id, "ASWDIR_S", cancel_event=cancel_event
                    )
                    has_classic_asw = any(k in asw_classic_urls for k in to_fetch_asw)
                    eff_workers = max(1, min(40, int(EPS_GUST_DOWNLOAD_WORKERS if workers is None else workers)))
                    total_jobs = len(to_fetch_asw) * EU_EPS_MEMBERS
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
                        url = f"{DWD_NWP_BASE}/icon-eu-eps/p/ASWDIR_S/r/{r_enc}/e/{m:02d}/s/PT{k:03d}H00M.grib2"
                        vals = base_mod.decode_grib_message(
                            base_mod.http_get_bytes(url, timeout=20, retries=3, cancel_event=cancel_event)
                        )
                        reg = np.where(eps_valid, vals[eps_idx], np.nan).astype(np.float32)
                        reg = np.where(np.isfinite(reg) & (reg < 0.0), 0.0, reg).astype(np.float32)
                        return m - 1, reg

                    def _fetch_asw_step(k: int) -> Tuple[int, np.ndarray]:
                        nonlocal done_jobs, classic_steps
                        asw_lock = self._get_lock(f"eu:eps_asw:{run_id}:{k}")
                        base_mod._acquire_lock_cancellable(asw_lock, cancel_event)
                        try:
                            hit = self._get_eps_asw_mem(run_id, k)
                            if hit is not None:
                                with prog_lock:
                                    done_jobs += EU_EPS_MEMBERS
                                    if progress_cb is not None:
                                        progress_cb(min(done_jobs, total_jobs), total_jobs)
                                return k, hit
                            # Fast-Path: alle 40 Member aus 1 .grib2.bz2-Datei (40x weniger HTTP-Requests)
                            if k in asw_classic_urls:
                                c_arr = base_mod.fetch_dwd_classic_eps_step(
                                    "icon-eu-eps",
                                    run_id,
                                    "ASWDIR_S",
                                    k,
                                    eps_idx,
                                    eps_valid,
                                    expected_members=EU_EPS_MEMBERS,
                                    cancel_event=cancel_event,
                                    split_across_workers=(len(to_fetch_asw) <= 2),
                                )
                                if c_arr is not None:
                                    arr = np.where(np.isfinite(c_arr) & (c_arr < 0.0), 0.0, c_arr).astype(np.float32)
                                    self._put_eps_asw_mem(run_id, k, arr)
                                    with prog_lock:
                                        classic_steps += 1
                                        done_jobs += EU_EPS_MEMBERS
                                        if progress_cb is not None:
                                            progress_cb(min(done_jobs, total_jobs), total_jobs)
                                    return k, arr
                            arr = np.full((EU_EPS_MEMBERS, EU_NY_EPS, EU_NX_EPS), np.nan, dtype=np.float32)
                            m_futs = [dl_pool.submit(_fetch_eps_asw, m, k) for m in range(1, EU_EPS_MEMBERS + 1)]
                            try:
                                for fut in base_mod._iter_completed_cancellable(m_futs, cancel_event):
                                    m_idx, reg = fut.result()
                                    arr[m_idx] = reg
                                    with prog_lock:
                                        done_jobs += 1
                                        if progress_cb is not None and (done_jobs % 15 == 0 or done_jobs == total_jobs):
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
                        for fut in base_mod._iter_completed_cancellable(step_futs, cancel_event):
                            k, arr = fut.result()
                            asw_map[k] = arr
                            _save_ready_blocks()
                        src_note = f" [{classic_steps}/{len(to_fetch_asw)} Multi-Member-Bündel]" if classic_steps else ""
                        print(
                            f"[ICON-EU-EPS] ASWDIR_S {len(to_fetch_asw)} Termine{src_note} geladen in {time.time() - t0:.1f} s",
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
                        base_mod._shutdown_pool(coord, cancel_event, cancelled)
                        base_mod._shutdown_pool(dl_pool, cancel_event, cancelled)
        finally:
            if saved_any:
                if enforce_cache and not (cancel_event is not None and cancel_event.is_set()):
                    self.enforce_cache_limit(keep_run_id=run_id)
        return out

    def _get_det_vmax_1h(self, run_id: str, sub_h: int, enforce_cache: bool = True) -> np.ndarray:
        h = int(sub_h)
        mem = self._get_det_mem(run_id, "gust1h", h)
        if mem is not None:
            return mem
        path = self._run_dir(run_id) / f"det_VMAX_10M_1H_h{h:03d}.npy"
        if path.exists():
            arr = base_mod._safe_load_npy(path)
            if arr is not None:
                self._put_det_mem(run_id, "gust1h", h, arr)
                return arr
        lock = self._get_lock(f"eu:det:{run_id}:gust1h:{h}")
        with lock:
            mem = self._get_det_mem(run_id, "gust1h", h)
            if mem is not None:
                return mem
            if path.exists():
                arr = base_mod._safe_load_npy(path)
                if arr is not None:
                    self._put_det_mem(run_id, "gust1h", h, arr)
                    return arr
            grid = self.ensure_grid_cache(run_id=run_id)
            r_enc = urllib.parse.quote(run_id, safe="")
            url = f"{DWD_NWP_BASE}/icon-eu/p/VMAX_10M/r/{r_enc}/s/PT{h:03d}H00M.grib2"
            raw_vals = base_mod.decode_grib_message(base_mod.http_get_bytes(url, timeout=15, retries=2))
            reg = np.where(grid["det_valid"], raw_vals[grid["det_idx"]], np.nan).astype(np.float32)
            conv = np.round(self._convert("gust1h", reg), 1).astype(np.float32)
            _atomic_save_npy(path, conv)
            self._put_det_mem(run_id, "gust1h", h, conv)
            if enforce_cache:
                self.enforce_cache_limit(keep_run_id=run_id)
            return conv

    def _is_det_temp_blk_cached(self, run_id: str, dwd_param: str, k: int, files_set: Optional[set] = None) -> bool:
        name = f"det_{dwd_param}_h{int(k):03d}.npy"
        if files_set is not None:
            return name in files_set
        return (self._run_dir(run_id) / name).exists()

    def _get_det_temp_blk(self, run_id: str, dwd_param: str, k: int, enforce_cache: bool = True) -> np.ndarray:
        h = int(k)
        ck_mem = "tmax_blk" if dwd_param == "TMAX_2M" else "tmin_blk"
        mem = self._get_det_mem(run_id, ck_mem, h)
        if mem is not None:
            return mem
        path = self._run_dir(run_id) / f"det_{dwd_param}_h{h:03d}.npy"
        if path.exists():
            arr = base_mod._safe_load_npy(path)
            if arr is not None:
                self._put_det_mem(run_id, ck_mem, h, arr)
                return arr
        lock = self._get_lock(f"eu:det:{run_id}:{dwd_param}:{h}")
        with lock:
            mem = self._get_det_mem(run_id, ck_mem, h)
            if mem is not None:
                return mem
            if path.exists():
                arr = base_mod._safe_load_npy(path)
                if arr is not None:
                    self._put_det_mem(run_id, ck_mem, h, arr)
                    return arr
            grid = self.ensure_grid_cache(run_id=run_id)
            r_enc = urllib.parse.quote(run_id, safe="")
            url = f"{DWD_NWP_BASE}/icon-eu/p/{dwd_param}/r/{r_enc}/s/PT{h:03d}H00M.grib2"
            raw_vals = base_mod.decode_grib_message(base_mod.http_get_bytes(url, timeout=15, retries=2))
            reg = np.where(grid["det_valid"], raw_vals[grid["det_idx"]], np.nan).astype(np.float32)
            conv = np.round(self._convert(ck_mem, reg), 2).astype(np.float32)
            _atomic_save_npy(path, conv)
            self._put_det_mem(run_id, ck_mem, h, conv)
            if enforce_cache:
                self.enforce_cache_limit(keep_run_id=run_id)
            return conv

    def is_det_cached(self, run_id: str, param: str, hour: int, files_set: Optional[set] = None) -> bool:
        if param in base_mod.PREC_INTERVAL_WINDOWS:
            h = int(hour)
            if h <= 0:
                return True
            prev_h = max(0, h - base_mod.PREC_INTERVAL_WINDOWS[param])
            if prev_h == 0:
                return self.is_det_cached(run_id, "tot_prec", h, files_set=files_set)
            return self.is_det_cached(run_id, "tot_prec", h, files_set=files_set) and self.is_det_cached(run_id, "tot_prec", prev_h, files_set=files_set)
        if param in base_mod.SNOW_INTERVAL_WINDOWS:
            h = int(hour)
            if h <= 0:
                return True
            prev_h = max(0, h - base_mod.SNOW_INTERVAL_WINDOWS[param])
            if prev_h == 0:
                return self.is_det_cached(run_id, "snow_prec", h, files_set=files_set)
            return self.is_det_cached(run_id, "snow_prec", h, files_set=files_set) and self.is_det_cached(run_id, "snow_prec", prev_h, files_set=files_set)
        if param == "tmax_blk":
            return self._is_det_temp_blk_cached(run_id, "TMAX_2M", hour, files_set=files_set)
        if param == "tmin_blk":
            return self._is_det_temp_blk_cached(run_id, "TMIN_2M", hour, files_set=files_set)
        if param in ("tmax24h", "tmin24h"):
            if int(hour) <= 0:
                return True
            dwd_p = "TMAX_2M" if param == "tmax24h" else "TMIN_2M"
            return all(self._is_det_temp_blk_cached(run_id, dwd_p, k, files_set=files_set) for k in base_mod._temp24h_sub_hours(hour))
        if param == "sun1h":
            return self._is_det_sun_1h_cached(run_id, hour, files_set=files_set)
        if param in ("sun12h", "sun24h"):
            if int(hour) <= 0:
                return True
            win = 12 if param == "sun12h" else 24
            return all(self._is_det_sun_1h_cached(run_id, sh, files_set=files_set) for sh in base_mod._window_sub_hours(hour, win))
        if param == "gust1h":
            return self._is_det_vmax_1h_cached(run_id, hour, files_set=files_set)
        if param == "gust6h":
            if int(hour) <= 0:
                return True
            return all(self._is_det_vmax_1h_cached(run_id, sh, files_set=files_set) for sh in base_mod._gust6h_sub_hours(hour))
        if param == "gust24h":
            if int(hour) <= 0:
                return True
            return all(self._is_det_vmax_1h_cached(run_id, sh, files_set=files_set) for sh in base_mod._window_sub_hours(hour, 24))
        ck = EU_PARAM_CONFIG[param]["cache_key"]
        name = f"det_{ck}_h{hour:03d}.npy"
        if files_set is not None:
            return name in files_set
        return (self._run_dir(run_id) / name).exists()

    def is_eps_cached(
        self,
        run_id: str,
        param: str,
        hour: int,
        gust_fast: bool = False,
        allow_fast_fallback: bool = True,
        files_set: Optional[set] = None,
    ) -> bool:
        if param == "sun3h":
            return self._is_eps_sun_3h_cached(run_id, hour, files_set=files_set)
        if param == "sun24h":
            if int(hour) <= 0:
                return True
            return all(self._is_eps_sun_3h_cached(run_id, sh, files_set=files_set) for sh in self._sun_3h_sub_hours(hour, 24))
        if not EU_PARAM_CONFIG[param]["eps_supported"]:
            return False
        if param in base_mod.PREC_INTERVAL_WINDOWS:
            h = int(hour)
            if h <= 0:
                return True
            prev_h = max(0, h - base_mod.PREC_INTERVAL_WINDOWS[param])
            if prev_h == 0:
                return self.is_eps_cached(run_id, "tot_prec", h, files_set=files_set)
            return self.is_eps_cached(run_id, "tot_prec", h, files_set=files_set) and self.is_eps_cached(run_id, "tot_prec", prev_h, files_set=files_set)
        if param in base_mod.SNOW_INTERVAL_WINDOWS:
            h = int(hour)
            if h <= 0:
                return True
            prev_h = max(0, h - base_mod.SNOW_INTERVAL_WINDOWS[param])
            if prev_h == 0:
                return self.is_eps_cached(run_id, "snow_prec", h, files_set=files_set)
            return self.is_eps_cached(run_id, "snow_prec", h, files_set=files_set) and self.is_eps_cached(run_id, "snow_prec", prev_h, files_set=files_set)
        if param == "gust24h":
            if int(hour) <= 0:
                return True
            return all(
                self.is_eps_cached(
                    run_id,
                    "gust6h",
                    k,
                    gust_fast=gust_fast,
                    allow_fast_fallback=allow_fast_fallback,
                    files_set=files_set,
                )
                for k in base_mod._gust24h_eps_sub_hours(hour)
            )
        if param == "gust6h":
            if int(hour) <= 0:
                return True
            run_dir = self._run_dir(run_id)
            if base_mod.eps_cache_exists(run_dir, f"eps_VMAX_10M_6H_h{hour:03d}", files_set=files_set):
                return True
            return bool(
                (gust_fast or allow_fast_fallback)
                and base_mod.eps_cache_exists(run_dir, f"eps_VMAX_10M_6H_FAST_h{hour:03d}", files_set=files_set)
            )
        ck = EU_PARAM_CONFIG[param]["cache_key"]
        return base_mod.eps_cache_exists(self._run_dir(run_id), f"eps_{ck}_h{hour:03d}", files_set=files_set)

    def get_det_grid(self, run_id: str, param: str, hour: int, enforce_cache: bool = True) -> np.ndarray:
        if param in base_mod.PREC_INTERVAL_WINDOWS or param in base_mod.SNOW_INTERVAL_WINDOWS:
            base_p = "tot_prec" if param in base_mod.PREC_INTERVAL_WINDOWS else "snow_prec"
            win = base_mod.ACCUM_INTERVAL_WINDOWS[param]
            h = int(hour)
            if h <= 0:
                grid = self.ensure_grid_cache(run_id=run_id)
                return np.where(grid["det_valid"], 0.0, np.nan).astype(np.float32)
            cur = self.get_det_grid(run_id, base_p, h, enforce_cache=enforce_cache)
            prev_h = max(0, h - win)
            if prev_h == 0:
                return np.where(np.isfinite(cur), np.maximum(0.0, cur), np.nan).astype(np.float32)
            prev = self.get_det_grid(run_id, base_p, prev_h, enforce_cache=enforce_cache)
            return np.where(np.isfinite(cur) & np.isfinite(prev), np.maximum(0.0, cur - prev), np.nan).astype(np.float32)
        if param == "tmax_blk":
            return self._get_det_temp_blk(run_id, "TMAX_2M", hour, enforce_cache=enforce_cache)
        if param == "tmin_blk":
            return self._get_det_temp_blk(run_id, "TMIN_2M", hour, enforce_cache=enforce_cache)
        if param in ("tmax24h", "tmin24h"):
            h = int(hour)
            if h <= 0:
                return np.full((EU_NY_DET, EU_NX_DET), np.nan, dtype=np.float32)
            mem = self._get_det_mem(run_id, param, h)
            if mem is not None:
                return mem
            dwd_p = "TMAX_2M" if param == "tmax24h" else "TMIN_2M"
            sub_hours = base_mod._temp24h_sub_hours(h)
            missing = [k for k in sub_hours if not self._is_det_temp_blk_cached(run_id, dwd_p, k)]
            if missing:
                if len(missing) == 1:
                    self._get_det_temp_blk(run_id, dwd_p, missing[0], enforce_cache=False)
                else:
                    with concurrent.futures.ThreadPoolExecutor(
                        max_workers=min(DEFAULT_DOWNLOAD_WORKERS, len(missing))
                    ) as pool:
                        for fut in [pool.submit(self._get_det_temp_blk, run_id, dwd_p, k, False) for k in missing]:
                            fut.result()
                if enforce_cache:
                    self.enforce_cache_limit(keep_run_id=run_id)
            arrs = [self._get_det_temp_blk(run_id, dwd_p, k, enforce_cache=False) for k in sub_hours]
            combined = (np.fmax.reduce(arrs) if param == "tmax24h" else np.fmin.reduce(arrs)).astype(np.float32)
            self._put_det_mem(run_id, param, h, combined)
            return combined
        if param == "sun1h":
            if int(hour) <= 0:
                return np.full((EU_NY_DET, EU_NX_DET), np.nan, dtype=np.float32)
            return self._ensure_det_sun_1h_hours(run_id, [int(hour)], enforce_cache=enforce_cache)[int(hour)]
        if param in ("sun12h", "sun24h"):
            h = int(hour)
            if h <= 0:
                return np.full((EU_NY_DET, EU_NX_DET), np.nan, dtype=np.float32)
            mem = self._get_det_mem(run_id, param, h)
            if mem is not None:
                return mem
            win = 12 if param == "sun12h" else 24
            sub_hours = base_mod._window_sub_hours(h, win)
            sun_map = self._ensure_det_sun_1h_hours(run_id, sub_hours, enforce_cache=enforce_cache)
            stack = np.stack([sun_map[sh] for sh in sub_hours], axis=0)
            total = np.sum(stack, axis=0)
            max_h = np.float32(min(win, h))
            total = np.where(np.isfinite(total), np.clip(total, 0.0, max_h), np.nan).astype(np.float32)
            total = np.round(total, 1).astype(np.float32)
            self._put_det_mem(run_id, param, h, total)
            return total
        if param == "gust1h":
            return self._get_det_vmax_1h(run_id, hour, enforce_cache=enforce_cache)
        if param in ("gust6h", "gust24h"):
            if int(hour) <= 0:
                return np.full((EU_NY_DET, EU_NX_DET), np.nan, dtype=np.float32)
            mem = self._get_det_mem(run_id, param, hour)
            if mem is not None:
                return mem
            sub_hours = base_mod._gust6h_sub_hours(hour) if param == "gust6h" else base_mod._window_sub_hours(hour, 24)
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
            self._put_det_mem(run_id, param, hour, combined)
            return combined

        mem = self._get_det_mem(run_id, param, hour)
        if mem is not None:
            return mem

        ck = EU_PARAM_CONFIG[param]["cache_key"]
        path = self._run_dir(run_id) / f"det_{ck}_h{hour:03d}.npy"
        if path.exists():
            arr = base_mod._safe_load_npy(path)
            if arr is not None:
                self._put_det_mem(run_id, param, hour, arr)
                return arr

        lock = self._get_lock(f"eu:det:{run_id}:{param}:{hour}")
        with lock:
            mem = self._get_det_mem(run_id, param, hour)
            if mem is not None:
                return mem
            if path.exists():
                arr = base_mod._safe_load_npy(path)
                if arr is not None:
                    self._put_det_mem(run_id, param, hour, arr)
                    return arr
            grid = self.ensure_grid_cache(run_id=run_id)

            if param in ("tot_prec", "snow_prec") and hour == 0:
                zeros = np.where(grid["det_valid"], 0.0, np.nan).astype(np.float32)
                _atomic_save_npy(path, zeros)
                self._put_det_mem(run_id, param, hour, zeros)
                return zeros

            r_enc = urllib.parse.quote(run_id, safe="")
            if param == "snow_prec":
                u_gsp = f"{DWD_NWP_BASE}/icon-eu/p/SNOW_GSP/r/{r_enc}/s/PT{hour:03d}H00M.grib2"
                u_con = f"{DWD_NWP_BASE}/icon-eu/p/SNOW_CON/r/{r_enc}/s/PT{hour:03d}H00M.grib2"
                v_gsp = base_mod.decode_grib_message_indexed(base_mod.http_get_bytes(u_gsp, 15, 2), grid["det_idx"], grid["det_valid"])
                v_con = base_mod.decode_grib_message_indexed(base_mod.http_get_bytes(u_con, 15, 2), grid["det_idx"], grid["det_valid"])
                fin_g = np.isfinite(v_gsp)
                fin_c = np.isfinite(v_con)
                reg = np.where(
                    fin_g | fin_c,
                    np.nan_to_num(v_gsp, nan=0.0) + np.nan_to_num(v_con, nan=0.0),
                    np.nan,
                ).astype(np.float32)
            else:
                url = f"{DWD_NWP_BASE}/icon-eu/p/{ck}/r/{r_enc}/s/PT{hour:03d}H00M.grib2"
                try:
                    reg = base_mod.decode_grib_message_indexed(base_mod.http_get_bytes(url, timeout=15, retries=2), grid["det_idx"], grid["det_valid"])
                except urllib.error.HTTPError as exc:
                    if param == "pmsl" and hour == 0 and exc.code == 404:
                        u_ps = f"{DWD_NWP_BASE}/icon-eu/p/PS/r/{r_enc}/s/PT000H00M.grib2"
                        u_t2 = f"{DWD_NWP_BASE}/icon-eu/p/T_2M/r/{r_enc}/s/PT000H00M.grib2"
                        ps_reg = base_mod.decode_grib_message_indexed(base_mod.http_get_bytes(u_ps, timeout=15, retries=2), grid["det_idx"], grid["det_valid"])
                        t2_reg = base_mod.decode_grib_message_indexed(base_mod.http_get_bytes(u_t2, timeout=15, retries=2), grid["det_idx"], grid["det_valid"])
                        h_pos = np.maximum(np.float32(0.0), np.where(np.isfinite(grid["hsurf_grid"]), grid["hsurf_grid"], np.float32(0.0)))
                        pmsl_hpa = (ps_reg / np.float32(100.0)) * np.exp(
                            np.float32(9.80665) * h_pos / (np.float32(287.05) * np.maximum(np.float32(200.0), t2_reg + np.float32(0.00325) * h_pos))
                        )
                        conv = np.round(pmsl_hpa, 1).astype(np.float32)
                        _atomic_save_npy(path, conv)
                        self._put_det_mem(run_id, param, hour, conv)
                        if enforce_cache:
                            self.enforce_cache_limit(keep_run_id=run_id)
                        return conv
                    raise

            conv_raw = self._convert(param, reg, hsurf_grid=grid["hsurf_grid"])
            decs = 1 if param in ("clct", "snowlmt", "hzerocl", "pmsl") else 2
            conv = np.round(conv_raw, decs).astype(np.float32)
            _atomic_save_npy(path, conv)
            self._put_det_mem(run_id, param, hour, conv)
            if enforce_cache:
                self.enforce_cache_limit(keep_run_id=run_id)
            return conv

    def get_eps_grid(
        self,
        run_id: str,
        param: str,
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
        if param == "sun3h":
            if int(hour) <= 0:
                return np.full((EU_EPS_MEMBERS, EU_NY_EPS, EU_NX_EPS), np.nan, dtype=np.float32)
            return self._ensure_eps_sun_3h_hours(
                run_id,
                [int(hour)],
                workers=workers,
                cancel_event=cancel_event,
                progress_cb=progress_cb,
                enforce_cache=enforce_cache,
            )[int(hour)]
        if param == "sun24h":
            h = int(hour)
            if h <= 0:
                return np.full((EU_EPS_MEMBERS, EU_NY_EPS, EU_NX_EPS), np.nan, dtype=np.float32)
            mem = self._get_eps_raw_mem(run_id, param, h)
            if mem is not None:
                return mem
            sub_hours = self._sun_3h_sub_hours(h, 24)
            sun_map = self._ensure_eps_sun_3h_hours(
                run_id,
                sub_hours,
                workers=workers,
                cancel_event=cancel_event,
                progress_cb=progress_cb,
                enforce_cache=enforce_cache,
            )
            stack = np.stack([sun_map[sh] for sh in sub_hours], axis=0)
            total = np.sum(stack, axis=0)
            max_h = np.float32(min(24, h))
            total = np.where(np.isfinite(total), np.clip(total, 0.0, max_h), np.nan).astype(np.float32)
            total = np.round(total, 1).astype(np.float32)
            self._put_eps_raw_mem(run_id, param, h, total)
            return total
        if not EU_PARAM_CONFIG[param]["eps_supported"]:
            raise ValueError(
                f"{EU_PARAM_CONFIG[param]['label']} ist im ICON-EU-EPS nicht verfügbar (nur Hauptlauf)."
            )
        if param in base_mod.PREC_INTERVAL_WINDOWS or param in base_mod.SNOW_INTERVAL_WINDOWS:
            base_p = "tot_prec" if param in base_mod.PREC_INTERVAL_WINDOWS else "snow_prec"
            win = base_mod.ACCUM_INTERVAL_WINDOWS[param]
            h = int(hour)
            if h <= 0:
                grid = self.ensure_grid_cache(run_id=run_id)
                z = np.where(grid["eps_valid"], 0.0, np.nan).astype(np.float32)
                return np.broadcast_to(z, (EU_EPS_MEMBERS, EU_NY_EPS, EU_NX_EPS)).copy()
            cur = self.get_eps_grid(
                run_id, base_p, h,
                workers=workers, cancel_event=cancel_event, progress_cb=progress_cb,
                pool=pool, submit_lock=submit_lock, enforce_cache=enforce_cache,
            )
            prev_h = max(0, h - win)
            if prev_h == 0:
                return np.where(np.isfinite(cur), np.maximum(0.0, cur), np.nan).astype(np.float32)
            prev = self.get_eps_grid(
                run_id, base_p, prev_h,
                workers=workers, cancel_event=cancel_event, progress_cb=progress_cb,
                pool=pool, submit_lock=submit_lock, enforce_cache=enforce_cache,
            )
            return np.where(np.isfinite(cur) & np.isfinite(prev), np.maximum(0.0, cur - prev), np.nan).astype(np.float32)
        if param == "gust24h":
            h = int(hour)
            if h <= 0:
                return np.full((EU_EPS_MEMBERS, EU_NY_EPS, EU_NX_EPS), np.nan, dtype=np.float32)
            sub_hours = base_mod._gust24h_eps_sub_hours(h)
            use_fast = bool(
                gust_fast and not all(self.is_eps_cached(run_id, "gust6h", k, gust_fast=False, allow_fast_fallback=False) for k in sub_hours)
            )
            cache_p = "gust24h_fast" if use_fast else "gust24h"
            mem = self._get_eps_raw_mem(run_id, cache_p, h)
            if mem is not None:
                return mem
            arrs = [
                self.get_eps_grid(
                    run_id,
                    "gust6h",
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
            self._put_eps_raw_mem(run_id, cache_p, h, combined)
            return combined
        if param == "gust6h" and int(hour) <= 0:
            return np.full((EU_EPS_MEMBERS, EU_NY_EPS, EU_NX_EPS), np.nan, dtype=np.float32)

        use_fast_gust = bool(param == "gust6h" and gust_fast)
        ck = EU_PARAM_CONFIG[param]["cache_key"]
        run_dir = self._run_dir(run_id)
        if param == "gust6h":
            # Exakt gecachter 6h-Stack hat immer Vorrang (kein unnötiger Download)
            exact_mem = self._get_eps_raw_mem(run_id, param, hour)
            if exact_mem is not None:
                return exact_mem
            exact_cached = base_mod.load_eps_stack(run_dir, f"eps_{ck}_h{hour:03d}")
            if exact_cached is not None:
                self._put_eps_raw_mem(run_id, param, hour, exact_cached)
                return exact_cached
            # Automatischer Fallback auf bereits gecachten 2h-Schnellmodus (z. B. aus Cloud-Cache)
            if not use_fast_gust and allow_fast_fallback:
                fast_mem = self._get_eps_raw_mem(run_id, "gust6h_fast", hour)
                if fast_mem is not None:
                    return fast_mem
                fast_cached = base_mod.load_eps_stack(run_dir, f"eps_VMAX_10M_6H_FAST_h{hour:03d}")
                if fast_cached is not None:
                    self._put_eps_raw_mem(run_id, "gust6h_fast", hour, fast_cached)
                    return fast_cached

        cache_param = "gust6h_fast" if use_fast_gust else param
        cache_ck = "VMAX_10M_6H_FAST" if use_fast_gust else ck
        mem = self._get_eps_raw_mem(run_id, cache_param, hour)
        if mem is not None:
            return mem
        stem = f"eps_{cache_ck}_h{hour:03d}"
        cached = base_mod.load_eps_stack(run_dir, stem)
        if cached is not None:
            self._put_eps_raw_mem(run_id, cache_param, hour, cached)
            return cached

        lock = self._get_lock(f"eu:eps:{run_id}:{cache_param}:{hour}")
        base_mod._acquire_lock_cancellable(lock, cancel_event)
        try:
            if use_fast_gust:
                exact_mem = self._get_eps_raw_mem(run_id, param, hour)
                if exact_mem is not None:
                    return exact_mem
                exact_cached = base_mod.load_eps_stack(run_dir, f"eps_{ck}_h{hour:03d}")
                if exact_cached is not None:
                    self._put_eps_raw_mem(run_id, param, hour, exact_cached)
                    return exact_cached
            mem = self._get_eps_raw_mem(run_id, cache_param, hour)
            if mem is not None:
                return mem
            cached = base_mod.load_eps_stack(run_dir, stem)
            if cached is not None:
                self._put_eps_raw_mem(run_id, cache_param, hour, cached)
                return cached
            grid = self.ensure_grid_cache(run_id=run_id)

            if param in ("tot_prec", "snow_prec") and hour == 0:
                zeros = np.broadcast_to(
                    np.where(grid["eps_valid"], 0.0, np.nan).astype(np.float32),
                    (EU_EPS_MEMBERS, EU_NY_EPS, EU_NX_EPS),
                ).copy()
                base_mod.save_eps_stack(run_dir, stem, zeros)
                self._put_eps_raw_mem(run_id, param, hour, zeros)
                return zeros

            r_enc = urllib.parse.quote(run_id, safe="")
            eps_idx = grid["eps_idx"]
            eps_valid = grid["eps_valid"]
            stack = np.full((EU_EPS_MEMBERS, EU_NY_EPS, EU_NX_EPS), np.nan, dtype=np.float32)
            t0 = time.time()
            default_w = EPS_GUST_DOWNLOAD_WORKERS if param == "gust6h" else DEFAULT_DOWNLOAD_WORKERS
            eff_workers = max(1, min(40, int(default_w if workers is None else workers)))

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
                if param == "gust6h":
                    sub_hours = base_mod._gust6h_sub_hours(hour, fast=use_fast_gust)
                    # Fast-Path: 3 bzw. 6 Multi-Member-.grib2.bz2-Dateien statt 120 bzw. 240 Einzel-Requests
                    classic_map = base_mod.fetch_dwd_classic_eps_steps_batch(
                        "icon-eu-eps",
                        run_id,
                        "VMAX_10M",
                        sub_hours,
                        eps_idx,
                        eps_valid,
                        expected_members=EU_EPS_MEMBERS,
                        cancel_event=cancel_event,
                        pool=use_pool,
                        progress_cb=progress_cb,
                    )
                    if classic_map is not None:
                        used_classic = True
                        stack = np.fmax.reduce([classic_map[sh] for sh in sub_hours]).astype(np.float32)
                        np.maximum(stack, 0.0, out=stack)
                        stack *= np.float32(3.6)
                        np.round(stack, 1, out=stack)
                        stack[:, ~eps_valid] = np.nan
                    else:
                        jobs = [(m, sh) for sh in sub_hours for m in range(1, EU_EPS_MEMBERS + 1)]
                        total_jobs = len(jobs)
                        done_jobs = 0

                        def fetch_gust_part(m: int, sh: int) -> Tuple[int, np.ndarray]:
                            if cancel_event is not None and cancel_event.is_set():
                                raise InterruptedError("Preload abgebrochen")
                            url = f"{DWD_NWP_BASE}/icon-eu-eps/p/VMAX_10M/r/{r_enc}/e/{m:02d}/s/PT{sh:03d}H00M.grib2"
                            reg_ms = base_mod.decode_grib_message_indexed(
                                base_mod.http_get_bytes(url, timeout=20, retries=3, cancel_event=cancel_event),
                                eps_idx,
                                eps_valid,
                            )
                            return m - 1, reg_ms

                        futs = _submit_all(fetch_gust_part, jobs)
                        for fut in base_mod._iter_completed_cancellable(futs, cancel_event):
                            idx, arr = fut.result()
                            np.fmax(stack[idx], arr, out=stack[idx])
                            done_jobs += 1
                            if progress_cb is not None and (done_jobs % 15 == 0 or done_jobs == total_jobs):
                                progress_cb(done_jobs, total_jobs)
                        np.maximum(stack, 0.0, out=stack)
                        stack *= np.float32(3.6)
                        np.round(stack, 1, out=stack)
                        stack[:, ~eps_valid] = np.nan
                elif param == "snow_prec":
                    fg_u = use_pool.submit(base_mod.resolve_dwd_classic_eps_urls, "icon-eu-eps", run_id, "SNOW_GSP", cancel_event, hour)
                    fc_u = use_pool.submit(base_mod.resolve_dwd_classic_eps_urls, "icon-eu-eps", run_id, "SNOW_CON", cancel_event, hour)
                    gsp_urls, con_urls = fg_u.result(), fc_u.result()
                    classic_snow_ok = False
                    if hour in gsp_urls and hour in con_urls:
                        f_gsp = use_pool.submit(
                            base_mod.fetch_dwd_classic_eps_step,
                            "icon-eu-eps", run_id, "SNOW_GSP", hour, eps_idx, eps_valid, EU_EPS_MEMBERS, 0, cancel_event, False,
                            str(self.grid_cache_path), "eps_idx", "eps_valid",
                        )
                        f_con = use_pool.submit(
                            base_mod.fetch_dwd_classic_eps_step,
                            "icon-eu-eps", run_id, "SNOW_CON", hour, eps_idx, eps_valid, EU_EPS_MEMBERS, 0, cancel_event, False,
                            str(self.grid_cache_path), "eps_idx", "eps_valid",
                        )
                        futs = [f_gsp, f_con]
                        _ = [fut.result() for fut in base_mod._iter_completed_cancellable(futs, cancel_event)]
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
                            stack = np.round(self._convert(param, comb), 2).astype(np.float32)
                            stack[:, ~eps_valid] = np.nan
                            classic_snow_ok = True
                            used_classic = True
                    if not classic_snow_ok:
                        parts: Dict[Tuple[int, str], np.ndarray] = {}
                        snow_jobs = [
                            (m, sp)
                            for m in range(1, EU_EPS_MEMBERS + 1)
                            for sp in ("SNOW_GSP", "SNOW_CON")
                        ]

                        def fetch_snow_part(m: int, sp: str) -> Tuple[int, str, np.ndarray]:
                            if cancel_event is not None and cancel_event.is_set():
                                raise InterruptedError("Preload abgebrochen")
                            url = f"{DWD_NWP_BASE}/icon-eu-eps/p/{sp}/r/{r_enc}/e/{m:02d}/s/PT{hour:03d}H00M.grib2"
                            reg_part = base_mod.decode_grib_message_indexed(
                                base_mod.http_get_bytes(url, timeout=20, retries=3, cancel_event=cancel_event),
                                eps_idx,
                                eps_valid,
                            )
                            return m, sp, reg_part

                        futs = _submit_all(fetch_snow_part, snow_jobs)
                        for fut in base_mod._iter_completed_cancellable(futs, cancel_event):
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
                                stack[m - 1] = np.round(self._convert(param, comb), 2).astype(np.float32)
                                stack[m - 1, ~eps_valid] = np.nan
                else:
                    # Fast-Path: alle 40 Member aus 1 .grib2.bz2-Datei (40x weniger HTTP-Requests)
                    classic_raw = base_mod.fetch_dwd_classic_eps_step(
                        "icon-eu-eps",
                        run_id,
                        ck,
                        hour,
                        eps_idx,
                        eps_valid,
                        expected_members=EU_EPS_MEMBERS,
                        cancel_event=cancel_event,
                        split_across_workers=own_pool,
                    )
                    if classic_raw is not None:
                        used_classic = True
                        stack = np.round(self._convert(param, classic_raw), 2).astype(np.float32)
                        stack[:, ~eps_valid] = np.nan
                    else:
                        def fetch_member(m: int) -> Tuple[int, np.ndarray]:
                            if cancel_event is not None and cancel_event.is_set():
                                raise InterruptedError("Preload abgebrochen")
                            url = f"{DWD_NWP_BASE}/icon-eu-eps/p/{ck}/r/{r_enc}/e/{m:02d}/s/PT{hour:03d}H00M.grib2"
                            raw_vals = base_mod.decode_grib_message(
                                base_mod.http_get_bytes(url, timeout=20, retries=3, cancel_event=cancel_event)
                            )
                            reg = np.where(eps_valid, raw_vals[eps_idx], np.nan).astype(np.float32)
                            return m - 1, np.round(self._convert(param, reg), 2).astype(np.float32)

                        futs = _submit_all(fetch_member, [(m,) for m in range(1, EU_EPS_MEMBERS + 1)])
                        for fut in base_mod._iter_completed_cancellable(futs, cancel_event):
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
                    base_mod._shutdown_pool(use_pool, cancel_event, cancelled)

            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("Preload abgebrochen")
            base_mod.save_eps_stack(run_dir, stem, stack)
            summary = base_mod.compute_and_save_eps_summary(run_dir, f"{cache_param}_h{hour:03d}", stack)
            self._put_eps_summary_mem((run_id, param, int(hour), use_fast_gust), summary)
            self._put_eps_raw_mem(run_id, cache_param, hour, stack)
            if enforce_cache:
                self.enforce_cache_limit(keep_run_id=run_id)
            mode_note = " [2h-Schnellmodus]" if use_fast_gust else ""
            src_note = " [Multi-Member]" if used_classic else ""
            print(
                f"[ICON-EU-EPS] {ck}{mode_note}{src_note} +{hour:03d}h (40 Member) geladen in {time.time() - t0:.1f} s",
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
        gust_fast: bool = False,
    ) -> Tuple[np.ndarray, Dict[str, Any], Optional[float], Optional[List[Tuple[float, float, int, int, int, int]]]]:
        if param not in EU_PARAM_CONFIG:
            raise ValueError(f"Unbekannter Parameter: {param}")
        if mode not in base_mod.VALID_MODES:
            raise ValueError(f"Unbekannter Modus: {mode}")
        cfg = EU_PARAM_CONFIG[param]
        if mode != "det" and not cfg["eps_supported"]:
            raise ValueError(f"{cfg['label']} ist im ICON-EU-EPS nicht verfügbar (nur Hauptlauf).")

        thr = cfg["default_threshold"] if threshold is None else float(threshold)
        op_norm = "le" if op == "le" else "ge"
        gust_fast_used = bool(
            gust_fast
            and param in ("gust6h", "gust24h")
            and mode != "det"
            and int(hour) > 0
            and not self.is_eps_cached(run_id, param, hour, gust_fast=False, allow_fast_fallback=False)
        )

        if mode == "det":
            field = self.get_det_grid(run_id, param, hour)
        elif mode == "eps_prob":
            eps = self.get_eps_grid(run_id, param, hour, gust_fast=gust_fast)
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
        fx0, fy0, fx1, fy1, is_full = eu_parse_bbox_fractions(bbox)
        rw, rh = eu_compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if is_full else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        use_fast = bool(
            param in ("gust6h", "gust24h")
            and mode != "det"
            and int(hour) > 0
            and not self.is_eps_cached(run_id, param, hour, gust_fast=False, allow_fast_fallback=False)
            and (gust_fast or self.is_eps_cached(run_id, param, hour, gust_fast=True, allow_fast_fallback=True))
        ) if param in EU_PARAM_CONFIG else False
        thr_key = round(float(threshold), 3) if (mode == "eps_prob" and threshold is not None) else None
        op_key = ("le" if op == "le" else "ge") if mode == "eps_prob" else ""
        okey = (
            run_id, "base", param, int(hour), mode, thr_key, op_key,
            round(float(vmin), 3) if vmin is not None else None,
            round(float(vmax), 3) if vmax is not None else None,
            round(float(cutoff), 3) if cutoff is not None else None,
            palette or "default",
            round(float(step), 3) if step is not None else None,
            use_fast, bbox_key, rw, rh,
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
        if bins is not None:
            clamp_low = legend.get("palette", "default") != "prec_meteo" and mode != "eps_prob" and param not in ("gust6h", "gust24h", "sun12h", "sun24h")
            field_hi = base_mod.resample_field_bbox(field, fx0, fy0, fx1, fy1, rw, rh)
            rgba_hi = base_mod.apply_discrete_bins_rgba(field_hi, bins, cutoff=eff_cutoff, clamp_low=clamp_low)
        else:
            rgba = base_mod.apply_colormap_rgba(field, legend["stops"], cutoff=eff_cutoff)
            img_tmp = base_mod.resample_rgba_bbox(rgba, fx0, fy0, fx1, fy1, rw, rh)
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

        # SNOWLMT: Missing values innerhalb der Domain = "Schnee bis zum Boden" (<= HSURF)
        if param == "snowlmt" and mode == "det":
            show_ground = eff_cutoff is None or eff_cutoff <= 0.0
            if show_ground:
                grid = self.ensure_grid_cache(run_id=run_id)
                ground_mask = (grid["det_valid"] & (~np.isfinite(field))).astype(np.float32)
                if np.any(ground_mask > 0.5):
                    ground_hi = base_mod.resample_field_bbox(ground_mask, fx0, fy0, fx1, fy1, rw, rh)
                    rgba_hi[ground_hi > 0.5] = base_mod.SNOWLMT_GROUND_RGBA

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
        if param not in ("t2m", "tmax24h", "tmin24h", "tot_prec", "prec3h", "prec6h", "prec12h", "prec24h", "prec48h", "snowlmt", "hzerocl", "gust6h", "gust24h", "pmsl", "sun12h", "sun24h") or mode in ("eps_prob", "eps_spread"):
            return base_mod._EMPTY_PNG_1X1

        sc = max(0.5, min(2.5, float(scale)))
        fx0, fy0, fx1, fy1, is_full = eu_parse_bbox_fractions(bbox)
        rw, rh = eu_compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if is_full else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        use_fast = bool(
            param in ("gust6h", "gust24h")
            and mode != "det"
            and int(hour) > 0
            and not self.is_eps_cached(run_id, param, hour, gust_fast=False, allow_fast_fallback=False)
            and (gust_fast or self.is_eps_cached(run_id, param, hour, gust_fast=True, allow_fast_fallback=True))
        ) if param in EU_PARAM_CONFIG else False
        ckey = (run_id, param, int(hour), mode, use_fast, bbox_key, rw, rh, round(sc, 2))
        with self._mem_lock:
            hit = self._contour_png_cache.get(ckey)
            if hit is not None:
                self._contour_png_cache.move_to_end(ckey)
                return hit

        field, _legend, _cutoff, _bins = self.compute_layer(run_id, param, hour, mode, gust_fast=gust_fast)
        sigma = 1.4 if mode == "det" else 1.0
        png_out = base_mod.render_scalar_contours_from_field(self._mpl_lock, field, param, fx0, fy0, fx1, fy1, rw, rh, sigma=sigma, scale=sc)
        with self._mem_lock:
            self._contour_png_cache[ckey] = png_out
            self._contour_png_cache.move_to_end(ckey)
            while len(self._contour_png_cache) > 128:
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
        if param not in EU_PARAM_CONFIG:
            raise ValueError(f"Unbekannter Parameter: {param}")
        if mode not in base_mod.VALID_MODES:
            raise ValueError(f"Unbekannter Modus: {mode}")
        cfg = EU_PARAM_CONFIG[param]
        if mode != "det" and not cfg["eps_supported"]:
            raise ValueError(f"{cfg['label']} ist im ICON-EU-EPS nicht verfügbar (nur Hauptlauf).")
        ref_hour, delta_h = base_mod.compute_ref_hour(run_id, ref_run_id, hour, 120)
        if ref_hour is None or (param in ("gust6h", "gust24h", "sun12h", "sun24h") and ref_hour <= 0):
            raise ValueError(
                f"Zielzeitpunkt +{hour}h liegt im Vergleichslauf {base_mod.format_run_short(ref_run_id)} außerhalb des 0–120h-Horizonts."
            )
        if mode != "det" and (ref_hour % 6 != 0):
            raise ValueError(
                f"Zielzeitpunkt +{hour}h entspricht +{ref_hour}h im Vergleichslauf (ICON-EU-EPS liegt nur in 6h-Schritten vor)."
            )
        thr = cfg["default_threshold"] if threshold is None else float(threshold)
        op_norm = "le" if op == "le" else "ge"
        align_b = delta_h if (delta_h > 0 and param in ("tot_prec", "snow_prec") and delta_h <= ref_hour and (mode == "det" or delta_h % 6 == 0)) else 0
        align_a = (-delta_h) if (delta_h < 0 and param in ("tot_prec", "snow_prec") and (-delta_h) <= hour and (mode == "det" or (-delta_h) % 6 == 0)) else 0
        field_a = self._get_aligned_field(run_id, param, hour, mode, thr, op_norm, gust_fast=gust_fast, align_start_h=align_a)
        field_b = self._get_aligned_field(ref_run_id, param, ref_hour, mode, thr, op_norm, gust_fast=gust_fast, align_start_h=align_b)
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
        fx0, fy0, fx1, fy1, is_full = eu_parse_bbox_fractions(bbox)
        rw, rh = eu_compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if is_full else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        thr_key = round(float(threshold), 3) if (mode == "eps_prob" and threshold is not None) else None
        op_key = ("le" if op == "le" else "ge") if mode == "eps_prob" else ""
        okey = (
            run_id, "diff", ref_run_id, param, int(hour), mode, thr_key, op_key,
            round(float(vmin), 3) if vmin is not None else None,
            round(float(vmax), 3) if vmax is not None else None,
            round(float(cutoff), 3) if cutoff is not None else None,
            palette or "default",
            bool(gust_fast and param in ("gust6h", "gust24h") and mode != "det"),
            bbox_key, rw, rh,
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
        fx0, fy0, fx1, fy1, is_full = eu_parse_bbox_fractions(bbox)
        rw, rh = eu_compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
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
                self._contour_png_cache[ckey] = base_mod._EMPTY_PNG_1X1
                self._contour_png_cache.move_to_end(ckey)
                while len(self._contour_png_cache) > 128:
                    self._contour_png_cache.popitem(last=False)
            return base_mod._EMPTY_PNG_1X1

        sigma = 1.4 if mode == "det" else 1.0
        if bool(valid.all()):
            sm = gaussian_filter(diff_f, sigma=sigma)
        else:
            w = gaussian_filter(valid.astype(np.float32), sigma=sigma)
            filled = np.where(valid, diff_f, 0.0).astype(np.float32)
            sm = np.where(w > 0.5, gaussian_filter(filled, sigma=sigma) / np.maximum(w, 1e-6), np.nan)
        fmin, fmax = float(np.nanmin(sm)), float(np.nanmax(sm))
        neg_lv, pos_lv = base_mod.diff_contour_levels(param, mode, float(legend["vmax"]))
        act_neg = [lv for lv in neg_lv if fmin < lv < fmax]
        act_pos = [lv for lv in pos_lv if fmin < lv < fmax]
        if not act_neg and not act_pos:
            with self._mem_lock:
                self._contour_png_cache[ckey] = base_mod._EMPTY_PNG_1X1
                self._contour_png_cache.move_to_end(ckey)
                while len(self._contour_png_cache) > 128:
                    self._contour_png_cache.popitem(last=False)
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
            canvas.draw()
            rgba_out = np.asarray(canvas.buffer_rgba()).copy()
        png_out = base_mod._encode_rgba_bytes_png(rgba_out)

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
        if param not in EU_PARAM_CONFIG:
            raise ValueError(f"Unbekannter Parameter: {param}")
        if mode not in base_mod.VALID_MODES:
            raise ValueError(f"Unbekannter Modus: {mode}")
        cfg = EU_PARAM_CONFIG[param]
        if mode != "det" and not cfg["eps_supported"]:
            raise ValueError(f"{cfg['label']} ist im ICON-EU-EPS nicht verfügbar (nur Hauptlauf).")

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
            rh, _dh = base_mod.compute_ref_hour(run_id, rid, hour, 120)
            if rh is None or (param in ("gust6h", "gust24h", "sun12h", "sun24h") and rh <= 0):
                skipped_runs.append(rid)
                continue
            if mode == "det" and (rh % 3 != 0):
                skipped_runs.append(rid)
                continue
            if mode != "det" and (rh % 6 != 0):
                skipped_runs.append(rid)
                continue
            valid_entries.append((rid, rh, base_mod.parse_run_dt(rid)))

        if not valid_entries:
            raise ValueError(f"Keiner der gewählten ICON-EU-Läufe deckt den Zielzeitpunkt +{hour}h im gewählten Modus ab.")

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
                if 0 < cand <= rh and (mode == "det" or cand % 6 == 0) and (cand % 3 == 0):
                    align_h = cand
                    aligned_any = True
            f = self._get_aligned_field(
                rid, param, rh, mode, thr, op_norm, gust_fast=gust_fast, align_start_h=align_h
            )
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
        gust_fast: bool = False,
    ) -> Tuple[bytes, Dict[str, Any]]:
        fx0, fy0, fx1, fy1, is_full = eu_parse_bbox_fractions(bbox)
        rw, rh = eu_compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if is_full else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        runs_key = tuple(dict.fromkeys([run_id] + [str(r).strip() for r in ref_run_ids if str(r or "").strip()][:4]))
        thr_key = round(float(threshold), 3) if (mode == "eps_prob" and threshold is not None) else None
        op_key = ("le" if op == "le" else "ge") if mode == "eps_prob" else ""
        okey = (
            run_id, "mean", runs_key, param, int(hour), mode, thr_key, op_key,
            round(float(vmin), 3) if vmin is not None else None,
            round(float(vmax), 3) if vmax is not None else None,
            round(float(cutoff), 3) if cutoff is not None else None,
            palette or "default",
            round(float(step), 3) if step is not None else None,
            bool(gust_fast and param in ("gust6h", "gust24h") and mode != "det"),
            bbox_key, rw, rh,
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
        if bins is not None:
            clamp_low = legend.get("palette", "default") != "prec_meteo" and mode != "eps_prob" and param not in ("gust6h", "gust24h", "sun12h", "sun24h")
            field_hi = base_mod.resample_field_bbox(field, fx0, fy0, fx1, fy1, rw, rh)
            rgba_hi = base_mod.apply_discrete_bins_rgba(field_hi, bins, cutoff=eff_cutoff, clamp_low=clamp_low)
        else:
            rgba = base_mod.apply_colormap_rgba(field, legend["stops"], cutoff=eff_cutoff)
            img_tmp = base_mod.resample_rgba_bbox(rgba, fx0, fy0, fx1, fy1, rw, rh)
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
                ground_mask = (grid["det_valid"] & (~np.isfinite(field))).astype(np.float32)
                if np.any(ground_mask > 0.5):
                    ground_hi = base_mod.resample_field_bbox(ground_mask, fx0, fy0, fx1, fy1, rw, rh)
                    rgba_hi[ground_hi > 0.5] = base_mod.SNOWLMT_GROUND_RGBA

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
        if param not in ("t2m", "tmax24h", "tmin24h", "tot_prec", "prec3h", "prec6h", "prec12h", "prec24h", "prec48h", "snowlmt", "hzerocl", "gust6h", "gust24h", "pmsl", "sun12h", "sun24h") or mode in ("eps_prob", "eps_spread"):
            return base_mod._EMPTY_PNG_1X1
        sc = max(0.5, min(2.5, float(scale)))
        fx0, fy0, fx1, fy1, is_full = eu_parse_bbox_fractions(bbox)
        rw, rh = eu_compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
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
        sigma = 1.4 if mode == "det" else 1.0
        png_out = base_mod.render_scalar_contours_from_field(self._mpl_lock, field, param, fx0, fy0, fx1, fy1, rw, rh, sigma=sigma, scale=sc)
        with self._mem_lock:
            self._contour_png_cache[ckey] = png_out
            self._contour_png_cache.move_to_end(ckey)
            while len(self._contour_png_cache) > 32:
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

    def _get_aligned_eps_stack(self, run_id: str, param: str, hour: int, gust_fast: bool = False, align_start_h: int = 0) -> np.ndarray:
        if align_start_h > 0 and param in ("tot_prec", "snow_prec"):
            cur = self.get_eps_grid(run_id, param, hour)
            if hour == align_start_h:
                return np.where(np.isfinite(cur), 0.0, np.nan).astype(np.float32)
            base = self.get_eps_grid(run_id, param, align_start_h)
            return np.where(np.isfinite(cur) & np.isfinite(base), np.maximum(0.0, cur - base), np.nan).astype(np.float32)
        return self.get_eps_grid(run_id, param, hour, gust_fast=gust_fast)

    def get_merged_eps_stack(
        self,
        run_id: str,
        merge_run_ids: Sequence[str],
        param: str,
        hour: int,
        gust_fast: bool = False,
    ) -> Tuple[np.ndarray, Dict[str, Any]]:
        all_runs, common_start_dt, ov_min_h, ov_max_h = base_mod.compute_merge_overlap(
            run_id, merge_run_ids, lambda _r: 120
        )
        if ov_max_h < ov_min_h:
            raise ValueError("Die gewählten ICON-EU-Läufe haben keinen gemeinsamen Überlappungszeitraum.")
        if int(hour) < ov_min_h or int(hour) > ov_max_h:
            raise ValueError(f"Zielzeitpunkt +{hour}h liegt außerhalb des gemeinsamen Zeitfensters (+{ov_min_h}..+{ov_max_h}h).")
        need_align = param in ("tot_prec", "snow_prec") and len(all_runs) > 1
        newest_rid = max(all_runs, key=lambda r: base_mod.parse_run_dt(r))
        aligned_any = False
        stacks: List[np.ndarray] = []
        for rid in all_runs:
            rh, _dh = base_mod.compute_ref_hour(run_id, rid, hour, 120)
            if rh is None or rh % 6 != 0 or (param in ("gust6h", "gust24h", "sun12h", "sun24h") and rh <= 0):
                raise ValueError(f"Zielzeitpunkt +{hour}h ist im ICON-EU-EPS Lauf {base_mod.format_run_short(rid)} nicht verfügbar (6h-Raster).")
            align_h = 0
            if need_align:
                cand = int(round((common_start_dt - base_mod.parse_run_dt(rid)).total_seconds() / 3600.0))
                if 0 < cand <= rh and cand % 6 == 0:
                    align_h = cand
                    aligned_any = True
            stacks.append(self._get_aligned_eps_stack(rid, param, rh, gust_fast=gust_fast, align_start_h=align_h))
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
        gust_fast: bool = False,
    ) -> Tuple[np.ndarray, Dict[str, Any], Optional[float], Optional[List[Tuple[float, float, int, int, int, int]]]]:
        if param not in EU_PARAM_CONFIG:
            raise ValueError(f"Unbekannter Parameter: {param}")
        if mode not in base_mod.VALID_MODES:
            raise ValueError(f"Unbekannter Modus: {mode}")
        cfg = EU_PARAM_CONFIG[param]
        if mode != "det" and not cfg["eps_supported"]:
            raise ValueError(f"{cfg['label']} ist im ICON-EU-EPS nicht verfügbar (nur Hauptlauf).")

        all_runs, common_start_dt, ov_min_h, ov_max_h = base_mod.compute_merge_overlap(
            run_id, merge_run_ids, lambda _r: 120
        )
        if ov_max_h < ov_min_h:
            raise ValueError("Die gewählten ICON-EU-Läufe haben keinen gemeinsamen Überlappungszeitraum.")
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
                rh, _dh = base_mod.compute_ref_hour(run_id, rid, hour, 120)
                if rh is None or rh % 3 != 0 or (param in ("gust6h", "gust24h", "sun12h", "sun24h") and rh <= 0):
                    raise ValueError(f"Zielzeitpunkt +{hour}h ist im ICON-EU-Lauf {base_mod.format_run_short(rid)} nicht verfügbar.")
                align_h = 0
                if need_align:
                    cand = int(round((common_start_dt - base_mod.parse_run_dt(rid)).total_seconds() / 3600.0))
                    if 0 < cand <= rh and cand % 3 == 0:
                        align_h = cand
                        aligned_from = newest_rid
                det_grids.append(self._get_aligned_det(rid, param, rh, align_start_h=align_h))
            field = base_mod.compute_nanmean_fields(det_grids)
        else:
            pooled, m_meta = self.get_merged_eps_stack(run_id, merge_run_ids, param, hour, gust_fast=gust_fast)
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
        gust_fast: bool = False,
    ) -> Tuple[bytes, Dict[str, Any]]:
        fx0, fy0, fx1, fy1, is_full = eu_parse_bbox_fractions(bbox)
        rw, rh = eu_compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if is_full else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        runs_key = tuple(dict.fromkeys([run_id] + [str(r).strip() for r in merge_run_ids if str(r or "").strip()][:4]))
        thr_key = round(float(threshold), 3) if (mode == "eps_prob" and threshold is not None) else None
        op_key = ("le" if op == "le" else "ge") if mode == "eps_prob" else ""
        okey = (
            run_id, "merge", runs_key, param, int(hour), mode, thr_key, op_key,
            round(float(vmin), 3) if vmin is not None else None,
            round(float(vmax), 3) if vmax is not None else None,
            round(float(cutoff), 3) if cutoff is not None else None,
            palette or "default",
            round(float(step), 3) if step is not None else None,
            bool(gust_fast and param in ("gust6h", "gust24h") and mode != "det"),
            bbox_key, rw, rh,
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
        if bins is not None:
            clamp_low = legend.get("palette", "default") != "prec_meteo" and mode != "eps_prob" and param not in ("gust6h", "gust24h", "sun12h", "sun24h")
            field_hi = base_mod.resample_field_bbox(field, fx0, fy0, fx1, fy1, rw, rh)
            rgba_hi = base_mod.apply_discrete_bins_rgba(field_hi, bins, cutoff=eff_cutoff, clamp_low=clamp_low)
        else:
            rgba = base_mod.apply_colormap_rgba(field, legend["stops"], cutoff=eff_cutoff)
            img_tmp = base_mod.resample_rgba_bbox(rgba, fx0, fy0, fx1, fy1, rw, rh)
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
                ground_mask = (grid["det_valid"] & (~np.isfinite(field))).astype(np.float32)
                if np.any(ground_mask > 0.5):
                    ground_hi = base_mod.resample_field_bbox(ground_mask, fx0, fy0, fx1, fy1, rw, rh)
                    rgba_hi[ground_hi > 0.5] = base_mod.SNOWLMT_GROUND_RGBA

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
        if param not in ("t2m", "tmax24h", "tmin24h", "tot_prec", "prec3h", "prec6h", "prec12h", "prec24h", "prec48h", "snowlmt", "hzerocl", "gust6h", "gust24h", "pmsl", "sun12h", "sun24h") or mode in ("eps_prob", "eps_spread"):
            return base_mod._EMPTY_PNG_1X1
        sc = max(0.5, min(2.5, float(scale)))
        fx0, fy0, fx1, fy1, is_full = eu_parse_bbox_fractions(bbox)
        rw, rh = eu_compute_output_size(fx0, fy0, fx1, fy1, out_w=out_w)
        bbox_key = "full" if is_full else (round(fx0, 4), round(fy0, 4), round(fx1, 4), round(fy1, 4))
        runs_key = tuple(dict.fromkeys([run_id] + [str(r).strip() for r in merge_run_ids if str(r or "").strip()][:4]))
        ckey = ("merge", runs_key, param, int(hour), mode, bool(gust_fast and param in ("gust6h", "gust24h")), bbox_key, rw, rh, round(sc, 2))
        with self._mem_lock:
            hit = self._contour_png_cache.get(ckey)
            if hit is not None:
                self._contour_png_cache.move_to_end(ckey)
                return hit

        field, _leg, _cut, _bins = self.compute_merged_layer(
            run_id=run_id, merge_run_ids=merge_run_ids, param=param, hour=hour, mode=mode,
            threshold=threshold, op=op, gust_fast=gust_fast,
        )
        sigma = 1.4 if mode == "det" else 1.0
        png_out = base_mod.render_scalar_contours_from_field(self._mpl_lock, field, param, fx0, fy0, fx1, fy1, rw, rh, sigma=sigma, scale=sc)
        with self._mem_lock:
            self._contour_png_cache[ckey] = png_out
            self._contour_png_cache.move_to_end(ckey)
            while len(self._contour_png_cache) > 32:
                self._contour_png_cache.popitem(last=False)
        return png_out

    # ---------------- Metadaten & Punkt-Abfrage ----------------

    def get_cache_summary(self, run_id: str, gust_fast: bool = False) -> Dict[str, Dict[str, List[int]]]:
        summary: Dict[str, Dict[str, List[int]]] = {}
        u00 = base_mod.utc00_hours_for_run(run_id, 120)
        files_set = self._list_run_files(run_id)
        for p in EU_PARAM_CONFIG:
            is_24h = p in base_mod.PARAMS_24H
            det_hrs = u00 if is_24h else EU_HOURS_DET
            eps_hrs = [h for h in u00 if h % 6 == 0] if is_24h else EU_HOURS_EPS
            det_h = [h for h in det_hrs if self.is_det_cached(run_id, p, h, files_set=files_set)]
            eps_h = [h for h in eps_hrs if self.is_eps_cached(run_id, p, h, gust_fast=gust_fast, files_set=files_set)] if EU_PARAM_CONFIG[p]["eps_supported"] else []
            summary[p] = {"det": det_h, "eps": eps_h}
        return summary

    def get_meta(self, force_run_refresh: bool = False, run_id: Optional[str] = None, gust_fast: bool = False) -> Dict[str, Any]:
        avail = self.list_complete_runs(force=force_run_refresh, limit=EU_MAX_AVAILABLE_RUNS)
        selected_run = run_id if (run_id and run_id in avail) else avail[0]
        self.ensure_grid_cache(run_id=selected_run)
        self.ensure_relief_png(run_id=selected_run)
        run_dt = base_mod.parse_run_dt(selected_run)
        hours_meta = []
        for h in EU_HOURS_DET:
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
                "det_ny": EU_NY_DET,
                "det_nx": EU_NX_DET,
                "eps_ny": EU_NY_EPS,
                "eps_nx": EU_NX_EPS,
                "aspect_ratio": round(EU_ASPECT_RATIO, 5),
            },
            "eps_members": EU_EPS_MEMBERS,
            "hours": hours_meta,
            "utc00_hours": base_mod.utc00_hours_for_run(selected_run, 120),
            "params_24h": [p for p in EU_PARAM_CONFIG if p in base_mod.PARAMS_24H],
            "params": EU_PARAM_CONFIG,
            "palettes": [{"id": k, "label": v["label"]} for k, v in base_mod.CUSTOM_PALETTES.items()],
            "cities": EUROPE_CITIES,
            "extra_cities": base_mod.EXTRA_CITIES,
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
        include_members: bool = False,
        include_prob_ts: bool = False,
        gust_fast: bool = False,
        skip_ts: bool = False,
    ) -> Dict[str, Any]:
        if param not in EU_PARAM_CONFIG:
            raise ValueError(f"Unbekannter Parameter: {param}")
        cfg = EU_PARAM_CONFIG[param]
        thr = cfg["default_threshold"] if threshold is None else float(threshold)
        op_norm = "le" if op == "le" else "ge"

        grid = self.ensure_grid_cache(run_id=run_id)
        rd = int(np.clip(round((EU_LAT_MAX - lat) / EU_RES_DET), 0, EU_NY_DET - 1))
        cd = int(np.clip(round((lon - EU_LON_MIN) / EU_RES_DET), 0, EU_NX_DET - 1))
        re_ = int(np.clip(round((EU_LAT_MAX - lat) / EU_RES_EPS), 0, EU_NY_EPS - 1))
        ce_ = int(np.clip(round((lon - EU_LON_MIN) / EU_RES_EPS), 0, EU_NX_EPS - 1))

        snap_lat = float(EU_LATS_DET[rd])
        snap_lon = float(EU_LONS_DET[cd])
        hsurf_val = grid["hsurf_grid"][rd, cd]
        fr_land_val = grid["fr_land_grid"][rd, cd]
        is_valid_cell = bool(grid["det_valid"][rd, cd])
        decs = int(cfg.get("decimals", 1))

        nearest_city = None
        min_d2 = 1e9
        cos_lat = math.cos(math.radians(snap_lat))
        for city in EUROPE_CITIES:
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

        eps_avail = cfg["eps_supported"] and (hour % 6 == 0) and self.is_eps_cached(run_id, param, hour, gust_fast=gust_fast, files_set=files_set)
        eps_members: List[Optional[float]] = []
        eps_stats: Dict[str, Optional[float]] = {
            "mean": None, "p50": None, "p10": None, "p90": None,
            "min": None, "max": None, "spread": None, "prob": None,
        }
        if eps_avail:
            vec = self.get_eps_grid(run_id, param, hour, gust_fast=gust_fast)[:, re_, ce_].astype(np.float64)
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

        height_analysis: Optional[Dict[str, Any]] = None
        if param in ("snowlmt", "hzerocl"):
            h_m = _fmt(hsurf_val, nd=0)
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
                comp_val = _fmt(self.get_det_grid(run_id, comp_param, hour)[rd, cd], nd=0)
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
            run_dt = base_mod.parse_run_dt(run_id)
            ts_hours = base_mod.utc00_hours_for_run(run_id, 120) if param in base_mod.PARAMS_24H else EU_HOURS_DET
            timeseries = []
            for h in ts_hours:
                vdt = run_dt + dt.timedelta(hours=h)
                det_c = self.is_det_cached(run_id, param, h, files_set=files_set)
                d_pt = _fmt(self.get_det_grid(run_id, param, h)[rd, cd], nd=1 if decs == 0 else 2) if det_c else None
                d_at_ground = bool(param == "snowlmt" and det_c and d_pt is None and is_valid_cell)
                e_mean = e_p10 = e_p50 = e_p90 = e_prob = None
                e_members: Optional[List[Optional[float]]] = None
                if cfg["eps_supported"] and (h % 6 == 0) and self.is_eps_cached(run_id, param, h, gust_fast=gust_fast, files_set=files_set):
                    s_mean, s_p10, s_p50, s_p90 = self._get_eps_summary(run_id, param, h, gust_fast=gust_fast)
                    e_mean = _fmt(s_mean[re_, ce_])
                    e_p10 = _fmt(s_p10[re_, ce_])
                    e_p50 = _fmt(s_p50[re_, ce_])
                    e_p90 = _fmt(s_p90[re_, ce_])
                    if include_members or include_prob_ts:
                        vec_h = self.get_eps_grid(run_id, param, h, gust_fast=gust_fast)[:, re_, ce_].astype(np.float64)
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
                if param == "snowlmt":
                    item["det_at_ground"] = d_at_ground
                timeseries.append(item)

        return {
            "run_id": run_id,
            "param": param,
            "unit": cfg["unit"],
            "label": cfg["label"],
            "decimals": decs,
            "eps_supported": cfg["eps_supported"],
            "hour": hour,
            "threshold": thr,
            "op": op_norm,
            "lat": round(snap_lat, 4),
            "lon": round(snap_lon, 4),
            "hsurf_m": _fmt(hsurf_val, nd=0 if decs == 0 else 2),
            "is_land": bool(fr_land_val >= 0.5),
            "nearest_city": nearest_city[0] if nearest_city else None,
            "nearest_km": round(nearest_city[1], 1) if nearest_city else None,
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
        gust_fast: bool = False,
        include_prob: bool = True,
    ) -> Dict[str, Any]:
        """Liefert zeitlich (valid_utc) abgeglichene Standort-Zeitreihen für bis zu 4 ICON-EU-Läufe."""
        if param not in EU_PARAM_CONFIG:
            raise ValueError(f"Unbekannter Parameter: {param}")
        cfg = EU_PARAM_CONFIG[param]
        eps_supported = bool(cfg["eps_supported"])
        thr = cfg["default_threshold"] if threshold is None else float(threshold)
        op_norm = "le" if op == "le" else "ge"
        decs = int(cfg.get("decimals", 1))
        nd = 1 if decs == 0 else 2

        grid = self.ensure_grid_cache(run_id=run_id)
        rd = int(np.clip(round((EU_LAT_MAX - lat) / EU_RES_DET), 0, EU_NY_DET - 1))
        cd = int(np.clip(round((lon - EU_LON_MIN) / EU_RES_DET), 0, EU_NX_DET - 1))
        re_ = int(np.clip(round((EU_LAT_MAX - lat) / EU_RES_EPS), 0, EU_NY_EPS - 1))
        ce_ = int(np.clip(round((lon - EU_LON_MIN) / EU_RES_EPS), 0, EU_NX_EPS - 1))
        snap_lat = float(EU_LATS_DET[rd])
        snap_lon = float(EU_LONS_DET[cd])
        hsurf_val = grid["hsurf_grid"][rd, cd]

        nearest_city = None
        min_d2 = 1e9
        cos_lat = math.cos(math.radians(snap_lat))
        for city in EUROPE_CITIES:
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

        ts_hours = base_mod.utc00_hours_for_run(run_id, 120) if param in base_mod.PARAMS_24H else EU_HOURS_DET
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

            need_align = delta_h > 0 and param in ("tot_prec", "snow_prec")
            det_align_val: Optional[float] = None
            eps_align_vec: Optional[np.ndarray] = None
            if need_align and delta_h <= 120:
                if self.is_det_cached(rid, param, delta_h, files_set=fs_r):
                    det_align_val = float(self.get_det_grid(rid, param, delta_h)[rd, cd])
                if eps_supported and (delta_h % 6 == 0) and self.is_eps_cached(rid, param, delta_h, files_set=fs_r):
                    eps_align_vec = self.get_eps_grid(rid, param, delta_h)[:, re_, ce_].astype(np.float64)

            for h in ts_hours:
                rh = h + delta_h
                in_range = 0 <= rh <= 120 and not (param in ("gust6h", "gust24h", "sun12h", "sun24h") and rh <= 0)
                dv = None
                mv = p50v = p10v = p90v = spv = prv = None
                if in_range:
                    if (rh % 3 == 0) and self.is_det_cached(rid, param, rh, files_set=fs_r):
                        c_det += 1
                        if need_align and det_align_val is not None and math.isfinite(det_align_val):
                            raw_v = float(self.get_det_grid(rid, param, rh)[rd, cd])
                            if math.isfinite(raw_v):
                                dv = _fmt(max(0.0, raw_v - det_align_val))
                        else:
                            dv = _fmt(self.get_det_grid(rid, param, rh)[rd, cd])
                    if eps_supported and (rh % 6 == 0) and self.is_eps_cached(rid, param, rh, gust_fast=gust_fast, files_set=fs_r):
                        c_eps += 1
                        if not include_prob and not (need_align and eps_align_vec is not None):
                            s_mean, s_p10, s_p50, s_p90 = self._get_eps_summary(rid, param, rh, gust_fast=gust_fast)
                            mv = _fmt(s_mean[re_, ce_])
                            p10_f = float(s_p10[re_, ce_])
                            p90_f = float(s_p90[re_, ce_])
                            p10v = _fmt(p10_f)
                            p50v = _fmt(s_p50[re_, ce_])
                            p90v = _fmt(p90_f)
                            spv = _fmt(p90_f - p10_f) if (math.isfinite(p10_f) and math.isfinite(p90_f)) else None
                        else:
                            if need_align and eps_align_vec is not None:
                                vec = np.maximum(0.0, self.get_eps_grid(rid, param, rh)[:, re_, ce_].astype(np.float64) - eps_align_vec)
                            else:
                                vec = self.get_eps_grid(rid, param, rh, gust_fast=gust_fast)[:, re_, ce_].astype(np.float64)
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
        gust_fast: bool = False,
        skip_ts: bool = False,
    ) -> Dict[str, Any]:
        if param not in EU_PARAM_CONFIG:
            raise ValueError(f"Unbekannter Parameter: {param}")
        cfg = EU_PARAM_CONFIG[param]
        eps_supported = bool(cfg["eps_supported"])
        thr = cfg["default_threshold"] if threshold is None else float(threshold)
        op_norm = "le" if op == "le" else "ge"
        decs = int(cfg.get("decimals", 1))
        nd = 1 if decs == 0 else 2

        all_runs, common_start_dt, ov_min_h, ov_max_h = base_mod.compute_merge_overlap(
            run_id, merge_run_ids, lambda _r: 120
        )
        if ov_max_h < ov_min_h:
            raise ValueError("Die gewählten ICON-EU-Läufe haben keinen gemeinsamen Überlappungszeitraum.")
        eff_hour = max(ov_min_h, min(ov_max_h, int(hour)))

        grid = self.ensure_grid_cache(run_id=run_id)
        rd = int(np.clip(round((EU_LAT_MAX - lat) / EU_RES_DET), 0, EU_NY_DET - 1))
        cd = int(np.clip(round((lon - EU_LON_MIN) / EU_RES_DET), 0, EU_NX_DET - 1))
        re_ = int(np.clip(round((EU_LAT_MAX - lat) / EU_RES_EPS), 0, EU_NY_EPS - 1))
        ce_ = int(np.clip(round((lon - EU_LON_MIN) / EU_RES_EPS), 0, EU_NX_EPS - 1))
        snap_lat = float(EU_LATS_DET[rd])
        snap_lon = float(EU_LONS_DET[cd])
        hsurf_val = grid["hsurf_grid"][rd, cd]
        fr_land_val = grid["fr_land_grid"][rd, cd]

        nearest_city = None
        min_d2 = 1e9
        cos_lat = math.cos(math.radians(snap_lat))
        for city in EUROPE_CITIES:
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
            if ah > 0 and ah <= 120:
                if ah % 3 == 0 and self.is_det_cached(rid, param, ah, files_set=fs_r):
                    db = float(self.get_det_grid(rid, param, ah)[rd, cd])
                if eps_supported and ah % 6 == 0 and self.is_eps_cached(rid, param, ah, files_set=fs_r):
                    eb = self.get_eps_grid(rid, param, ah)[:, re_, ce_].astype(np.float64)
            det_bases.append(db)
            eps_bases.append(eb)

        def _det_at(idx_r: int, rh: int) -> Optional[float]:
            rid = all_runs[idx_r]
            ah = align_hs[idx_r]
            if rh < 0 or rh > 120 or rh % 3 != 0 or (param in ("gust6h", "gust24h", "sun12h", "sun24h") and rh <= 0):
                return None
            if not self.is_det_cached(rid, param, rh, files_set=files_by_run[idx_r]):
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
            if not eps_supported:
                return None
            rid = all_runs[idx_r]
            ah = align_hs[idx_r]
            if rh < 0 or rh > 120 or rh % 6 != 0 or (param in ("gust6h", "gust24h", "sun12h", "sun24h") and rh <= 0):
                return None
            if not self.is_eps_cached(rid, param, rh, gust_fast=gust_fast, files_set=files_by_run[idx_r]):
                return None
            if ah > 0:
                if rh == ah:
                    cur = self.get_eps_grid(rid, param, rh)[:, re_, ce_].astype(np.float64)
                    return np.where(np.isfinite(cur), 0.0, np.nan)
                eb = eps_bases[idx_r]
                if eb is None:
                    return None
                cur = self.get_eps_grid(rid, param, rh)[:, re_, ce_].astype(np.float64)
                return np.maximum(0.0, cur - eb)
            return self.get_eps_grid(rid, param, rh, gust_fast=gust_fast)[:, re_, ce_].astype(np.float64)

        det_values: List[Dict[str, Any]] = []
        det_finite: List[float] = []
        eps_vecs: List[np.ndarray] = []
        eps_member_runs: List[int] = []
        eps_runs_used = 0
        for idx_r, rid in enumerate(all_runs):
            rh, _dh = base_mod.compute_ref_hour(run_id, rid, eff_hour, 120)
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
            raw_ts = base_mod.utc00_hours_for_run(run_id, 120) if param in base_mod.PARAMS_24H else EU_HOURS_DET
            ts_hours = [h for h in raw_ts if ov_min_h <= h <= ov_max_h]
            timeseries = []
            for h in ts_hours:
                vdt = run_dt + dt.timedelta(hours=h)
                det_runs_h: List[Optional[float]] = []
                det_fin_h: List[float] = []
                eps_vecs_h: List[np.ndarray] = []
                for idx_r, rid in enumerate(all_runs):
                    rh, _dh = base_mod.compute_ref_hour(run_id, rid, h, 120)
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
            "eps_supported": eps_supported,
            "hour": eff_hour,
            "threshold": thr,
            "op": op_norm,
            "lat": round(snap_lat, 4),
            "lon": round(snap_lon, 4),
            "hsurf_m": _fmt(hsurf_val, digits=0 if decs == 0 else 2),
            "is_land": bool(fr_land_val >= 0.5),
            "nearest_city": nearest_city[0] if nearest_city else None,
            "nearest_km": round(nearest_city[1], 1) if nearest_city else None,
            "det": det_val,
            "eps_available": eps_avail,
            "eps_members": eps_members,
            "eps_stats": eps_stats,
            "height_analysis": None,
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
        eps_horizon: str = "120h",
    ) -> Tuple[str, List[Tuple[str, str, int]]]:
        det_params = ["h_snow", "snow_prec", "tot_prec", "t2m", "tmax24h", "tmin24h", "snowlmt", "hzerocl", "gust6h", "pmsl", "clct", "sun24h"]
        eps_params = ["snow_prec", "tot_prec", "t2m", "clct"]
        u00_all = base_mod.utc00_hours_for_run(run_id, 120)

        def _expand_det(params_list: Sequence[str], det_hours: Sequence[int] = EU_HOURS_DET) -> List[Tuple[str, str, int]]:
            out: List[Tuple[str, str, int]] = []
            sun_added = False
            has_sun12 = "sun12h" in params_list
            sun_max_h = 120 if has_sun12 else (max(u00_all) if u00_all else 120)
            for p in params_list:
                if p in ("gust6h", "gust24h"):
                    out += [("det", "gust1h", h) for h in range(1, 121)]
                elif p in ("sun12h", "sun24h"):
                    if not sun_added:
                        out += [("det", "sun1h", h) for h in range(1, sun_max_h + 1)]
                        sun_added = True
                elif p in ("tmax24h", "tmin24h"):
                    blk_p = "tmax_blk" if p == "tmax24h" else "tmin_blk"
                    blks = sorted({sh for h in u00_all for sh in base_mod._temp24h_sub_hours(h)})
                    out += [("det", blk_p, k) for k in blks]
                elif p in base_mod.PREC_INTERVAL_WINDOWS:
                    out += [("det", "tot_prec", h) for h in det_hours]
                elif p in base_mod.SNOW_INTERVAL_WINDOWS:
                    out += [("det", "snow_prec", h) for h in det_hours]
                else:
                    out += [("det", p, h) for h in det_hours]
            return out

        def _parse_horizon(h_val: Optional[str]) -> int:
            s = str(h_val or "120h").strip().lower().rstrip("h")
            if s in ("48", "72", "96", "120"):
                return int(s)
            return 120

        if scope == "custom":
            d_step = det_step_h if det_step_h in (3, 6, 12) else 3
            e_step = eps_step_h if eps_step_h in (6, 12) else 6
            max_h = _parse_horizon(eps_horizon)
            u00_eps = [h for h in u00_all if h <= max_h]
            sun_eps_max = max(u00_eps) if u00_eps else max_h
            det_hours = list(range(0, 121, d_step))
            tasks = _expand_det([p for p in (custom_det or []) if p in EU_PARAM_CONFIG], det_hours)
            for p in (custom_eps or []):
                if p not in EU_PARAM_CONFIG or not EU_PARAM_CONFIG[p]["eps_supported"]:
                    continue
                if p == "sun24h":
                    tasks += [("eps", "sun3h", sh) for sh in range(3, sun_eps_max + 1, 3)]
                elif p == "gust24h":
                    # gust24h benötigt zwingend alle 6h-Blöcke
                    tasks += [("eps", "gust6h", h) for h in range(6, max_h + 1, 6)]
                elif p == "gust6h":
                    tasks += [("eps", "gust6h", h) for h in range(e_step, max_h + 1, e_step)]
                elif p in base_mod.PREC_INTERVAL_WINDOWS:
                    w_step = 6 if (e_step > 6 and base_mod.PREC_INTERVAL_WINDOWS[p] <= 6) else e_step
                    tasks += [("eps", "tot_prec", h) for h in range(0, max_h + 1, w_step)]
                elif p in base_mod.SNOW_INTERVAL_WINDOWS:
                    w_step = 6 if (e_step > 6 and base_mod.SNOW_INTERVAL_WINDOWS[p] <= 6) else e_step
                    tasks += [("eps", "snow_prec", h) for h in range(0, max_h + 1, w_step)]
                else:
                    tasks += [("eps", p, h) for h in range(0, max_h + 1, e_step)]
            deduped = list(dict.fromkeys(tasks))
            if not deduped:
                raise ValueError("Keine ICON-EU-Parameter für das Vorladen ausgewählt.")
            return f"ICON-EU (Det {d_step}h / EPS {e_step}h, 0–{max_h}h)", deduped

        if scope == "all_det":
            return "Alle Hauptläufe 3h (0–120h + Böen/Sonne 1h)", _expand_det(det_params)
        if scope in ("param_eps_48h", "param_eps_72h"):
            max_h = 48 if scope == "param_eps_48h" else 72
            p = param if param in EU_PARAM_CONFIG else "t2m"
            if not EU_PARAM_CONFIG[p]["eps_supported"]:
                raise ValueError(
                    f"{EU_PARAM_CONFIG[p]['label']} ist im ICON-EU-EPS nicht verfügbar (nur Hauptlauf)."
                )
            if p == "sun24h":
                u00_sub = [h for h in u00_all if h <= max_h]
                sun_max = max(u00_sub) if u00_sub else max_h
                return f"EPS {EU_PARAM_CONFIG[p]['label']} (00 UTC bis +{sun_max}h, 40 Member)", [("eps", "sun3h", sh) for sh in range(3, sun_max + 1, 3)]
            if p in base_mod.PREC_INTERVAL_WINDOWS:
                p = "tot_prec"
            elif p in base_mod.SNOW_INTERVAL_WINDOWS:
                p = "snow_prec"
            elif p == "gust24h":
                p = "gust6h"
            hrs = list(range(6, max_h + 1, 6)) if p == "gust6h" else list(range(0, max_h + 1, 6))
            return f"EPS {EU_PARAM_CONFIG[p]['label']} 6h (0–{max_h}h, 40 Member)", [("eps", p, h) for h in hrs]
        if scope == "param_eps_12h":
            max_h = _parse_horizon(eps_horizon)
            p = param if param in EU_PARAM_CONFIG else "t2m"
            if not EU_PARAM_CONFIG[p]["eps_supported"]:
                raise ValueError(
                    f"{EU_PARAM_CONFIG[p]['label']} ist im ICON-EU-EPS nicht verfügbar (nur Hauptlauf)."
                )
            if p == "sun24h":
                u00_sub = [h for h in u00_all if h <= max_h]
                sun_max = max(u00_sub) if u00_sub else max_h
                return f"EPS {EU_PARAM_CONFIG[p]['label']} (00 UTC bis +{sun_max}h, 40 Member)", [("eps", "sun3h", sh) for sh in range(3, sun_max + 1, 3)]
            if p == "gust24h":
                hrs = list(range(6, max_h + 1, 6))
                return f"EPS {EU_PARAM_CONFIG[p]['label']} 6h-Blöcke (0–{max_h}h, 40 Member)", [("eps", "gust6h", h) for h in hrs]
            if p in ("prec6h", "snow6h"):
                bp = "tot_prec" if p == "prec6h" else "snow_prec"
                hrs = list(range(0, max_h + 1, 6))
                return f"EPS {EU_PARAM_CONFIG[p]['label']} 6h-Blöcke (0–{max_h}h, 40 Member)", [("eps", bp, h) for h in hrs]
            if p in base_mod.PREC_INTERVAL_WINDOWS:
                p = "tot_prec"
            elif p in base_mod.SNOW_INTERVAL_WINDOWS:
                p = "snow_prec"
            hrs = list(range(12, max_h + 1, 12)) if p == "gust6h" else list(range(0, max_h + 1, 12))
            return f"EPS {EU_PARAM_CONFIG[p]['label']} 12h (0–{max_h}h, 40 Member)", [("eps", p, h) for h in hrs]
        if scope == "param_eps":
            max_h = _parse_horizon(eps_horizon)
            p = param if param in EU_PARAM_CONFIG else "t2m"
            if not EU_PARAM_CONFIG[p]["eps_supported"]:
                raise ValueError(
                    f"{EU_PARAM_CONFIG[p]['label']} ist im ICON-EU-EPS nicht verfügbar (nur Hauptlauf)."
                )
            if p == "sun24h":
                u00_sub = [h for h in u00_all if h <= max_h]
                sun_max = max(u00_sub) if u00_sub else max_h
                return f"EPS {EU_PARAM_CONFIG[p]['label']} (00 UTC bis +{sun_max}h, 40 Member)", [("eps", "sun3h", sh) for sh in range(3, sun_max + 1, 3)]
            if p in base_mod.PREC_INTERVAL_WINDOWS:
                p = "tot_prec"
            elif p in base_mod.SNOW_INTERVAL_WINDOWS:
                p = "snow_prec"
            elif p == "gust24h":
                p = "gust6h"
            hrs = list(range(6, max_h + 1, 6)) if p == "gust6h" else list(range(0, max_h + 1, 6))
            return f"EPS {EU_PARAM_CONFIG[p]['label']} 6h (0–{max_h}h, 40 Member)", [("eps", p, h) for h in hrs]
        if scope == "all_eps_12h":
            max_h = _parse_horizon(eps_horizon)
            tasks = _expand_det(det_params)
            tasks += [("eps", p, h) for p in eps_params for h in range(0, max_h + 1, 12)]
            return f"Alle Parameter (Det 3h + EPS 12h 0–{max_h}h, ohne Böen-/Sonne-EPS)", tasks
        if scope == "all_eps_6h":
            max_h = _parse_horizon(eps_horizon)
            tasks = _expand_det(det_params)
            tasks += [("eps", p, h) for p in eps_params for h in range(0, max_h + 1, 6)]
            return f"Alle Parameter (Det 3h + EPS 6h 0–{max_h}h, ohne Böen-/Sonne-EPS)", tasks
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
        eps_horizon: str = "120h",
        gust_fast: bool = False,
    ) -> Dict[str, Any]:
        if not self._preload_lock.acquire(blocking=False):
            return {"ok": False, "error": "Es läuft bereits ein ICON-EU-Preload.", "status": dict(self.preload_status)}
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

        if gust_fast and any(k == "eps" and p == "gust6h" for k, p, _h in tasks):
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
                det_tasks = [t for t in tasks if t[0] == "det"]
                eps_tasks = [t for t in tasks if t[0] == "eps"]
                done = 0
                skipped = 0

                if det_tasks:
                    to_fetch = []
                    for _k, p, h in det_tasks:
                        if self.is_det_cached(run_id, p, h):
                            done += 1
                            skipped += 1
                        else:
                            to_fetch.append((p, h))
                    self.preload_status["done"] = done
                    self.preload_status["skipped"] = skipped
                    if to_fetch and not cancel_event.is_set():
                        sun_hours = [h for p, h in to_fetch if p == "sun1h"]
                        other_det = [(p, h) for p, h in to_fetch if p != "sun1h"]

                        if sun_hours and not cancel_event.is_set():
                            self.preload_status["current_item"] = f"Sonnenschein ({len(sun_hours)} Std.)…"

                            def _sun_cb(sh: int) -> None:
                                nonlocal done
                                done += 1
                                self.preload_status["done"] = done
                                self.preload_status["current_item"] = f"Det sun1h +{sh:03d}h"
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
                            futs = {det_pool.submit(self.get_det_grid, run_id, p, h, False): (p, h) for p, h in other_det}
                            try:
                                for fut in base_mod._iter_completed_cancellable(list(futs.keys()), cancel_event):
                                    p, h = futs[fut]
                                    fut.result()
                                    done += 1
                                    fetched_det += 1
                                    if fetched_det % 15 == 0:
                                        self.enforce_cache_limit(keep_run_id=run_id)
                                    self.preload_status["done"] = done
                                    self.preload_status["current_item"] = f"Det {p} +{h:03d}h"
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
                                base_mod._shutdown_pool(det_pool, cancel_event, det_cancelled)
                            self.enforce_cache_limit(keep_run_id=run_id)

                to_fetch_eps: List[Tuple[str, int]] = []
                for _k, p, h in eps_tasks:
                    if self.is_eps_cached(run_id, p, h, gust_fast=gust_fast, allow_fast_fallback=False):
                        done += 1
                        skipped += 1
                    else:
                        to_fetch_eps.append((p, h))
                self.preload_status["done"] = done
                self.preload_status["skipped"] = skipped
                self.preload_status["elapsed_s"] = round(time.time() - t0, 1)

                if to_fetch_eps and not cancel_event.is_set():
                    sun_eps_hours = [h for p, h in to_fetch_eps if p == "sun3h"]
                    other_eps = [(p, h) for p, h in to_fetch_eps if p != "sun3h"]
                    status_lock = threading.Lock()

                    if sun_eps_hours and not cancel_event.is_set():
                        self.preload_status["current_item"] = f"EPS Sonnenschein ({len(sun_eps_hours)} 3h-Blöcke, 40 Member)…"

                        def _eps_sun_prog(cur_n: int, tot_n: int) -> None:
                            with status_lock:
                                self.preload_status["current_item"] = f"EPS ASWDIR_S ({cur_n}/{tot_n})…"
                                self.preload_status["elapsed_s"] = round(time.time() - t0, 1)

                        def _eps_sun_hour_done(sh: int) -> None:
                            nonlocal done
                            with status_lock:
                                done += 1
                                self.preload_status["done"] = done
                                self.preload_status["current_item"] = f"EPS sun3h +{sh:03d}h"
                                self.preload_status["elapsed_s"] = round(time.time() - t0, 1)
                                self.preload_status["cache_mb"] = self.get_cache_mb()

                        self._ensure_eps_sun_3h_hours(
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
                        has_gust_eps = any(p == "gust6h" for p, _h in other_eps)
                        eps_workers = EPS_GUST_DOWNLOAD_WORKERS if has_gust_eps else DEFAULT_DOWNLOAD_WORKERS
                        submit_lock = threading.Lock()
                        dl_pool = concurrent.futures.ThreadPoolExecutor(max_workers=eps_workers)
                        coord_max = 2 if has_gust_eps else 4
                        coord = concurrent.futures.ThreadPoolExecutor(max_workers=min(coord_max, len(other_eps)))
                        eps_cancelled = False
                        step_futs: List[concurrent.futures.Future[Any]] = []

                        def _run_eps_step(p: str, h: int) -> None:
                            if cancel_event.is_set():
                                raise InterruptedError("Preload abgebrochen")
                            with status_lock:
                                self.preload_status["current_item"] = f"EPS {p} +{h:03d}h (40 Member)…"
                                self.preload_status["elapsed_s"] = round(time.time() - t0, 1)

                            def _eps_cb(cur_n: int, tot_n: int, _p: str = p, _h: int = h) -> None:
                                with status_lock:
                                    self.preload_status["current_item"] = f"EPS {_p} +{_h:03d}h ({cur_n}/{tot_n})…"
                                    self.preload_status["elapsed_s"] = round(time.time() - t0, 1)

                            self.get_eps_grid(
                                run_id,
                                p,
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
                            step_futs = [coord.submit(_run_eps_step, p, h) for p, h in other_eps]
                            for fut in base_mod._iter_completed_cancellable(step_futs, cancel_event):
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
                            base_mod._shutdown_pool(coord, cancel_event, eps_cancelled)
                            base_mod._shutdown_pool(dl_pool, cancel_event, eps_cancelled)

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
                print(f"[ICON-EU Preload] Fehler: {exc}", flush=True)
            finally:
                base_mod.unregister_protected_run(self.cache_dir.name, base_mod.run_to_slug(run_id))
                with self._status_lock:
                    self.preload_status["elapsed_s"] = round(time.time() - t0, 1)
                    self.preload_status["cache_mb"] = self.enforce_cache_limit(keep_run_id=run_id)
                    self.preload_status["running"] = False
                self._preload_lock.release()

        base_mod.register_protected_run(self.cache_dir.name, base_mod.run_to_slug(run_id))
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
