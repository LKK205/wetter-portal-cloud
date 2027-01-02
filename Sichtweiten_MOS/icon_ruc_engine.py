#!/usr/bin/env python3
"""
ICON-D2-RUC & ICON-D2-RUC-EPS Engine für Deutschland (0–27 h, stündliche Läufe).

Nutzt die DWD Open Data v1/m/-Endpunkte (ohne GitHub-/Cloud-Sync-Anbindung):
  - Hauptlauf: https://opendata.dwd.de/weather/nwp/v1/m/icon-d2-ruc/
  - Ensemble : https://opendata.dwd.de/weather/nwp/v1/m/icon-d2-ruc-eps/ (20 Member)

Exakt dasselbe native R19B07-Dreiecksgitter (542.040 Zellen) wie ICON-D2;
Gitter-Cache (`data/icon_d2_grid_cache.npz`), Höhenkarte (`base_relief.png`)
und Radar-Cache (`radar_hymecng_latest.h5`) werden direkt geteilt.

Enthaltene Parametergruppen (jeweils Det & 20 EPS-Member):
  - Niederschlag : tot_prec, prec1h, prec3h, prec6h, prec12h, prec24h
  - Sonne        : sun1h, sun6h, sun12h
  - Wolken       : clct
  - Windböen     : gust1h, gust6h, gust24h
"""

from __future__ import annotations

import pathlib
from typing import Any, Dict, List, Optional, Sequence, Tuple

import icon_d2_engine as base_mod

RUC_MAX_HOUR = 27
RUC_HOURS_1H = list(range(0, RUC_MAX_HOUR + 1))          # 0..27 (28 Schritte)
RUC_HOURS_3H = list(range(0, RUC_MAX_HOUR + 1, 3))       # 0, 3, ..., 27 (10 Schritte)
RUC_HOURS_EPS_PRELOAD = list(range(0, RUC_MAX_HOUR + 1, 3))
RUC_MAX_AVAILABLE_RUNS = 6


def _copy_param(key: str, **overrides: Any) -> Dict[str, Any]:
    cfg = dict(base_mod.PARAM_CONFIG[key])
    if "presets" in cfg:
        cfg["presets"] = [dict(p) for p in cfg["presets"]]
    cfg.update(overrides)
    return cfg


RUC_PARAM_CONFIG: Dict[str, Dict[str, Any]] = {
    # --- Niederschlag (Det & 20 EPS-Member) ---
    "tot_prec": _copy_param("tot_prec", eps_supported=True, default_max=45.0),
    "prec1h": _copy_param("prec1h", eps_supported=True),
    "prec3h": _copy_param("prec3h", eps_supported=True),
    "prec6h": _copy_param("prec6h", eps_supported=True),
    "prec12h": _copy_param("prec12h", eps_supported=True),
    "prec24h": _copy_param("prec24h", eps_supported=True),
    # --- Sonne (Det & 20 EPS-Member, aus ASWDIR_S) ---
    "sun1h": {
        "label": "Sonnenschein (1h)",
        "unit": "h",
        "raw_param": "SUN_1H",
        "eps_supported": True,
        "decimals": 1,
        "default_threshold": 0.5,
        "default_op": "ge",
        "default_min": 0.0,
        "default_max": 1.0,
        "default_cutoff": 0.1,
        "presets": [
            {"label": "≥ 0,2 h", "value": 0.2, "op": "ge"},
            {"label": "≥ 0,5 h", "value": 0.5, "op": "ge"},
            {"label": "≥ 0,8 h", "value": 0.8, "op": "ge"},
        ],
    },
    "sun6h": _copy_param("sun6h", eps_supported=True),
    "sun12h": _copy_param("sun12h", eps_supported=True),
    # --- Wolken (Det & 20 EPS-Member) ---
    "clct": _copy_param("clct", eps_supported=True),
    # --- Windböen (Det & 20 EPS-Member) ---
    "gust1h": {
        "label": "Windböen (1h)",
        "unit": "km/h",
        "raw_param": "VMAX_10M_1H",
        "eps_supported": True,
        "decimals": 1,
        "default_threshold": 65.0,
        "default_op": "ge",
        "default_min": 20.0,
        "default_max": 150.0,
        "default_cutoff": 20.0,
        "presets": [dict(p) for p in base_mod.PARAM_CONFIG["gust6h"]["presets"]],
    },
    "gust6h": _copy_param("gust6h", eps_supported=True),
    "gust24h": _copy_param("gust24h", eps_supported=True),
}

RUC_RAW_PARAMS_ORDERED: List[str] = [
    "TOT_PREC",
    "VMAX_10M_1H",
    "VMAX_10M_6H",
    "CLCT",
    "SUN_6H",
    "SUN_12H",
]
RUC_EPS_RAW_PARAMS_ORDERED: List[str] = [
    "TOT_PREC",
    "VMAX_10M_1H",
    "CLCT",
    "VMAX_10M_6H",
]


class IconRucEngine(base_mod.IconD2Engine):
    model_slug_det = "icon-d2-ruc"
    model_slug_eps = "icon-d2-ruc-eps"
    model_label = "ICON-D2-RUC"
    model_label_eps = "ICON-D2-RUC-EPS"
    cache_subdir = "icon_ruc"
    shared_relief_dir_name = "icon_d2"
    max_hour = RUC_MAX_HOUR
    hours_1h = RUC_HOURS_1H
    hours_3h = RUC_HOURS_3H
    hours_eps_preload = RUC_HOURS_EPS_PRELOAD
    max_available_runs = RUC_MAX_AVAILABLE_RUNS
    check_run_param = "CLCT"
    default_param = "tot_prec"
    param_config = RUC_PARAM_CONFIG
    raw_params_ordered = RUC_RAW_PARAMS_ORDERED
    eps_raw_params_ordered = RUC_EPS_RAW_PARAMS_ORDERED
    use_classic_eps = False

    def _build_preload_tasks(
        self,
        run_id: str,
        scope: str,
        param: Optional[str] = None,
        custom_det: Optional[Sequence[str]] = None,
        custom_eps: Optional[Sequence[str]] = None,
        det_step_h: int = 1,
        eps_step_h: int = 3,
    ) -> Tuple[str, List[Tuple[str, str, int]]]:
        max_h = self.max_hour
        all_h = list(range(0, max_h + 1))
        pos_h = list(range(1, max_h + 1))
        eps_3h = list(range(0, max_h + 1, 3))
        eps_3h_pos = [h for h in eps_3h if h > 0]
        gust6_h = list(range(6, max_h + 1, 6))

        if scope == "custom":
            det_step = 1 if int(det_step_h or 1) <= 1 else 3
            det_hrs = list(range(0, max_h + 1, det_step))
            raw_eps_step = int(eps_step_h or 3)
            eps_step = 1 if raw_eps_step <= 1 else (3 if raw_eps_step <= 3 else 6)
            eps_hrs = list(range(0, max_h + 1, eps_step))
            eps_pos_hrs = [h for h in eps_hrs if h > 0]
            tasks: List[Tuple[str, str, int]] = []
            for p in (custom_det or []):
                if p not in self.param_config:
                    continue
                rp = self.param_config[p]["raw_param"]
                if rp in ("VMAX_10M_1H", "VMAX_10M_6H", "VMAX_10M_24H"):
                    tasks += [("det", "VMAX_10M_1H", h) for h in pos_h]
                elif rp in ("SUN_1H", "SUN_6H", "SUN_12H"):
                    tasks += [("det", "SUN_1H", h) for h in pos_h]
                else:
                    tasks += [("det", rp, h) for h in det_hrs]
            for p in (custom_eps or []):
                if p not in self.param_config or not self.param_config[p].get("eps_supported", True):
                    continue
                rp = self.param_config[p]["raw_param"]
                if rp in ("SUN_1H", "SUN_6H", "SUN_12H"):
                    tasks += [("eps", "SUN_1H", h) for h in pos_h]
                elif rp in ("VMAX_10M_6H", "VMAX_10M_24H"):
                    tasks += [("eps", "VMAX_10M_6H", h) for h in gust6_h]
                elif rp == "VMAX_10M_1H":
                    tasks += [("eps", "VMAX_10M_1H", h) for h in eps_pos_hrs]
                else:
                    tasks += [("eps", rp, h) for h in eps_hrs]
            tasks = list(dict.fromkeys(tasks))
            if not tasks:
                raise ValueError("Keine gültigen ICON-D2-RUC-Parameter ausgewählt.")
            return f"RUC Auswahl (Det {det_step}h / EPS {eps_step}h)", tasks

        def _det_all_1h() -> List[Tuple[str, str, int]]:
            tasks: List[Tuple[str, str, int]] = []
            tasks += [("det", "TOT_PREC", h) for h in all_h]
            tasks += [("det", "CLCT", h) for h in all_h]
            tasks += [("det", "VMAX_10M_1H", h) for h in pos_h]
            tasks += [("det", "SUN_1H", h) for h in pos_h]
            return tasks

        if scope in ("all_det", "all_det_1h"):
            return "Alle RUC-Hauptläufe (0–27h, 1h)", _det_all_1h()

        if scope == "all_fast":
            tasks = _det_all_1h()
            tasks += [("eps", "TOT_PREC", h) for h in eps_3h]
            tasks += [("eps", "CLCT", h) for h in eps_3h]
            tasks += [("eps", "VMAX_10M_1H", h) for h in eps_3h_pos]
            return "Alle Parameter (Det 1h + EPS 3h, ohne 6h-Böen-/Sonne-EPS)", list(dict.fromkeys(tasks))

        if scope == "all_full":
            tasks = _det_all_1h()
            tasks += [("eps", "TOT_PREC", h) for h in eps_3h]
            tasks += [("eps", "CLCT", h) for h in eps_3h]
            tasks += [("eps", "VMAX_10M_1H", h) for h in eps_3h_pos]
            tasks += [("eps", "VMAX_10M_6H", h) for h in gust6_h]
            tasks += [("eps", "SUN_1H", h) for h in pos_h]
            return "RUC komplett (Det 1h + EPS 3h inkl. Böen/Sonne)", list(dict.fromkeys(tasks))

        if scope in ("param_det", "param_det_1h", "det"):
            p = param if param in self.param_config else self.default_param
            rp = self.param_config[p]["raw_param"]
            if rp in ("VMAX_10M_1H", "VMAX_10M_6H", "VMAX_10M_24H"):
                return f"Hauptlauf {self.param_config[p]['label']} (1–27h, 1h)", [("det", "VMAX_10M_1H", h) for h in pos_h]
            if rp in ("SUN_1H", "SUN_6H", "SUN_12H"):
                return f"Hauptlauf {self.param_config[p]['label']} (1–27h, 1h)", [("det", "SUN_1H", h) for h in pos_h]
            return f"Hauptlauf {self.param_config[p]['label']} (0–27h, 1h)", [("det", rp, h) for h in all_h]

        if scope in ("param_eps", "eps"):
            p = param if param in self.param_config else self.default_param
            rp = self.param_config[p]["raw_param"]
            if p == "prec1h":
                return f"Ensemble {self.param_config[p]['label']} (0–27h, 1h)", [("eps", "TOT_PREC", h) for h in all_h]
            if p == "gust1h":
                return f"Ensemble {self.param_config[p]['label']} (1–27h, 1h)", [("eps", "VMAX_10M_1H", h) for h in pos_h]
            if rp in ("SUN_1H", "SUN_6H", "SUN_12H"):
                return f"Ensemble {self.param_config[p]['label']} (1–27h, 20 Member)", [("eps", "SUN_1H", h) for h in pos_h]
            if rp in ("VMAX_10M_6H", "VMAX_10M_24H"):
                return f"Ensemble {self.param_config[p]['label']} (6h, 20 Member)", [("eps", "VMAX_10M_6H", h) for h in gust6_h]
            return f"Ensemble {self.param_config[p]['label']} (0–27h, 3h)", [("eps", rp, h) for h in eps_3h]

        raise ValueError(f"Unbekannter RUC Preload-Umfang: {scope}")


if __name__ == "__main__":
    base = pathlib.Path(__file__).resolve().parent
    eng = IconRucEngine(base)
    meta = eng.get_meta(force_run_refresh=False)
    print(f"RUC Meta OK: run={meta['run_id']}, max_h={meta['max_hour']}, params={list(meta['params'].keys())}")
