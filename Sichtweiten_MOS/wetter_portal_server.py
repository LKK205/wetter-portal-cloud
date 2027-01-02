#!/usr/bin/env python3
"""
Einheitlicher lokaler Webserver für das Wetter-Prognose-Portal (127.0.0.1:8765).

Bedient über ein gemeinsames Top-Menü:
  - /icon-d2  : ICON-D2 & ICON-D2-EPS Deutschland (T2M, Akk. Niederschlag, Schneehöhe, Δ Schneehöhe, 6h Windböen, ...)
  - /icon-eu  : ICON-EU & ICON-EU-EPS Europa (T2M, Akk. Niederschlag, Schneehöhe, Schneefall, 6h Windböen, ...)
  - /aifs     : ECMWF AIFS & AIFS-EPS Europa (0–180h, 6h, 50 Member: T2M, Tmax/Tmin, NS, Schnee, Böen, Sonne, ...)
  - /aicon    : DWD AICON Europa (0–180h Det, 3h: T2M, Tmax/Tmin, 0°C/SFG, NS, Schnee, Böen, Wolken, PMSL)
  - /mosmix   : MOSMIX_L Sichtweiten-Prognose (VV & VV10) für ST, SN & TH

Starten mit /opt/miniconda3/bin/python3 wetter_portal_server.py
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import errno
import functools
import gzip
import hashlib
import http.server
import json
import math
import os
import pathlib
import re
import selectors
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from typing import Any, Callable, Dict, List, Optional, Tuple

import aicon_engine
import aifs_engine
import ifs_engine
import cloud_sync
import grib_mp_worker
import icon_d2_engine
import icon_eu_engine
import icon_ruc_engine
import region_stats
import update_mosmix_visibility as mosmix


def _compute_code_sig(base_dir: pathlib.Path) -> str:
    parts = []
    for name in (
        "wetter_portal_server.py",
        "icon_d2_engine.py",
        "icon_eu_engine.py",
        "icon_ruc_engine.py",
        "aifs_engine.py",
        "ifs_engine.py",
        "aicon_engine.py",
        "ecmwf_http.py",
        "region_stats.py",
        "grib_mp_worker.py",
        "cloud_sync.py",
        "update_mosmix_visibility.py",
    ):
        p = base_dir / name
        try:
            parts.append(f"{name}:{int(p.stat().st_mtime)}")
        except OSError:
            parts.append(f"{name}:0")
    return "|".join(parts)


SERVER_CODE_SIG = _compute_code_sig(pathlib.Path(__file__).resolve().parent)


class PortalState:
    def __init__(self, base_dir: pathlib.Path, mosmix_hours: int, workers: int) -> None:
        self.base_dir = base_dir.resolve()
        self.output_dir = self.base_dir / "output"
        self.templates_dir = self.base_dir / "templates"
        self.mosmix_hours = mosmix_hours
        self.workers = workers
        self.server_start_id = f"{int(time.time())}-{os.getpid()}"
        self.mosmix_lock = threading.Lock()
        self.mosmix_updating = False
        self._mosmix_cancel_event = threading.Event()
        self.notes_lock = threading.Lock()
        self.notes_path = self.base_dir / "data" / "portal_notes.json"
        self._static_cache_lock = threading.Lock()
        self._static_cache: Dict[str, Tuple[int, int, bytes, Optional[bytes], str]] = {}
        self._regions_cache: Optional[Tuple[bytes, Optional[bytes], str]] = None
        self._inv_cache_lock = threading.Lock()
        self._inv_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self._shared_pool = concurrent.futures.ThreadPoolExecutor(max_workers=8)
        self.icon_engine = icon_d2_engine.IconD2Engine(self.base_dir, skip_init_cache_check=True)
        self.icon_ruc_engine = icon_ruc_engine.IconRucEngine(self.base_dir, skip_init_cache_check=True)
        self.icon_eu_engine = icon_eu_engine.IconEuEngine(self.base_dir, skip_init_cache_check=True)
        self.aifs_engine = aifs_engine.AifsEngine(self.base_dir, eu_engine=self.icon_eu_engine, skip_init_cache_check=True)
        self.ifs_engine = ifs_engine.IfsEngine(self.base_dir, eu_engine=self.icon_eu_engine, skip_init_cache_check=True)
        self.aicon_engine = aicon_engine.AiconEngine(self.base_dir, eu_engine=self.icon_eu_engine, skip_init_cache_check=True)
        self.region_catalog = region_stats.RegionCatalog(self.base_dir)
        self.bind_host = "0.0.0.0"
        self.bind_port = 8765
        self.cloud_sync = cloud_sync.CloudSyncManager(
            self.base_dir,
            on_sync_complete=self._on_cloud_sync_complete,
        )
        self.portal_preload_lock = threading.Lock()
        self._preload_status_lock = threading.Lock()
        self.portal_preload_cancel = threading.Event()
        self.portal_preload_status: Dict[str, Any] = {
            "running": False,
            "cancelled": False,
            "finished_ok": False,
            "stage": "",
            "stage_idx": 0,
            "stage_total": 0,
            "detail": "",
            "sub_done": 0,
            "sub_total": 0,
            "elapsed_s": 0.0,
            "cache_mb": 0.0,
            "max_cache_mb": icon_d2_engine.MAX_CACHE_MB,
            "results": [],
            "error": "",
        }

    def _get_preload_status_snapshot(self) -> Dict[str, Any]:
        with self._preload_status_lock:
            out = dict(self.portal_preload_status)
            if isinstance(out.get("results"), list):
                out["results"] = list(out["results"])
            return out

    def _update_preload_status(self, updates: Dict[str, Any]) -> None:
        with self._preload_status_lock:
            self.portal_preload_status.update(updates)

    def _get_inventory_cached(self, key: str, fn: Callable[[], Dict[str, Any]], ttl_s: float = 5.0) -> Dict[str, Any]:
        now = time.monotonic()
        with self._inv_cache_lock:
            hit = self._inv_cache.get(key)
            if hit is not None and (now - hit[0]) < ttl_s:
                return hit[1]
        data = fn()
        with self._inv_cache_lock:
            self._inv_cache[key] = (time.monotonic(), data)
        return data

    def _invalidate_inventory_cache(self) -> None:
        with self._inv_cache_lock:
            self._inv_cache.clear()

    def _get_engine_preload_status(self, engine: Any) -> Dict[str, Any]:
        fn = getattr(engine, "_get_status_snapshot", None)
        if callable(fn):
            return fn()
        return dict(engine.preload_status)

    def get_status_lite(self) -> Dict[str, Any]:
        cs_st = self.cloud_sync.get_status() if hasattr(self.cloud_sync, "get_status") else dict(self.cloud_sync.status)
        cache_mb = self.icon_engine.get_cache_mb()
        cs_st["cache_mb"] = cache_mb
        cs_st["max_cache_mb"] = icon_d2_engine.MAX_CACHE_MB
        return {
            "ok": True,
            "server_start_id": self.server_start_id,
            "updating": self.mosmix_updating,
            "cache_mb": cache_mb,
            "max_cache_mb": icon_d2_engine.MAX_CACHE_MB,
            "preload": self._get_preload_status_snapshot(),
            "cloud_sync": cs_st,
        }

    def shutdown_resources(self) -> None:
        try:
            self._shared_pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass

    def get_static_asset(
        self,
        path: pathlib.Path,
        transform: Optional[Callable[[bytes], bytes]] = None,
        compress: bool = True,
        cache_variant: str = "",
    ) -> Tuple[bytes, Optional[bytes], str]:
        """Liefert (raw, gz_or_none, etag) aus einem mtime_ns+size-gesicherten RAM-Cache."""
        st = path.stat()
        t_key = getattr(transform, "__qualname__", "1") if transform else "0"
        key = f"{path}|t={t_key}|z={1 if compress else 0}|v={cache_variant}"
        with self._static_cache_lock:
            hit = self._static_cache.get(key)
            if hit is not None and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
                return hit[2], hit[3], hit[4]
        raw = path.read_bytes()
        if transform is not None:
            raw = transform(raw)
        gz_bytes = gzip.compress(raw, compresslevel=5) if (compress and len(raw) >= 1536) else None
        etag = '"' + hashlib.blake2b(raw, digest_size=8).hexdigest() + '"'
        with self._static_cache_lock:
            self._static_cache[key] = (st.st_mtime_ns, st.st_size, raw, gz_bytes, etag)
        return raw, gz_bytes, etag

    def get_regions_asset(self) -> Tuple[bytes, Optional[bytes], str]:
        with self._static_cache_lock:
            if self._regions_cache is not None:
                return self._regions_cache
        raw = json.dumps({"ok": True, "regions": self.region_catalog.list_regions()}, ensure_ascii=False).encode("utf-8")
        gz_bytes = gzip.compress(raw, compresslevel=5) if len(raw) >= 1536 else None
        etag = '"' + hashlib.blake2b(raw, digest_size=8).hexdigest() + '"'
        out = (raw, gz_bytes, etag)
        with self._static_cache_lock:
            self._regions_cache = out
        return out

    def enrich_eu_meta_with_aicon(self, meta: Dict[str, Any], force_refresh: bool = False) -> Dict[str, Any]:
        """Reichert ICON-EU-Metadaten um AICON-Infos (Horizont bis 180h, Cache, AICON-only-Parameter) an."""
        run_id = str(meta.get("run_id") or "")
        aicon_runs: List[str] = []
        try:
            aicon_runs = self.aicon_engine.list_complete_runs(force=force_refresh, limit=aicon_engine.AICON_MAX_AVAILABLE_RUNS)
        except Exception:
            aicon_runs = []
        max_h = self.aicon_engine.get_run_max_hour(run_id) if run_id else 120
        run_dt = icon_d2_engine.parse_run_dt(run_id) if run_id else None
        aicon_hours = []
        if run_dt is not None:
            for h in range(0, max_h + 1, aicon_engine.AICON_STEP_H):
                vdt = run_dt + icon_d2_engine.dt.timedelta(hours=h)
                aicon_hours.append(
                    {
                        "hour": h,
                        "eps_step": False,
                        "time_utc": vdt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "time_local": icon_d2_engine.format_local_dt(vdt, short=False),
                        "time_short": icon_d2_engine.format_local_dt(vdt, short=True),
                    }
                )
        aicon_cached_raw = self.aicon_engine.get_cache_summary(run_id) if run_id else {}
        aicon_cached = {p: v.get("det", []) for p, v in aicon_cached_raw.items()}
        for p in aicon_engine.AICON_ONLY_PARAMS:
            if p not in meta["params"]:
                meta["params"][p] = dict(aicon_engine.AICON_PARAM_CONFIG[p])
            meta["cached"][p] = {"det": aicon_cached.get(p, []), "eps": []}
        meta["aicon"] = {
            "available_runs": aicon_runs,
            "run_available": (run_id in aicon_runs) or any(bool(v) for v in aicon_cached.values()),
            "max_hour": max_h,
            "hours": aicon_hours,
            "utc00_hours": icon_d2_engine.utc00_hours_for_run(run_id, max_h) if run_id else [24, 48, 72, 96, 120],
            "params": list(aicon_engine.AICON_PARAM_CONFIG.keys()),
            "only_params": list(aicon_engine.AICON_ONLY_PARAMS),
            "cached": aicon_cached,
            "preload": self._get_engine_preload_status(self.aicon_engine),
        }
        return meta

    @staticmethod
    def _local_runs_from_inv(inv: Dict[str, Any], limit: int) -> List[str]:
        out: List[str] = []
        for r in inv.get("runs", []):
            slug = r.get("slug", "")
            if len(slug) == 13 and "T" in slug:
                out.append(f"{slug[:4]}-{slug[4:6]}-{slug[6:8]}T{slug[9:11]}:{slug[11:13]}")
                if len(out) >= limit:
                    break
        return out

    def _safe_runs_for_engine(
        self, engine: Any, limit: int, inv: Dict[str, Any], force: bool = False
    ) -> List[str]:
        try:
            return engine.list_complete_runs(force=force, limit=limit)
        except Exception:
            return self._local_runs_from_inv(inv, limit)

    def _collect_available_runs(
        self,
        d2_inv: Dict[str, Any],
        ruc_inv: Dict[str, Any],
        eu_inv: Dict[str, Any],
        aifs_inv: Dict[str, Any],
        aicon_inv: Dict[str, Any],
        ifs_inv: Optional[Dict[str, Any]] = None,
        fast: bool = False,
        force: bool = False,
    ) -> Tuple[List[str], List[str], List[str], List[str], List[str], List[str], bool]:
        ifs_inv_d = ifs_inv or {"runs": []}
        if fast:
            now = time.time()
            any_stale = False
            results: List[List[str]] = []
            for engine, limit, inv in (
                (self.icon_engine, icon_d2_engine.MAX_AVAILABLE_RUNS, d2_inv),
                (self.icon_ruc_engine, icon_ruc_engine.RUC_MAX_AVAILABLE_RUNS, ruc_inv),
                (self.icon_eu_engine, icon_eu_engine.EU_MAX_AVAILABLE_RUNS, eu_inv),
                (self.aifs_engine, aifs_engine.AIFS_MAX_AVAILABLE_RUNS, aifs_inv),
                (self.aicon_engine, aicon_engine.AICON_MAX_AVAILABLE_RUNS, aicon_inv),
                (self.ifs_engine, ifs_engine.IFS_MAX_AVAILABLE_RUNS, ifs_inv_d),
            ):
                cached = list(engine._available_runs)
                checked_at = float(engine._active_run_checked_at)
                if cached:
                    results.append(cached[:limit])
                    if (now - checked_at) >= 300:
                        any_stale = True
                else:
                    results.append(self._local_runs_from_inv(inv, limit))
                    any_stale = True
            return results[0], results[1], results[2], results[3], results[4], results[5], any_stale

        pool = self._shared_pool
        fd = pool.submit(self._safe_runs_for_engine, self.icon_engine, icon_d2_engine.MAX_AVAILABLE_RUNS, d2_inv, force)
        fr = pool.submit(self._safe_runs_for_engine, self.icon_ruc_engine, icon_ruc_engine.RUC_MAX_AVAILABLE_RUNS, ruc_inv, force)
        fe = pool.submit(self._safe_runs_for_engine, self.icon_eu_engine, icon_eu_engine.EU_MAX_AVAILABLE_RUNS, eu_inv, force)
        fa = pool.submit(self._safe_runs_for_engine, self.aifs_engine, aifs_engine.AIFS_MAX_AVAILABLE_RUNS, aifs_inv, force)
        fc = pool.submit(self._safe_runs_for_engine, self.aicon_engine, aicon_engine.AICON_MAX_AVAILABLE_RUNS, aicon_inv, force)
        fi = pool.submit(self._safe_runs_for_engine, self.ifs_engine, ifs_engine.IFS_MAX_AVAILABLE_RUNS, ifs_inv_d, force)
        return fd.result(), fr.result(), fe.result(), fa.result(), fc.result(), fi.result(), False

    def _format_available_runs(
        self,
        d2_raw_runs: List[str],
        ruc_raw_runs: List[str],
        eu_raw_runs: List[str],
        aifs_raw_runs: List[str],
        aicon_raw_runs: List[str],
        d2_sizes: Dict[str, float],
        ruc_sizes: Dict[str, float],
        eu_sizes: Dict[str, float],
        aifs_sizes: Dict[str, float],
        aicon_sizes: Dict[str, float],
        ifs_raw_runs: Optional[List[str]] = None,
        ifs_sizes: Optional[Dict[str, float]] = None,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
        def _fmt_runs(raw_runs: List[str], sizes: Dict[str, float], extra_suffix: Optional[Any] = None) -> List[Dict[str, Any]]:
            out: List[Dict[str, Any]] = []
            for i, r in enumerate(raw_runs):
                sfx = extra_suffix(r, i) if extra_suffix else (" (aktuell)" if i == 0 else "")
                try:
                    dt_r = icon_d2_engine.parse_run_dt(r)
                    lbl = f"{dt_r.strftime('%d.%m. %H')}Z{sfx}"
                except Exception:
                    lbl = f"{r}Z{sfx}"
                out.append(
                    {
                        "run_id": r,
                        "label": lbl,
                        "is_latest": (i == 0),
                        "cached_mb": round(float(sizes.get(icon_d2_engine.run_to_slug(r), 0.0)), 1),
                    }
                )
            return out

        d2_avail = _fmt_runs(d2_raw_runs, d2_sizes)
        ruc_avail = _fmt_runs(ruc_raw_runs, ruc_sizes)
        eu_avail = _fmt_runs(eu_raw_runs, eu_sizes)
        aifs_avail = _fmt_runs(aifs_raw_runs, aifs_sizes)
        aicon_avail = _fmt_runs(
            aicon_raw_runs,
            aicon_sizes,
            extra_suffix=lambda r, i: f" ({self.aicon_engine.get_run_max_hour(r)}h" + (", aktuell)" if i == 0 else ")"),
        )
        ifs_avail = _fmt_runs(
            ifs_raw_runs or [],
            ifs_sizes or {},
            extra_suffix=lambda r, i: f" ({self.ifs_engine.get_run_max_hour(r)}h" + (", aktuell)" if i == 0 else ")"),
        )
        return d2_avail, ruc_avail, eu_avail, aifs_avail, aicon_avail, ifs_avail

    def get_startup_runs(self, force: bool = False) -> Dict[str, Any]:
        ttl = 0.0 if force else 5.0
        d2_inv = self._get_inventory_cached("d2", self.icon_engine.get_cache_inventory, ttl)
        ruc_inv = self._get_inventory_cached("ruc", self.icon_ruc_engine.get_cache_inventory, ttl)
        eu_inv = self._get_inventory_cached("eu", self.icon_eu_engine.get_cache_inventory, ttl)
        aifs_inv = self._get_inventory_cached("aifs", self.aifs_engine.get_cache_inventory, ttl)
        aicon_inv = self._get_inventory_cached("aicon", self.aicon_engine.get_cache_inventory, ttl)
        ifs_inv = self._get_inventory_cached("ifs", self.ifs_engine.get_cache_inventory, ttl)
        d2_sizes = {r["slug"]: r["size_mb"] for r in d2_inv.get("runs", [])}
        ruc_sizes = {r["slug"]: r["size_mb"] for r in ruc_inv.get("runs", [])}
        eu_sizes = {r["slug"]: r["size_mb"] for r in eu_inv.get("runs", [])}
        aifs_sizes = {r["slug"]: r["size_mb"] for r in aifs_inv.get("runs", [])}
        aicon_sizes = {r["slug"]: r["size_mb"] for r in aicon_inv.get("runs", [])}
        ifs_sizes = {r["slug"]: r["size_mb"] for r in ifs_inv.get("runs", [])}
        d2_raw, ruc_raw, eu_raw, aifs_raw, aicon_raw, ifs_raw, _ = self._collect_available_runs(
            d2_inv, ruc_inv, eu_inv, aifs_inv, aicon_inv, ifs_inv=ifs_inv, fast=False, force=force
        )
        d2_avail, ruc_avail, eu_avail, aifs_avail, aicon_avail, ifs_avail = self._format_available_runs(
            d2_raw, ruc_raw, eu_raw, aifs_raw, aicon_raw, d2_sizes, ruc_sizes, eu_sizes, aifs_sizes, aicon_sizes,
            ifs_raw_runs=ifs_raw, ifs_sizes=ifs_sizes,
        )
        return {
            "ok": True,
            "icon_d2": d2_avail,
            "icon_ruc": ruc_avail,
            "icon_eu": eu_avail,
            "aifs": aifs_avail,
            "aicon": aicon_avail,
            "ifs": ifs_avail,
            "runs_stale": False,
        }

    def get_startup_info(self, fast: bool = False) -> Dict[str, Any]:
        ttl = 5.0 if fast else 2.0
        d2_inv = self._get_inventory_cached("d2", self.icon_engine.get_cache_inventory, ttl)
        ruc_inv = self._get_inventory_cached("ruc", self.icon_ruc_engine.get_cache_inventory, ttl)
        eu_inv = self._get_inventory_cached("eu", self.icon_eu_engine.get_cache_inventory, ttl)
        aifs_inv = self._get_inventory_cached("aifs", self.aifs_engine.get_cache_inventory, ttl)
        aicon_inv = self._get_inventory_cached("aicon", self.aicon_engine.get_cache_inventory, ttl)
        ifs_inv = self._get_inventory_cached("ifs", self.ifs_engine.get_cache_inventory, ttl)
        d2_sizes = {r["slug"]: r["size_mb"] for r in d2_inv.get("runs", [])}
        ruc_sizes = {r["slug"]: r["size_mb"] for r in ruc_inv.get("runs", [])}
        eu_sizes = {r["slug"]: r["size_mb"] for r in eu_inv.get("runs", [])}
        aifs_sizes = {r["slug"]: r["size_mb"] for r in aifs_inv.get("runs", [])}
        aicon_sizes = {r["slug"]: r["size_mb"] for r in aicon_inv.get("runs", [])}
        ifs_sizes = {r["slug"]: r["size_mb"] for r in ifs_inv.get("runs", [])}

        if fast:
            d2_raw_runs, ruc_raw_runs, eu_raw_runs, aifs_raw_runs, aicon_raw_runs, ifs_raw_runs, runs_stale = self._collect_available_runs(
                d2_inv, ruc_inv, eu_inv, aifs_inv, aicon_inv, ifs_inv=ifs_inv, fast=True, force=False
            )
            cs_info = self.cloud_sync.get_info(include_manifest=True, force_manifest=False, cached_only=True)
        else:
            pool = self._shared_pool
            fd = pool.submit(self._safe_runs_for_engine, self.icon_engine, icon_d2_engine.MAX_AVAILABLE_RUNS, d2_inv, False)
            fr = pool.submit(self._safe_runs_for_engine, self.icon_ruc_engine, icon_ruc_engine.RUC_MAX_AVAILABLE_RUNS, ruc_inv, False)
            fe = pool.submit(self._safe_runs_for_engine, self.icon_eu_engine, icon_eu_engine.EU_MAX_AVAILABLE_RUNS, eu_inv, False)
            fa = pool.submit(self._safe_runs_for_engine, self.aifs_engine, aifs_engine.AIFS_MAX_AVAILABLE_RUNS, aifs_inv, False)
            fc = pool.submit(self._safe_runs_for_engine, self.aicon_engine, aicon_engine.AICON_MAX_AVAILABLE_RUNS, aicon_inv, False)
            fi = pool.submit(self._safe_runs_for_engine, self.ifs_engine, ifs_engine.IFS_MAX_AVAILABLE_RUNS, ifs_inv, False)
            fcs = pool.submit(self.cloud_sync.get_info, True, False, False)
            d2_raw_runs = fd.result()
            ruc_raw_runs = fr.result()
            eu_raw_runs = fe.result()
            aifs_raw_runs = fa.result()
            aicon_raw_runs = fc.result()
            ifs_raw_runs = fi.result()
            cs_info = fcs.result()
            runs_stale = False

        d2_avail, ruc_avail, eu_avail, aifs_avail, aicon_avail, ifs_avail = self._format_available_runs(
            d2_raw_runs, ruc_raw_runs, eu_raw_runs, aifs_raw_runs, aicon_raw_runs,
            d2_sizes, ruc_sizes, eu_sizes, aifs_sizes, aicon_sizes,
            ifs_raw_runs=ifs_raw_runs, ifs_sizes=ifs_sizes,
        )

        mos_file = self.output_dir / "sichtweiten_karte.html"
        mos_mtime = ""
        mos_size_kb = 0.0
        if mos_file.exists():
            try:
                st = mos_file.stat()
                mos_mtime = icon_d2_engine.format_local_dt(
                    dt.datetime.fromtimestamp(st.st_mtime, tz=dt.timezone.utc), short=True
                )
                mos_size_kb = round(st.st_size / 1024.0, 1)
            except OSError:
                pass
        d2_params = [
            {
                "id": k,
                "label": v["label"],
                "eps_supported": bool(v.get("eps_supported", True)),
            }
            for k, v in icon_d2_engine.PARAM_CONFIG.items()
            if not v.get("derived_from")
        ]
        eu_params = [
            {
                "id": k,
                "label": v["label"],
                "eps_supported": bool(v.get("eps_supported", True)),
            }
            for k, v in icon_eu_engine.EU_PARAM_CONFIG.items()
            if not v.get("derived_from")
        ]
        aifs_params = [
            {
                "id": k,
                "label": v["label"],
                "eps_supported": bool(v.get("eps_supported", True)),
            }
            for k, v in aifs_engine.AIFS_PARAM_CONFIG.items()
            if not v.get("derived_from")
        ]
        ifs_params = [
            {
                "id": k,
                "label": v["label"],
                "eps_supported": bool(v.get("eps_supported", True)),
            }
            for k, v in ifs_engine.IFS_PARAM_CONFIG.items()
            if not v.get("derived_from")
        ]
        aicon_params = [
            {
                "id": k,
                "label": v["label"],
                "eps_supported": False,
            }
            for k, v in aicon_engine.AICON_PARAM_CONFIG.items()
            if not v.get("derived_from")
        ]
        ruc_params = [
            {
                "id": k,
                "label": v["label"],
                "eps_supported": bool(v.get("eps_supported", True)),
            }
            for k, v in icon_ruc_engine.RUC_PARAM_CONFIG.items()
            if not v.get("derived_from")
        ]
        return {
            "ok": True,
            "server_start_id": self.server_start_id,
            "cache_mb": self.icon_engine.get_cache_mb(),
            "max_cache_mb": icon_d2_engine.MAX_CACHE_MB,
            "icon_d2": {
                "inventory": d2_inv,
                "params": d2_params,
                "available_runs": d2_avail,
            },
            "icon_eu": {
                "inventory": eu_inv,
                "params": eu_params,
                "available_runs": eu_avail,
            },
            "aifs": {
                "inventory": aifs_inv,
                "params": aifs_params,
                "available_runs": aifs_avail,
            },
            "ifs": {
                "inventory": ifs_inv,
                "params": ifs_params,
                "available_runs": ifs_avail,
            },
            "aicon": {
                "inventory": aicon_inv,
                "params": aicon_params,
                "available_runs": aicon_avail,
            },
            "icon_ruc": {
                "inventory": ruc_inv,
                "params": ruc_params,
                "available_runs": ruc_avail,
            },
            "mosmix": {
                "exists": mos_file.exists(),
                "mtime_local": mos_mtime,
                "size_kb": mos_size_kb,
                "hours": self.mosmix_hours,
            },
            "preload": self._get_preload_status_snapshot(),
            "runs_stale": runs_stale,
            "cloud_stale": bool(cs_info.get("manifest_stale")),
            "cache_config": icon_d2_engine.load_cache_config(self.base_dir),
            "cloud_sync": cs_info,
            "lan_url": (
                f"http://{lan_ip}:{self.bind_port}/"
                if (self.bind_host in ("0.0.0.0", "::") and (lan_ip := cloud_sync.detect_lan_ip()))
                else ""
            ),
        }

    def apply_auto_prune(self, force_apply: bool = False) -> Dict[str, Any]:
        res = icon_d2_engine.prune_old_runs_if_enabled(self.base_dir, force_apply=force_apply)
        if res.get("removed_count", 0) > 0:
            affected = {str(item).split("/", 1)[0] for item in res.get("removed", [])}
            engine_map = {
                "icon_d2": self.icon_engine,
                "icon_ruc": self.icon_ruc_engine,
                "icon_eu": self.icon_eu_engine,
                "aifs": self.aifs_engine,
                "ifs": self.ifs_engine,
                "aicon": self.aicon_engine,
            }
            for m_key in affected:
                eng = engine_map.get(m_key)
                if eng is not None:
                    try:
                        eng._clear_mem_caches(keep_run_id=getattr(eng, "_active_run", None))
                    except Exception:
                        pass
            icon_d2_engine.invalidate_cache_size(self.base_dir / "cache")
            self._invalidate_inventory_cache()
        return res

    def _on_cloud_sync_complete(self) -> None:
        self.apply_auto_prune()
        icon_d2_engine.invalidate_cache_size(self.base_dir / "cache")
        self._invalidate_inventory_cache()

    def clear_portal_cache(self, body: Dict[str, Any]) -> Dict[str, Any]:
        icon_d2_engine.invalidate_cache_size(self.base_dir / "cache")
        before_mb = self.icon_engine.get_cache_mb()
        d2_res = None
        eu_res = None
        aifs_res = None
        aicon_res = None
        ruc_res = None
        d2_runs = body.get("d2_runs")
        if body.get("d2_all") or body.get("d2_old") or body.get("d2_radar") or (isinstance(d2_runs, list) and d2_runs):
            d2_res = self.icon_engine.clear_cache(
                include_current=bool(body.get("d2_all")),
                only_slugs=d2_runs if (isinstance(d2_runs, list) and d2_runs) else None,
                clear_radar=bool(body.get("d2_radar")),
            )
        eu_runs = body.get("eu_runs")
        if body.get("eu_all") or body.get("eu_old") or (isinstance(eu_runs, list) and eu_runs):
            eu_res = self.icon_eu_engine.clear_cache(
                include_current=bool(body.get("eu_all")),
                only_slugs=eu_runs if (isinstance(eu_runs, list) and eu_runs) else None,
            )
        aifs_runs = body.get("aifs_runs")
        if body.get("aifs_all") or body.get("aifs_old") or (isinstance(aifs_runs, list) and aifs_runs):
            aifs_res = self.aifs_engine.clear_cache(
                include_current=bool(body.get("aifs_all")),
                only_slugs=aifs_runs if (isinstance(aifs_runs, list) and aifs_runs) else None,
            )
        ifs_res = None
        ifs_runs = body.get("ifs_runs")
        if body.get("ifs_all") or body.get("ifs_old") or (isinstance(ifs_runs, list) and ifs_runs):
            ifs_res = self.ifs_engine.clear_cache(
                include_current=bool(body.get("ifs_all")),
                only_slugs=ifs_runs if (isinstance(ifs_runs, list) and ifs_runs) else None,
            )
        aicon_runs = body.get("aicon_runs")
        if body.get("aicon_all") or body.get("aicon_old") or (isinstance(aicon_runs, list) and aicon_runs):
            aicon_res = self.aicon_engine.clear_cache(
                include_current=bool(body.get("aicon_all")),
                only_slugs=aicon_runs if (isinstance(aicon_runs, list) and aicon_runs) else None,
            )
        ruc_runs = body.get("ruc_runs")
        if body.get("ruc_all") or body.get("ruc_old") or (isinstance(ruc_runs, list) and ruc_runs):
            ruc_res = self.icon_ruc_engine.clear_cache(
                include_current=bool(body.get("ruc_all")),
                only_slugs=ruc_runs if (isinstance(ruc_runs, list) and ruc_runs) else None,
            )
        icon_d2_engine.invalidate_cache_size(self.base_dir / "cache")
        self._invalidate_inventory_cache()
        after_mb = self.icon_engine.get_cache_mb()
        return {
            "ok": True,
            "before_mb": before_mb,
            "after_mb": after_mb,
            "freed_mb": max(0.0, round(before_mb - after_mb, 1)),
            "icon_d2": d2_res,
            "icon_ruc": ruc_res,
            "icon_eu": eu_res,
            "aifs": aifs_res,
            "ifs": ifs_res,
            "aicon": aicon_res,
            "info": self.get_startup_info(fast=True),
        }

    def start_portal_preload(self, body: Dict[str, Any]) -> Dict[str, Any]:
        if not self.portal_preload_lock.acquire(blocking=False):
            return {
                "ok": False,
                "error": "Es läuft bereits ein Portal-Vorladevorgang.",
                "status": self._get_preload_status_snapshot(),
            }

        lock_handed_off = False
        try:
            do_mosmix = bool(body.get("mosmix"))
            do_radar = bool(body.get("radar"))
            d2_cfg = body.get("icon_d2") if isinstance(body.get("icon_d2"), dict) else None
            ruc_cfg = body.get("icon_ruc") if isinstance(body.get("icon_ruc"), dict) else None
            eu_cfg = body.get("icon_eu") if isinstance(body.get("icon_eu"), dict) else None
            aifs_cfg = body.get("aifs") if isinstance(body.get("aifs"), dict) else None
            ifs_cfg = body.get("ifs") if isinstance(body.get("ifs"), dict) else None
            aicon_cfg = body.get("aicon") if isinstance(body.get("aicon"), dict) else None

            dwd_stages: List[Tuple[str, Optional[str], Any]] = []
            ecmwf_stages: List[Tuple[str, Optional[str], Any]] = []
            if do_mosmix:
                dwd_stages.append(("MOSMIX Sichtweiten", None, None))
            if do_radar:
                dwd_stages.append(("DWD Live-Radar", None, None))
            model_order = self.cloud_sync.load_config().get("model_order", list(cloud_sync.ALL_MODELS))
            for m_key in model_order:
                if m_key == "icon_d2" and d2_cfg and d2_cfg.get("enabled") and d2_cfg.get("scope"):
                    raw_rids = d2_cfg.get("run_ids")
                    if isinstance(raw_rids, list) and raw_rids:
                        rids = list(dict.fromkeys([str(r) for r in raw_rids if isinstance(r, str) and r]))
                    else:
                        rids = [self.icon_engine.find_latest_complete_run()]
                    for rid in rids:
                        dwd_stages.append((f"ICON-D2 ({rid}Z)", rid, d2_cfg))
                elif m_key == "icon_eu" and eu_cfg and eu_cfg.get("enabled") and eu_cfg.get("scope"):
                    raw_rids = eu_cfg.get("run_ids")
                    if isinstance(raw_rids, list) and raw_rids:
                        rids = list(dict.fromkeys([str(r) for r in raw_rids if isinstance(r, str) and r]))
                    else:
                        rids = [self.icon_eu_engine.find_latest_complete_run()]
                    for rid in rids:
                        dwd_stages.append((f"ICON-EU ({rid}Z)", rid, eu_cfg))
                elif m_key == "aicon" and aicon_cfg and aicon_cfg.get("enabled") and aicon_cfg.get("scope"):
                    raw_rids = aicon_cfg.get("run_ids")
                    if isinstance(raw_rids, list) and raw_rids:
                        rids = list(dict.fromkeys([str(r) for r in raw_rids if isinstance(r, str) and r]))
                    else:
                        rids = [self.aicon_engine.find_latest_complete_run()]
                    for rid in rids:
                        dwd_stages.append((f"DWD AICON ({rid}Z)", rid, aicon_cfg))
                elif m_key == "aifs" and aifs_cfg and aifs_cfg.get("enabled") and aifs_cfg.get("scope"):
                    raw_rids = aifs_cfg.get("run_ids")
                    if isinstance(raw_rids, list) and raw_rids:
                        rids = list(dict.fromkeys([str(r) for r in raw_rids if isinstance(r, str) and r]))
                    else:
                        rids = [self.aifs_engine.find_latest_complete_run()]
                    for rid in rids:
                        ecmwf_stages.append((f"ECMWF AIFS ({rid}Z)", rid, aifs_cfg))
                elif m_key == "ifs" and ifs_cfg and ifs_cfg.get("enabled") and ifs_cfg.get("scope"):
                    raw_rids = ifs_cfg.get("run_ids")
                    if isinstance(raw_rids, list) and raw_rids:
                        rids = list(dict.fromkeys([str(r) for r in raw_rids if isinstance(r, str) and r]))
                    else:
                        rids = [self.ifs_engine.find_latest_complete_run()]
                    for rid in rids:
                        ecmwf_stages.append((f"ECMWF IFS ({rid}Z)", rid, ifs_cfg))

            # ICON-D2-RUC (nur lokal, bewusst nicht Teil der Cloud-/model_order-Liste)
            if ruc_cfg and ruc_cfg.get("enabled") and ruc_cfg.get("scope"):
                raw_rids = ruc_cfg.get("run_ids")
                if isinstance(raw_rids, list) and raw_rids:
                    rids = list(dict.fromkeys([str(r) for r in raw_rids if isinstance(r, str) and r]))
                else:
                    rids = [self.icon_ruc_engine.find_latest_complete_run()]
                for rid in rids:
                    dwd_stages.append((f"ICON-RUC ({rid}Z)", rid, ruc_cfg))

            total_stages = len(dwd_stages) + len(ecmwf_stages)
            if total_stages == 0:
                return {"ok": False, "error": "Keine Datenquellen zum Abrufen ausgewählt."}

            self.portal_preload_cancel.clear()
            self._mosmix_cancel_event.clear()
            with self._preload_status_lock:
                self.portal_preload_status = {
                    "running": True,
                    "cancelled": False,
                    "finished_ok": False,
                    "stage": "Starte…",
                    "stage_idx": 0,
                    "stage_total": total_stages,
                    "detail": "",
                    "sub_done": 0,
                    "sub_total": 0,
                    "elapsed_s": 0.0,
                    "cache_mb": self.icon_engine.get_cache_mb(),
                    "max_cache_mb": icon_d2_engine.MAX_CACHE_MB,
                    "results": [],
                    "error": "",
                }

            def coordinator() -> None:
                t0 = time.time()
                state_lock = threading.Lock()
                results: List[str] = []
                errors: List[str] = []
                completed_stages = 0
                track_state: Dict[str, Dict[str, Any]] = {}

                def _sync_portal_status() -> None:
                    with state_lock:
                        active = [
                            (tname, st)
                            for tname, st in track_state.items()
                            if st.get("active")
                        ]
                        if len(active) > 1:
                            stage_txt = " + ".join(st["label"] for _, st in active) + " (parallel)"
                            detail_parts = []
                            for tname, st in active:
                                d = st.get("detail") or "läuft…"
                                s_tot = int(st.get("sub_total", 0))
                                s_done = int(st.get("sub_done", 0))
                                prog = f" ({s_done}/{s_tot})" if s_tot > 0 else ""
                                detail_parts.append(f"{tname}: {d}{prog}")
                            detail_txt = " | ".join(detail_parts)
                            sub_done = sum(int(st.get("sub_done", 0)) for _, st in active)
                            sub_total = sum(int(st.get("sub_total", 0)) for _, st in active)
                        elif len(active) == 1:
                            _, st = active[0]
                            stage_txt = str(st.get("label", "Läuft…"))
                            detail_txt = str(st.get("detail", ""))
                            sub_done = int(st.get("sub_done", 0))
                            sub_total = int(st.get("sub_total", 0))
                        else:
                            snap = self._get_preload_status_snapshot()
                            stage_txt = str(snap.get("stage", "Läuft…"))
                            detail_txt = str(snap.get("detail", ""))
                            sub_done = 0
                            sub_total = 0

                        stage_idx = min(total_stages, completed_stages + (1 if active else 0))
                    self._update_preload_status(
                        {
                            "stage": stage_txt,
                            "stage_idx": stage_idx,
                            "detail": detail_txt,
                            "sub_done": sub_done,
                            "sub_total": sub_total,
                            "elapsed_s": round(time.time() - t0, 1),
                            "cache_mb": self.icon_engine.get_cache_mb(),
                        }
                    )

                def _set_track(track_name: str, **kwargs: Any) -> None:
                    with state_lock:
                        cur = track_state.setdefault(
                            track_name,
                            {"active": False, "label": "", "detail": "", "sub_done": 0, "sub_total": 0},
                        )
                        cur.update(kwargs)
                    _sync_portal_status()

                def _wait_engine_stage(track_name: str, engine: Any, nice_name: str, run_id: str) -> None:
                    while True:
                        st = self._get_engine_preload_status(engine)
                        _set_track(
                            track_name,
                            detail=st.get("current_item", ""),
                            sub_done=int(st.get("done", 0)),
                            sub_total=int(st.get("total", 0)),
                        )
                        if self.portal_preload_cancel.is_set() and st.get("running"):
                            engine.cancel_preload_job()
                        if not st.get("running"):
                            if st.get("error"):
                                raise RuntimeError(f"{nice_name}: {st['error']}")
                            with state_lock:
                                if st.get("cancelled"):
                                    results.append(f"{nice_name}: abgebrochen")
                                else:
                                    results.append(f"{nice_name} ({run_id}Z): {st.get('done', 0)}/{st.get('total', 0)} fertig")
                            break
                        self.portal_preload_cancel.wait(0.75)

                def _run_stage(track_name: str, label: str, stage_run_id: Optional[str], cfg: Any) -> None:
                    nonlocal completed_stages
                    _set_track(track_name, active=True, label=label, detail="Wird vorbereitet…", sub_done=0, sub_total=0)
                    try:
                        if label == "MOSMIX Sichtweiten":
                            with self.mosmix_lock:
                                self.mosmix_updating = True
                                try:
                                    _set_track(track_name, detail="Aktualisiere Stationen vom DWD…")
                                    res = mosmix.run_update(
                                        script_dir=self.base_dir,
                                        output_dir=self.output_dir,
                                        hours=self.mosmix_hours,
                                        workers=self.workers,
                                        refresh_stations=False,
                                        cancel_event=self._mosmix_cancel_event,
                                    )
                                    with state_lock:
                                        results.append(
                                            f"MOSMIX: {res['ok_count']}/{res['total_count']} Stationen ({res['elapsed_s']} s)"
                                        )
                                except InterruptedError:
                                    with state_lock:
                                        results.append("MOSMIX: abgebrochen")
                                finally:
                                    self.mosmix_updating = False

                        elif label == "DWD Live-Radar":
                            _set_track(track_name, detail="Lade HymecNG-Radarkomposit…")
                            rmeta = self.icon_engine.get_radar_hymecng_meta(force_refresh=True)
                            t_str = rmeta.get("time_short") or rmeta.get("timestamp") or "aktualisiert"
                            with state_lock:
                                results.append(f"Live-Radar: {t_str}")

                        elif label.startswith("ICON-D2") and stage_run_id:
                            res = self.icon_engine.start_preload_job(
                                run_id=stage_run_id,
                                scope=str(cfg.get("scope")),
                                custom_det=cfg.get("custom_det"),
                                custom_eps=cfg.get("custom_eps"),
                                det_step_h=int(cfg.get("det_step_h") or 3),
                                eps_step_h=int(cfg.get("eps_step_h") or 6),
                                gust_fast=bool(cfg.get("gust_fast")),
                            )
                            if not res.get("ok"):
                                raise RuntimeError(f"ICON-D2: {res.get('error', 'Preload konnte nicht starten.')}")
                            _wait_engine_stage(track_name, self.icon_engine, "ICON-D2", stage_run_id)

                        elif label.startswith("ICON-RUC") and stage_run_id:
                            res = self.icon_ruc_engine.start_preload_job(
                                run_id=stage_run_id,
                                scope=str(cfg.get("scope")),
                                custom_det=cfg.get("custom_det"),
                                custom_eps=cfg.get("custom_eps"),
                                det_step_h=int(cfg.get("det_step_h") or 1),
                                eps_step_h=int(cfg.get("eps_step_h") or 3),
                                gust_fast=bool(cfg.get("gust_fast")),
                            )
                            if not res.get("ok"):
                                raise RuntimeError(f"ICON-D2-RUC: {res.get('error', 'Preload konnte nicht starten.')}")
                            _wait_engine_stage(track_name, self.icon_ruc_engine, "ICON-D2-RUC", stage_run_id)

                        elif label.startswith("ICON-EU") and stage_run_id:
                            res = self.icon_eu_engine.start_preload_job(
                                run_id=stage_run_id,
                                scope=str(cfg.get("scope")),
                                custom_det=cfg.get("custom_det"),
                                custom_eps=cfg.get("custom_eps"),
                                det_step_h=int(cfg.get("det_step_h") or 3),
                                eps_step_h=int(cfg.get("eps_step_h") or 6),
                                eps_horizon=str(cfg.get("eps_horizon") or "120h"),
                                gust_fast=bool(cfg.get("gust_fast")),
                            )
                            if not res.get("ok"):
                                raise RuntimeError(f"ICON-EU: {res.get('error', 'Preload konnte nicht starten.')}")
                            _wait_engine_stage(track_name, self.icon_eu_engine, "ICON-EU", stage_run_id)

                        elif label.startswith("ECMWF IFS") and stage_run_id:
                            res = self.ifs_engine.start_preload_job(
                                run_id=stage_run_id,
                                scope=str(cfg.get("scope")),
                                custom_det=cfg.get("custom_det"),
                                custom_eps=cfg.get("custom_eps"),
                                det_step_h=int(cfg.get("det_step_h") or 3),
                                eps_step_h=int(cfg.get("eps_step_h") or 6),
                                eps_horizon=str(cfg.get("eps_horizon") or "240h"),
                                gust_horizon=str(cfg.get("gust_horizon") or "180h"),
                                gust_fast=bool(cfg.get("gust_fast", True)),
                            )
                            if not res.get("ok"):
                                raise RuntimeError(f"ECMWF IFS: {res.get('error', 'Preload konnte nicht starten.')}")
                            _wait_engine_stage(track_name, self.ifs_engine, "ECMWF IFS", stage_run_id)

                        elif label.startswith("ECMWF AIFS") and stage_run_id:
                            res = self.aifs_engine.start_preload_job(
                                run_id=stage_run_id,
                                scope=str(cfg.get("scope")),
                                custom_det=cfg.get("custom_det"),
                                custom_eps=cfg.get("custom_eps"),
                                det_step_h=int(cfg.get("det_step_h") or 6),
                                eps_step_h=int(cfg.get("eps_step_h") or 6),
                                eps_horizon=str(cfg.get("eps_horizon") or "180h"),
                            )
                            if not res.get("ok"):
                                raise RuntimeError(f"ECMWF AIFS: {res.get('error', 'Preload konnte nicht starten.')}")
                            _wait_engine_stage(track_name, self.aifs_engine, "ECMWF AIFS", stage_run_id)

                        elif label.startswith("DWD AICON") and stage_run_id:
                            res = self.aicon_engine.start_preload_job(
                                run_id=stage_run_id,
                                scope=str(cfg.get("scope")),
                                custom_det=cfg.get("custom_det"),
                                det_step_h=int(cfg.get("det_step_h") or 3),
                            )
                            if not res.get("ok"):
                                raise RuntimeError(f"DWD AICON: {res.get('error', 'Preload konnte nicht starten.')}")
                            _wait_engine_stage(track_name, self.aicon_engine, "DWD AICON", stage_run_id)
                    finally:
                        with state_lock:
                            completed_stages += 1
                            if track_name in track_state:
                                track_state[track_name]["active"] = False
                                track_state[track_name]["sub_done"] = 0
                                track_state[track_name]["sub_total"] = 0
                        _sync_portal_status()

                def _run_track(track_name: str, track_stages: List[Tuple[str, Optional[str], Any]]) -> None:
                    for label, stage_run_id, cfg in track_stages:
                        if self.portal_preload_cancel.is_set():
                            break
                        try:
                            _run_stage(track_name, label, stage_run_id, cfg)
                        except Exception as exc:
                            with state_lock:
                                errors.append(str(exc))
                            print(f"[Portal Preload/{track_name}] Fehler in {label}: {exc}", file=sys.stderr, flush=True)

                try:
                    tracks: List[Tuple[str, List[Tuple[str, Optional[str], Any]]]] = []
                    if dwd_stages:
                        tracks.append(("DWD", dwd_stages))
                    if ecmwf_stages:
                        tracks.append(("ECMWF", ecmwf_stages))

                    if len(tracks) == 1:
                        _run_track(tracks[0][0], tracks[0][1])
                    else:
                        print(
                            f"[Portal Preload] Starte DWD ({len(dwd_stages)} Jobs) & ECMWF ({len(ecmwf_stages)} Jobs) parallel",
                            flush=True,
                        )
                        threads = [
                            threading.Thread(target=_run_track, args=(tname, tstages), daemon=True)
                            for tname, tstages in tracks
                        ]
                        for th in threads:
                            th.start()
                        for th in threads:
                            th.join()

                    self._invalidate_inventory_cache()
                    if self.portal_preload_cancel.is_set():
                        self._update_preload_status({
                            "results": results,
                            "cancelled": True,
                            "stage": "Abgebrochen",
                            "detail": "Vorgang wurde abgebrochen.",
                        })
                    elif errors:
                        err_msg = " · ".join(errors)
                        self._update_preload_status({
                            "results": results,
                            "error": err_msg,
                            "stage": "Fehler",
                            "detail": err_msg,
                        })
                    else:
                        self._update_preload_status({
                            "results": results,
                            "finished_ok": True,
                            "stage": "Fertig",
                            "detail": " · ".join(results),
                        })
                except Exception as exc:
                    self._update_preload_status({
                        "error": str(exc),
                        "stage": "Fehler",
                        "detail": str(exc),
                        "results": results,
                    })
                    print(f"[Portal Preload] Fehler: {exc}", file=sys.stderr, flush=True)
                finally:
                    self._update_preload_status({
                        "elapsed_s": round(time.time() - t0, 1),
                        "cache_mb": self.icon_engine.get_cache_mb(),
                        "running": False,
                    })
                    self.portal_preload_lock.release()

            t = threading.Thread(target=coordinator, daemon=True)
            t.start()
            lock_handed_off = True
            return {"ok": True, "status": self._get_preload_status_snapshot()}
        finally:
            if not lock_handed_off:
                self.portal_preload_lock.release()

    def cancel_portal_preload(self) -> Dict[str, Any]:
        self.portal_preload_cancel.set()
        self._mosmix_cancel_event.set()
        for eng in (
            self.icon_engine,
            self.icon_ruc_engine,
            self.icon_eu_engine,
            self.aifs_engine,
            self.ifs_engine,
            self.aicon_engine,
        ):
            if self._get_engine_preload_status(eng).get("running"):
                eng.cancel_preload_job()
        return {"ok": True, "status": self._get_preload_status_snapshot()}

    def load_notes(self) -> List[Dict[str, Any]]:
        with self.notes_lock:
            if not self.notes_path.exists():
                return []
            try:
                data = json.loads(self.notes_path.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    return [n for n in data if isinstance(n, dict)]
            except Exception:
                pass
            return []

    def save_notes(self, raw_notes: Any) -> List[Dict[str, Any]]:
        cleaned: List[Dict[str, Any]] = []
        if isinstance(raw_notes, list):
            for item in raw_notes[:500]:
                if not isinstance(item, dict):
                    continue
                nid = str(item.get("id") or "").strip()[:64]
                if not nid:
                    continue
                cleaned.append(
                    {
                        "id": nid,
                        "title": str(item.get("title") or "")[:300],
                        "content": str(item.get("content") or "")[:100000],
                        "createdAt": str(item.get("createdAt") or "")[:64],
                        "updatedAt": str(item.get("updatedAt") or "")[:64],
                    }
                )
        with self.notes_lock:
            self.notes_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.notes_path.with_name(f"{self.notes_path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
            try:
                tmp.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(tmp, self.notes_path)
            except Exception:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
        return cleaned


_MAX_JSON_BODY_BYTES = 4 * 1024 * 1024
_LOOPBACK_ADDRS = ("127.0.0.1", "::1", "::ffff:127.0.0.1")
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


def _accepts_gzip(header_val: str) -> bool:
    if not header_val:
        return False
    for part in header_val.lower().split(","):
        tok = part.strip()
        if tok == "gzip":
            return True
        if tok.startswith("gzip;"):
            m = re.search(r"q\s*=\s*([0-9.]+)", tok)
            if m:
                try:
                    return float(m.group(1)) > 0.0
                except ValueError:
                    return False
            return True
    return False


def _etag_matches(inm_header: str, etag: str) -> bool:
    if not inm_header or not etag:
        return False
    norm = etag[2:].strip() if etag.startswith("W/") else etag.strip()
    for raw_tok in inm_header.split(","):
        tok = raw_tok.strip()
        if tok == "*":
            return True
        t_norm = tok[2:].strip() if tok.startswith("W/") else tok
        if t_norm == norm:
            return True
    return False


def _json_sanitize_finite(obj: Any) -> Any:
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _json_sanitize_finite(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_json_sanitize_finite(v) for v in obj]
    if isinstance(obj, tuple):
        return [_json_sanitize_finite(v) for v in obj]
    return obj


def _parse_finite_float(raw: str, name: str = "Wert") -> float:
    try:
        v = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Ungültige Zahl für {name}: {raw!r}") from exc
    if not math.isfinite(v):
        raise ValueError(f"Nicht-endlicher Wert für {name}: {raw!r}")
    return v


def _make_png_etag(png_bytes: bytes, extra: str = "") -> str:
    h = hashlib.blake2b(digest_size=8)
    h.update(png_bytes)
    if extra:
        h.update(b"|")
        h.update(extra.encode("utf-8"))
    return '"' + h.hexdigest() + '"'


class PortalRequestHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 20.0

    def __init__(self, *args: Any, portal_state: PortalState, **kwargs: Any) -> None:
        self.state = portal_state
        self._in_keepalive_idle = False
        self._body_consumed = False
        super().__init__(*args, **kwargs)

    def handle(self) -> None:
        try:
            super().handle()
        except (ConnectionResetError, BrokenPipeError, TimeoutError, OSError):
            pass

    def handle_one_request(self) -> None:
        self._in_keepalive_idle = True
        self._body_consumed = False
        self._cached_json_body = None
        try:
            super().handle_one_request()
        finally:
            self._in_keepalive_idle = False
            self._cached_json_body = None

    def parse_request(self) -> bool:
        self._in_keepalive_idle = False
        return super().parse_request()

    def log_error(self, fmt: str, *args: Any) -> None:
        if getattr(self, "_in_keepalive_idle", False) and "timed out" in fmt.lower():
            return
        super().log_error(fmt, *args)

    def _is_loopback_client(self) -> bool:
        addr = self.client_address[0] if self.client_address else ""
        return addr in _LOOPBACK_ADDRS

    def _check_csrf(self, require_loopback: bool = False) -> Optional[Tuple[int, str]]:
        if require_loopback and not self._is_loopback_client():
            return 403, "Dieser Endpunkt ist aus Sicherheitsgründen nur lokal (127.0.0.1/::1) erlaubt."
        sfs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sfs == "cross-site":
            return 403, "Cross-Site-Anfrage abgelehnt (Sec-Fetch-Site)."
        origin = (self.headers.get("Origin") or "").strip()
        if origin:
            if origin.lower() == "null":
                return 403, "Anfrage mit leerer Origin abgelehnt."
            o_parsed = urllib.parse.urlsplit(origin)
            o_host = (o_parsed.hostname or "").lower()
            host_hdr = (self.headers.get("Host") or "").strip()
            h_parsed = urllib.parse.urlsplit(f"http://{host_hdr}") if host_hdr else None
            h_host = (h_parsed.hostname or "").lower() if h_parsed else ""
            same_host = bool(o_host and h_host and o_host == h_host)
            both_loopback = (o_host in _LOOPBACK_HOSTS and h_host in _LOOPBACK_HOSTS)
            if not (same_host or both_loopback):
                return 403, f"Fremde Origin abgelehnt: {o_host or origin}"
        ct = (self.headers.get("Content-Type") or "").strip().lower()
        if not ct.startswith("application/json"):
            return 403, "Content-Type: application/json erforderlich."
        return None

    def _drain_request_body(self) -> None:
        if self._body_consumed:
            return
        self._body_consumed = True
        raw_len = self.headers.get("Content-Length")
        if not raw_len:
            return
        try:
            remaining = int(raw_len)
        except ValueError:
            self.close_connection = True
            return
        if remaining <= 0:
            return
        if remaining > _MAX_JSON_BODY_BYTES:
            self.close_connection = True
            return
        while remaining > 0:
            chunk = self.rfile.read(min(65536, remaining))
            if not chunk:
                break
            remaining -= len(chunk)

    def _send_bytes(
        self,
        status: int,
        raw: bytes,
        content_type: str,
        extra_headers: Optional[Dict[str, str]] = None,
        cache_control: str = "no-store",
        etag: Optional[str] = None,
        compressible: bool = False,
        precompressed_gz: Optional[bytes] = None,
        gz_level: int = 5,
        head_only: Optional[bool] = None,
    ) -> None:
        is_head = bool(getattr(self, "_head_only", False)) if head_only is None else bool(head_only)
        if etag and status == 200:
            inm = self.headers.get("If-None-Match", "")
            if inm and _etag_matches(inm, etag):
                self.send_response(304)
                self.send_header("Cache-Control", cache_control)
                self.send_header("ETag", etag)
                if compressible:
                    self.send_header("Vary", "Accept-Encoding")
                if extra_headers:
                    for k, v in extra_headers.items():
                        self.send_header(k, v)
                self.end_headers()
                return

        payload = raw
        use_gz = False
        if compressible and len(raw) >= 1536 and _accepts_gzip(self.headers.get("Accept-Encoding", "")):
            payload = precompressed_gz if precompressed_gz is not None else gzip.compress(raw, compresslevel=gz_level)
            use_gz = True

        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", cache_control)
        if etag:
            self.send_header("ETag", etag)
        if compressible:
            self.send_header("Vary", "Accept-Encoding")
        if use_gz:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(payload)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        if not is_head:
            try:
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _send_json(
        self,
        status: int,
        data: Dict[str, Any],
        cache_control: str = "no-store",
        head_only: Optional[bool] = None,
    ) -> None:
        safe = _json_sanitize_finite(data)
        raw = json.dumps(safe, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        self._send_bytes(
            status,
            raw,
            "application/json; charset=utf-8",
            cache_control=cache_control,
            compressible=True,
            gz_level=1,
            head_only=head_only,
        )

    def _read_json_body(self) -> Dict[str, Any]:
        cached = getattr(self, "_cached_json_body", None)
        if cached is not None:
            return cached
        self._body_consumed = True
        raw_len = self.headers.get("Content-Length") or "0"
        try:
            length = int(raw_len)
        except ValueError as exc:
            self.close_connection = True
            raise ValueError("Ungültige Content-Length.") from exc
        if length < 0:
            self.close_connection = True
            raise ValueError("Ungültige Content-Length.")
        if length > _MAX_JSON_BODY_BYTES:
            self.close_connection = True
            raise ValueError("Request-Body überschreitet das Limit von 4 MB.")
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        if len(raw) < length:
            raise ValueError("Unvollständiger Request-Body.")
        try:
            obj = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise ValueError("Ungültiger JSON-Body.") from exc
        if not isinstance(obj, dict):
            raise ValueError("JSON-Body muss ein Objekt ({...}) sein.")
        return obj

    def do_HEAD(self) -> None:
        self._head_only = True
        try:
            self.do_GET()
        finally:
            self._head_only = False

    def do_GET(self) -> None:
        head_only = bool(getattr(self, "_head_only", False))
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        def q(name: str, default: str = "") -> str:
            vals = qs.get(name)
            return vals[0] if vals else default

        def _inject_startup_script(raw: bytes) -> bytes:
            out = raw
            theme_css_link = b'<link rel="stylesheet" href="/api/portal/theme.css">'
            theme_script = (
                b'<script>(function(){try{if(localStorage.getItem("portal_theme")==="dark")'
                b'document.documentElement.classList.add("dark-mode");}catch(e){}})();</script>'
            )
            inject_head = b""
            if b"/api/portal/theme.css" not in out:
                inject_head += theme_css_link + b"\n"
            if b"portal_theme" not in out:
                inject_head += theme_script + b"\n"
            if inject_head:
                h_idx = out.lower().find(b"</head>")
                if h_idx != -1:
                    out = out[:h_idx] + inject_head + out[h_idx:]
            tag = b'<script src="/api/portal/startup-assistant.js" defer></script>'
            if tag not in out:
                idx = out.lower().rfind(b"</body>")
                if idx != -1:
                    out = out[:idx] + tag + b"\n" + out[idx:]
                else:
                    out = out + b"\n" + tag
            return out

        def _send_relief(eng: Any, bbox: Optional[Tuple[float, float, float, float]], out_w: int) -> None:
            r_etag = eng.relief_etag(bbox=bbox, out_w=out_w)
            inm = self.headers.get("If-None-Match", "")
            if inm and _etag_matches(inm, r_etag):
                self._send_bytes(
                    200, b"", "image/png", cache_control="public, max-age=86400", etag=r_etag, head_only=head_only
                )
                return
            png_bytes, r_etag = eng.render_relief_png_with_etag(bbox=bbox, out_w=out_w)
            self._send_bytes(
                200, png_bytes, "image/png", cache_control="public, max-age=86400", etag=r_etag, head_only=head_only
            )

        # --- HTML-Seiten ---
        if path in ("/", "/icon-d2", "/icon-d2/"):
            tpl = self.state.templates_dir / "icon_d2_view.html"
            if not tpl.exists():
                self._send_json(404, {"ok": False, "error": "templates/icon_d2_view.html fehlt."})
                return
            raw, gz, etag = self.state.get_static_asset(tpl, transform=_inject_startup_script, compress=True)
            self._send_bytes(200, raw, "text/html; charset=utf-8", cache_control="no-cache", etag=etag, compressible=True, precompressed_gz=gz)
            return

        if path in ("/icon-ruc", "/icon-ruc/"):
            tpl = self.state.templates_dir / "icon_d2_view.html"
            if not tpl.exists():
                self._send_json(404, {"ok": False, "error": "templates/icon_d2_view.html fehlt."})
                return

            def _inject_ruc_view(content: bytes) -> bytes:
                out = content
                out = out.replace(
                    b"<title>ICON-D2 Deutschland \xe2\x80\x93 Wetter-Prognose (Hauptlauf &amp; Ensemble)</title>",
                    b"<title>ICON-D2-RUC Deutschland \xe2\x80\x93 Kurzfrist-Prognose (27h)</title>",
                )
                out = out.replace(
                    b"<h1>ICON-D2 Deutschland \xe2\x80\x93 Modellprognose (Hauptlauf &amp; 20 EPS-Member)</h1>",
                    b"<h1>ICON-D2-RUC Deutschland \xe2\x80\x93 Kurzfrist-Prognose (Hauptlauf &amp; 20 EPS-Member)</h1>",
                )
                out = out.replace(
                    b'<a href="/icon-d2" class="active">ICON-D2 <span class="nav-tag">48h</span></a>',
                    b'<a href="/icon-d2">ICON-D2 <span class="nav-tag">48h</span></a>',
                )
                out = out.replace(
                    b'<a href="/icon-ruc">ICON-RUC <span class="nav-tag">27h</span></a>',
                    b'<a href="/icon-ruc" class="active">ICON-RUC <span class="nav-tag">27h</span></a>',
                )
                out = out.replace(
                    b'<script src="/api/portal/run-compare.js"></script>',
                    b'<script>window.__PORTAL_MODEL__="icon-ruc";</script>\n<script src="/api/portal/run-compare.js"></script>',
                )
                return _inject_startup_script(out)

            raw, gz, etag = self.state.get_static_asset(
                tpl, transform=_inject_ruc_view, compress=True, cache_variant="icon-ruc"
            )
            self._send_bytes(200, raw, "text/html; charset=utf-8", cache_control="no-cache", etag=etag, compressible=True, precompressed_gz=gz)
            return

        if path in ("/icon-eu", "/icon-eu/"):
            tpl = self.state.templates_dir / "icon_eu_view.html"
            if not tpl.exists():
                self._send_json(404, {"ok": False, "error": "templates/icon_eu_view.html fehlt."})
                return
            raw, gz, etag = self.state.get_static_asset(tpl, transform=_inject_startup_script, compress=True)
            self._send_bytes(200, raw, "text/html; charset=utf-8", cache_control="no-cache", etag=etag, compressible=True, precompressed_gz=gz)
            return

        if path in ("/aifs", "/aifs/"):
            tpl = self.state.templates_dir / "aifs_view.html"
            if not tpl.exists():
                self._send_json(404, {"ok": False, "error": "templates/aifs_view.html fehlt."})
                return
            raw, gz, etag = self.state.get_static_asset(tpl, transform=_inject_startup_script, compress=True)
            self._send_bytes(200, raw, "text/html; charset=utf-8", cache_control="no-cache", etag=etag, compressible=True, precompressed_gz=gz)
            return

        if path in ("/ifs", "/ifs/"):
            tpl = self.state.templates_dir / "ifs_view.html"
            if not tpl.exists():
                self._send_json(404, {"ok": False, "error": "templates/ifs_view.html fehlt."})
                return
            raw, gz, etag = self.state.get_static_asset(tpl, transform=_inject_startup_script, compress=True)
            self._send_bytes(200, raw, "text/html; charset=utf-8", cache_control="no-cache", etag=etag, compressible=True, precompressed_gz=gz)
            return

        if path in ("/aicon", "/aicon/"):
            self.send_response(302)
            self.send_header("Location", "/icon-eu?mode=aicon")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if path in ("/mosmix", "/mosmix/", "/sichtweiten_karte.html"):
            html_file = self.state.output_dir / "sichtweiten_karte.html"
            if not html_file.exists():
                self._send_json(
                    404,
                    {"ok": False, "error": "output/sichtweiten_karte.html wurde noch nicht erzeugt."},
                )
                return
            raw, gz, etag = self.state.get_static_asset(html_file, transform=_inject_startup_script, compress=True)
            self._send_bytes(200, raw, "text/html; charset=utf-8", cache_control="no-cache", etag=etag, compressible=True, precompressed_gz=gz)
            return

        if path in ("/notizen", "/notizen/"):
            tpl = self.state.templates_dir / "notes_view.html"
            if not tpl.exists():
                self._send_json(404, {"ok": False, "error": "templates/notes_view.html fehlt."})
                return
            raw, gz, etag = self.state.get_static_asset(tpl, transform=_inject_startup_script, compress=True)
            self._send_bytes(200, raw, "text/html; charset=utf-8", cache_control="no-cache", etag=etag, compressible=True, precompressed_gz=gz)
            return

        if path == "/api/portal/notes":
            self._send_json(200, {"ok": True, "notes": self.state.load_notes()})
            return

        # --- Portal Start-Assistent API ---
        if path == "/api/portal/theme.css":
            css_file = self.state.templates_dir / "theme.css"
            if not css_file.exists():
                self._send_bytes(200, b"", "text/css; charset=utf-8", cache_control="no-cache", head_only=head_only)
                return
            raw, gz, etag = self.state.get_static_asset(css_file, compress=True)
            self._send_bytes(
                200, raw, "text/css; charset=utf-8",
                cache_control="no-cache", etag=etag, compressible=True, precompressed_gz=gz, head_only=head_only,
            )
            return

        if path == "/api/portal/status-lite":
            self._send_json(200, self.state.get_status_lite(), head_only=head_only)
            return

        if path == "/api/portal/startup-assistant.js":
            js_file = self.state.templates_dir / "startup_assistant.js"
            if not js_file.exists():
                self._send_json(404, {"ok": False, "error": "templates/startup_assistant.js fehlt."}, head_only=head_only)
                return
            raw, gz, etag = self.state.get_static_asset(js_file, compress=True)
            self._send_bytes(200, raw, "application/javascript; charset=utf-8", cache_control="no-cache", etag=etag, compressible=True, precompressed_gz=gz, head_only=head_only)
            return

        if path == "/api/portal/run-compare.js":
            js_file = self.state.templates_dir / "run_compare.js"
            if not js_file.exists():
                self._send_json(404, {"ok": False, "error": "templates/run_compare.js fehlt."})
                return
            raw, gz, etag = self.state.get_static_asset(js_file, compress=True)
            self._send_bytes(200, raw, "application/javascript; charset=utf-8", cache_control="no-cache", etag=etag, compressible=True, precompressed_gz=gz)
            return

        if path == "/api/portal/region-stats.js":
            js_file = self.state.templates_dir / "region_stats.js"
            if not js_file.exists():
                self._send_json(404, {"ok": False, "error": "templates/region_stats.js fehlt."})
                return
            raw, gz, etag = self.state.get_static_asset(js_file, compress=True)
            self._send_bytes(200, raw, "application/javascript; charset=utf-8", cache_control="no-cache", etag=etag, compressible=True, precompressed_gz=gz)
            return

        if path == "/api/portal/regions":
            raw, gz, etag = self.state.get_regions_asset()
            self._send_bytes(200, raw, "application/json; charset=utf-8", cache_control="public, max-age=86400", etag=etag, compressible=True, precompressed_gz=gz)
            return

        if path == "/api/portal/startup-info":
            fast = q("fast") in ("1", "true", "yes")
            self._send_json(200, self.state.get_startup_info(fast=fast))
            return

        if path == "/api/portal/startup-runs":
            force = q("refresh") in ("1", "true", "yes")
            self._send_json(200, self.state.get_startup_runs(force=force))
            return

        if path == "/api/portal/preload-status":
            self._send_json(200, self.state._get_preload_status_snapshot(), head_only=head_only)
            return

        if path == "/api/portal/cloud-sync/status":
            st = self.state.cloud_sync.get_status() if hasattr(self.state.cloud_sync, "get_status") else dict(self.state.cloud_sync.status)
            st["cache_mb"] = self.state.icon_engine.get_cache_mb()
            st["max_cache_mb"] = icon_d2_engine.MAX_CACHE_MB
            self._send_json(200, {"ok": True, "status": st}, head_only=head_only)
            return

        if path == "/api/portal/cloud-sync/info":
            force = q("refresh") in ("1", "true", "yes")
            self._send_json(
                200,
                {"ok": True, **self.state.cloud_sync.get_info(include_manifest=True, force_manifest=force)},
            )
            return

        if path == "/api/portal/cloud-sync/github-status":
            force = q("refresh") in ("1", "true", "yes")
            run_id = q("run_id") or None
            self._send_json(
                200,
                {"ok": True, **self.state.cloud_sync.get_github_actions_status(force=force, run_id=run_id)},
            )
            return

        # --- MOSMIX API ---
        if path == "/api/health":
            self._send_json(
                200,
                {
                    "ok": True,
                    "portal": True,
                    "code_sig": SERVER_CODE_SIG,
                    "updating": self.state.mosmix_updating,
                    "hours": self.state.mosmix_hours,
                },
            )
            return

        # --- ICON-D2 & ICON-D2-RUC API ---
        d2_is_ruc = path.startswith("/api/icon-ruc/")
        d2_path = path.replace("/api/icon-ruc/", "/api/icon-d2/", 1) if d2_is_ruc else path
        d2_eng = self.state.icon_ruc_engine if d2_is_ruc else self.state.icon_engine
        d2_model = "icon-ruc" if d2_is_ruc else "icon-d2"
        d2_def_param = "tot_prec" if d2_is_ruc else "t2m"
        d2_def_hour = "6" if d2_is_ruc else "24"
        d2_log_label = "ICON-D2-RUC" if d2_is_ruc else "ICON-D2"
        try:
            if d2_path == "/api/icon-d2/meta":
                force = q("refresh") in ("1", "true", "yes")
                run_id = q("run") or None
                gust_fast = q("gust_fast") in ("1", "true", "yes")
                self._send_json(
                    200,
                    d2_eng.get_meta(force_run_refresh=force, run_id=run_id, gust_fast=gust_fast),
                )
                return

            if d2_path == "/api/icon-d2/borders.geo.json":
                borders_file = d2_eng.borders_path
                if not borders_file.exists():
                    self._send_json(404, {"ok": False, "error": "bundeslaender_de.geo.json fehlt."})
                    return
                raw, gz, etag = self.state.get_static_asset(borders_file, compress=True)
                self._send_bytes(200, raw, "application/json; charset=utf-8", cache_control="public, max-age=86400", etag=etag, compressible=True, precompressed_gz=gz)
                return

            if d2_path == "/api/icon-d2/counties.geo.json":
                counties_file = d2_eng.counties_path
                if not counties_file.exists():
                    self._send_json(404, {"ok": False, "error": "landkreise_de.geo.json fehlt."})
                    return
                raw, gz, etag = self.state.get_static_asset(counties_file, compress=True)
                self._send_bytes(200, raw, "application/json; charset=utf-8", cache_control="public, max-age=86400", etag=etag, compressible=True, precompressed_gz=gz)
                return

            if d2_path == "/api/icon-d2/autobahns.geo.json":
                autobahns_file = d2_eng.autobahns_path
                if not autobahns_file.exists():
                    self._send_json(404, {"ok": False, "error": "autobahnen_de.geo.json fehlt."})
                    return
                raw, gz, etag = self.state.get_static_asset(autobahns_file, compress=True)
                self._send_bytes(200, raw, "application/json; charset=utf-8", cache_control="public, max-age=86400", etag=etag, compressible=True, precompressed_gz=gz)
                return

            if d2_path == "/api/icon-d2/rivers.geo.json":
                rivers_file = d2_eng.rivers_path
                if not rivers_file.exists():
                    self._send_json(404, {"ok": False, "error": "fluesse_de.geo.json fehlt."})
                    return
                raw, gz, etag = self.state.get_static_asset(rivers_file, compress=True)
                self._send_bytes(200, raw, "application/json; charset=utf-8", cache_control="public, max-age=86400", etag=etag, compressible=True, precompressed_gz=gz)
                return

            def _parse_bbox_query() -> Tuple[Optional[Tuple[float, float, float, float]], int]:
                lat_lo = q("lat_min", "")
                lat_hi = q("lat_max", "")
                lon_lo = q("lon_min", "")
                lon_hi = q("lon_max", "")
                w_raw = q("w", "")
                out_w = int(w_raw) if w_raw != "" else 1000
                if lat_lo != "" and lat_hi != "" and lon_lo != "" and lon_hi != "":
                    return (
                        _parse_finite_float(lat_lo, "lat_min"),
                        _parse_finite_float(lat_hi, "lat_max"),
                        _parse_finite_float(lon_lo, "lon_min"),
                        _parse_finite_float(lon_hi, "lon_max"),
                    ), out_w
                return None, out_w

            def _parse_mean_runs(base_rid: str) -> List[str]:
                raw = q("mean_runs", "").strip()
                if not raw:
                    return []
                out_runs: List[str] = []
                for part in raw.split(","):
                    p = part.strip()
                    if p and p != base_rid and p not in out_runs and len(out_runs) < 4:
                        out_runs.append(p)
                return out_runs

            def _parse_merge_runs(base_rid: str) -> List[str]:
                raw = q("merge_runs", "").strip()
                if not raw:
                    return []
                out_runs: List[str] = []
                for part in raw.split(","):
                    p = part.strip()
                    if p and p != base_rid and p not in out_runs and len(out_runs) < 4:
                        out_runs.append(p)
                return out_runs

            def _parse_contour_scale() -> float:
                raw = q("cscale", "1.0").strip()
                try:
                    val = float(raw)
                    return max(0.5, min(2.5, val)) if math.isfinite(val) else 1.0
                except (TypeError, ValueError):
                    return 1.0

            if d2_path == "/api/icon-d2/base-relief.png":
                bbox, out_w = _parse_bbox_query()
                _send_relief(d2_eng, bbox, out_w)
                return

            if d2_path == "/api/icon-d2/radar-hymecng/meta":
                force = q("refresh") in ("1", "true", "yes")
                self._send_json(200, d2_eng.get_radar_hymecng_meta(force_refresh=force), head_only=head_only)
                return

            if d2_path == "/api/icon-d2/radar-hymecng.png":
                bbox, out_w = _parse_bbox_query()
                force = q("refresh") in ("1", "true", "yes")
                png_bytes, rmeta = d2_eng.render_radar_hymecng_png(
                    bbox=bbox, out_w=out_w, force_refresh=force
                )
                rmeta_enc = urllib.parse.quote(json.dumps(rmeta, ensure_ascii=False))
                r_etag = _make_png_etag(png_bytes, str(rmeta.get("timestamp") or ""))
                self._send_bytes(
                    200,
                    png_bytes,
                    "image/png",
                    extra_headers={"X-Radar-Meta-JSON": rmeta_enc},
                    cache_control=("no-store" if force else "private, max-age=60"),
                    etag=r_etag,
                    head_only=head_only,
                )
                return

            if d2_path == "/api/icon-d2/preload-status":
                run_id = q("run") or d2_eng.find_latest_complete_run()
                gust_fast = q("gust_fast") in ("1", "true", "yes")
                self._send_json(200, d2_eng.get_preload_status(run_id, gust_fast=gust_fast))
                return

            if d2_path == "/api/icon-d2/contours.png":
                run_id = q("run") or d2_eng.find_latest_complete_run()
                ref_run = q("ref_run", "").strip()
                mean_runs = _parse_mean_runs(run_id)
                merge_runs = _parse_merge_runs(run_id)
                cscale = _parse_contour_scale()
                param = q("param", d2_def_param)
                hour = int(q("hour", d2_def_hour))
                mode = q("mode", "det")
                gust_fast = q("gust_fast") in ("1", "true", "yes")
                bbox, out_w = _parse_bbox_query()
                if merge_runs:
                    thr_raw = q("threshold", "")
                    threshold = _parse_finite_float(thr_raw, "threshold") if thr_raw != "" else None
                    op = q("op", "ge")
                    png_bytes = d2_eng.render_merged_contours_png(
                        run_id=run_id,
                        merge_run_ids=merge_runs,
                        param=param,
                        hour=hour,
                        mode=mode,
                        threshold=threshold,
                        op=op,
                        bbox=bbox,
                        out_w=out_w,
                        gust_fast=gust_fast,
                        scale=cscale,
                    )
                elif mean_runs:
                    thr_raw = q("threshold", "")
                    threshold = _parse_finite_float(thr_raw, "threshold") if thr_raw != "" else None
                    op = q("op", "ge")
                    png_bytes = d2_eng.render_mean_contours_png(
                        run_id=run_id,
                        ref_run_ids=mean_runs,
                        param=param,
                        hour=hour,
                        mode=mode,
                        threshold=threshold,
                        op=op,
                        bbox=bbox,
                        out_w=out_w,
                        gust_fast=gust_fast,
                        scale=cscale,
                    )
                elif ref_run and ref_run != run_id:
                    thr_raw = q("threshold", "")
                    threshold = _parse_finite_float(thr_raw, "threshold") if thr_raw != "" else None
                    op = q("op", "ge")
                    png_bytes = d2_eng.render_diff_contours_png(
                        run_id=run_id,
                        ref_run_id=ref_run,
                        param=param,
                        hour=hour,
                        mode=mode,
                        threshold=threshold,
                        op=op,
                        bbox=bbox,
                        out_w=out_w,
                        gust_fast=gust_fast,
                        scale=cscale,
                    )
                else:
                    png_bytes = d2_eng.render_contours_png(
                        run_id=run_id,
                        param=param,
                        hour=hour,
                        mode=mode,
                        bbox=bbox,
                        out_w=out_w,
                        gust_fast=gust_fast,
                        scale=cscale,
                    )
                is_gust_eps = (param.startswith("gust") or param.startswith("vmax")) and mode.startswith("eps")
                cc_contours = "private, max-age=3600" if (q("run") and not is_gust_eps) else "no-store"
                self._send_bytes(200, png_bytes, "image/png", cache_control=cc_contours, etag=_make_png_etag(png_bytes), head_only=head_only)
                return

            if d2_path == "/api/icon-d2/layer.png":
                run_id = q("run") or d2_eng.find_latest_complete_run()
                ref_run = q("ref_run", "").strip()
                mean_runs = _parse_mean_runs(run_id)
                merge_runs = _parse_merge_runs(run_id)
                param = q("param", d2_def_param)
                hour = int(q("hour", d2_def_hour))
                mode = q("mode", "det")
                gust_fast = q("gust_fast") in ("1", "true", "yes")
                thr_raw = q("threshold", "")
                threshold = _parse_finite_float(thr_raw, "threshold") if thr_raw != "" else None
                op = q("op", "ge")
                vmin_raw = q("vmin", "")
                vmax_raw = q("vmax", "")
                cutoff_raw = q("cutoff", "")
                step_raw = q("step", "")
                vmin = _parse_finite_float(vmin_raw, "vmin") if vmin_raw != "" else None
                vmax = _parse_finite_float(vmax_raw, "vmax") if vmax_raw != "" else None
                cutoff = _parse_finite_float(cutoff_raw, "cutoff") if cutoff_raw != "" else None
                step = _parse_finite_float(step_raw, "step") if step_raw not in ("", "0") else None
                palette = q("palette", "default") or "default"
                bbox, out_w = _parse_bbox_query()
                if merge_runs:
                    png_bytes, legend = d2_eng.render_merged_overlay_png(
                        run_id=run_id,
                        merge_run_ids=merge_runs,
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
                        bbox=bbox,
                        out_w=out_w,
                        gust_fast=gust_fast,
                    )
                elif mean_runs:
                    png_bytes, legend = d2_eng.render_mean_overlay_png(
                        run_id=run_id,
                        ref_run_ids=mean_runs,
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
                        bbox=bbox,
                        out_w=out_w,
                        gust_fast=gust_fast,
                    )
                elif ref_run and ref_run != run_id:
                    png_bytes, legend = d2_eng.render_diff_overlay_png(
                        run_id=run_id,
                        ref_run_id=ref_run,
                        param=param,
                        hour=hour,
                        mode=mode,
                        threshold=threshold,
                        op=op,
                        vmin=vmin,
                        vmax=vmax,
                        cutoff=cutoff,
                        palette=palette,
                        bbox=bbox,
                        out_w=out_w,
                        gust_fast=gust_fast,
                    )
                else:
                    png_bytes, legend = d2_eng.render_overlay_png(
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
                        bbox=bbox,
                        out_w=out_w,
                        gust_fast=gust_fast,
                    )
                leg_enc = urllib.parse.quote(json.dumps(legend, ensure_ascii=False))
                cc_layer = "private, max-age=3600" if (q("run") and not legend.get("gust_fast_used")) else "no-store"
                self._send_bytes(
                    200,
                    png_bytes,
                    "image/png",
                    extra_headers={"X-Legend-JSON": leg_enc},
                    cache_control=cc_layer,
                    etag=_make_png_etag(png_bytes, leg_enc),
                    head_only=head_only,
                )
                return

            if d2_path == "/api/icon-d2/region-stats":
                run_id = q("run") or d2_eng.find_latest_complete_run()
                param = q("param", d2_def_param)
                hour = int(q("hour", d2_def_hour))
                mode = q("mode", "det")
                region_id = q("region", "DE-ST") or "DE-ST"
                thr_raw = q("threshold", "")
                threshold = _parse_finite_float(thr_raw, "threshold") if thr_raw != "" else None
                op = q("op", "ge")
                gust_fast = q("gust_fast") in ("1", "true", "yes")
                skip_ts = q("skip_ts") in ("1", "true", "yes")
                ref_run = q("ref_run", "").strip()
                mean_runs = _parse_mean_runs(run_id)
                merge_runs = _parse_merge_runs(run_id)
                bbox, _ow = _parse_bbox_query()
                data = region_stats.compute_region_stats(
                    catalog=self.state.region_catalog,
                    model=d2_model,
                    engine=d2_eng,
                    run_id=run_id,
                    param=param,
                    hour=hour,
                    mode=mode,
                    region_id=region_id,
                    threshold=threshold,
                    op=op,
                    gust_fast=gust_fast,
                    ref_run=ref_run,
                    mean_runs=mean_runs,
                    merge_runs=merge_runs,
                    custom_bbox=bbox,
                    skip_ts=skip_ts,
                )
                self._send_json(200, data)
                return

            if d2_path == "/api/icon-d2/region-compare":
                run_id = q("run") or d2_eng.find_latest_complete_run()
                compare_raw = q("compare_runs", "")
                compare_runs = [x.strip() for x in compare_raw.split(",") if x.strip()][:4]
                param = q("param", d2_def_param)
                hour = int(q("hour", d2_def_hour))
                region_id = q("region", "DE-ST") or "DE-ST"
                thr_raw = q("threshold", "")
                threshold = _parse_finite_float(thr_raw, "threshold") if thr_raw != "" else None
                op = q("op", "ge")
                gust_fast = q("gust_fast") in ("1", "true", "yes")
                include_prob = q("prob", "1") not in ("0", "false", "no")
                bbox, _ow = _parse_bbox_query()
                data = region_stats.compute_region_compare(
                    catalog=self.state.region_catalog,
                    model=d2_model,
                    engine=d2_eng,
                    run_id=run_id,
                    compare_runs=compare_runs,
                    param=param,
                    hour=hour,
                    region_id=region_id,
                    threshold=threshold,
                    op=op,
                    gust_fast=gust_fast,
                    include_prob=include_prob,
                    custom_bbox=bbox,
                )
                self._send_json(200, data)
                return

            # --- ICON-EU API (inkl. integriertem DWD AICON) ---
            if path == "/api/icon-eu/meta":
                force = q("refresh") in ("1", "true", "yes")
                run_id = q("run") or None
                gust_fast = q("gust_fast") in ("1", "true", "yes")
                meta = self.state.icon_eu_engine.get_meta(force_run_refresh=force, run_id=run_id, gust_fast=gust_fast)
                self._send_json(200, self.state.enrich_eu_meta_with_aicon(meta, force_refresh=force))
                return

            if path == "/api/icon-eu/borders.geo.json":
                f = self.state.icon_eu_engine.borders_path
                if not f.exists():
                    self._send_json(404, {"ok": False, "error": "europe_borders.geo.json fehlt."})
                    return
                raw, gz, etag = self.state.get_static_asset(f, compress=True)
                self._send_bytes(200, raw, "application/json; charset=utf-8", cache_control="public, max-age=86400", etag=etag, compressible=True, precompressed_gz=gz)
                return

            if path == "/api/icon-eu/de-states.geo.json":
                f = self.state.icon_eu_engine.de_states_path
                if not f.exists():
                    self._send_json(404, {"ok": False, "error": "bundeslaender_de.geo.json fehlt."})
                    return
                raw, gz, etag = self.state.get_static_asset(f, compress=True)
                self._send_bytes(200, raw, "application/json; charset=utf-8", cache_control="public, max-age=86400", etag=etag, compressible=True, precompressed_gz=gz)
                return

            if path == "/api/icon-eu/base-relief.png":
                bbox, out_w = _parse_bbox_query()
                _send_relief(self.state.icon_eu_engine, bbox, out_w)
                return

            if path == "/api/icon-eu/preload-status":
                run_id = q("run") or self.state.icon_eu_engine.find_latest_complete_run()
                gust_fast = q("gust_fast") in ("1", "true", "yes")
                st = self.state.icon_eu_engine.get_preload_status(run_id, gust_fast=gust_fast)
                aicon_raw = self.state.aicon_engine.get_cache_summary(run_id)
                aicon_cached = {p: v.get("det", []) for p, v in aicon_raw.items()}
                for p in aicon_engine.AICON_ONLY_PARAMS:
                    st["cached"][p] = {"det": aicon_cached.get(p, []), "eps": []}
                st["aicon_cached"] = aicon_cached
                aicon_pst = self.state._get_engine_preload_status(self.state.aicon_engine)
                st["aicon_status"] = aicon_pst
                if aicon_pst.get("running") and not st["status"].get("running"):
                    st["status"] = aicon_pst
                self._send_json(200, st, head_only=head_only)
                return

            if path == "/api/icon-eu/contours.png":
                run_id = q("run") or self.state.icon_eu_engine.find_latest_complete_run()
                ref_run = q("ref_run", "").strip()
                mean_runs = _parse_mean_runs(run_id)
                merge_runs = _parse_merge_runs(run_id)
                cscale = _parse_contour_scale()
                param = q("param", "t2m")
                hour = int(q("hour", "24"))
                mode = q("mode", "det")
                gust_fast = q("gust_fast") in ("1", "true", "yes")
                bbox, out_w = _parse_bbox_query()
                if mode == "aicon" or param in aicon_engine.AICON_ONLY_PARAMS:
                    if merge_runs:
                        png_bytes = self.state.aicon_engine.render_merged_contours_png(
                            run_id=run_id, merge_run_ids=merge_runs, param=param, hour=hour, bbox=bbox, out_w=out_w, scale=cscale
                        )
                    elif mean_runs:
                        png_bytes = self.state.aicon_engine.render_mean_contours_png(
                            run_id=run_id, ref_run_ids=mean_runs, param=param, hour=hour, bbox=bbox, out_w=out_w, scale=cscale
                        )
                    elif ref_run and ref_run != run_id:
                        png_bytes = self.state.aicon_engine.render_diff_contours_png(
                            run_id=run_id, ref_run_id=ref_run, param=param, hour=hour, bbox=bbox, out_w=out_w, scale=cscale
                        )
                    else:
                        png_bytes = self.state.aicon_engine.render_contours_png(
                            run_id=run_id, param=param, hour=hour, bbox=bbox, out_w=out_w, scale=cscale
                        )
                    self._send_bytes(
                        200, png_bytes, "image/png",
                        cache_control=("private, max-age=3600" if q("run") else "no-store"),
                        etag=_make_png_etag(png_bytes),
                    )
                    return
                if merge_runs:
                    thr_raw = q("threshold", "")
                    threshold = _parse_finite_float(thr_raw, "threshold") if thr_raw != "" else None
                    op = q("op", "ge")
                    png_bytes = self.state.icon_eu_engine.render_merged_contours_png(
                        run_id=run_id,
                        merge_run_ids=merge_runs,
                        param=param,
                        hour=hour,
                        mode=mode,
                        threshold=threshold,
                        op=op,
                        bbox=bbox,
                        out_w=out_w,
                        gust_fast=gust_fast,
                        scale=cscale,
                    )
                elif mean_runs:
                    thr_raw = q("threshold", "")
                    threshold = _parse_finite_float(thr_raw, "threshold") if thr_raw != "" else None
                    op = q("op", "ge")
                    png_bytes = self.state.icon_eu_engine.render_mean_contours_png(
                        run_id=run_id,
                        ref_run_ids=mean_runs,
                        param=param,
                        hour=hour,
                        mode=mode,
                        threshold=threshold,
                        op=op,
                        bbox=bbox,
                        out_w=out_w,
                        gust_fast=gust_fast,
                        scale=cscale,
                    )
                elif ref_run and ref_run != run_id:
                    thr_raw = q("threshold", "")
                    threshold = _parse_finite_float(thr_raw, "threshold") if thr_raw != "" else None
                    op = q("op", "ge")
                    png_bytes = self.state.icon_eu_engine.render_diff_contours_png(
                        run_id=run_id,
                        ref_run_id=ref_run,
                        param=param,
                        hour=hour,
                        mode=mode,
                        threshold=threshold,
                        op=op,
                        bbox=bbox,
                        out_w=out_w,
                        gust_fast=gust_fast,
                        scale=cscale,
                    )
                else:
                    png_bytes = self.state.icon_eu_engine.render_contours_png(
                        run_id=run_id, param=param, hour=hour, mode=mode, bbox=bbox, out_w=out_w, gust_fast=gust_fast, scale=cscale
                    )
                is_gust_eps = (param.startswith("gust") or param.startswith("vmax")) and mode.startswith("eps")
                self._send_bytes(
                    200, png_bytes, "image/png",
                    cache_control=("private, max-age=3600" if (q("run") and not is_gust_eps) else "no-store"),
                    etag=_make_png_etag(png_bytes),
                )
                return

            if path == "/api/icon-eu/layer.png":
                run_id = q("run") or self.state.icon_eu_engine.find_latest_complete_run()
                ref_run = q("ref_run", "").strip()
                mean_runs = _parse_mean_runs(run_id)
                merge_runs = _parse_merge_runs(run_id)
                param = q("param", "t2m")
                hour = int(q("hour", "24"))
                mode = q("mode", "det")
                gust_fast = q("gust_fast") in ("1", "true", "yes")
                thr_raw = q("threshold", "")
                threshold = _parse_finite_float(thr_raw, "threshold") if thr_raw != "" else None
                op = q("op", "ge")
                vmin_raw, vmax_raw, cutoff_raw, step_raw = q("vmin", ""), q("vmax", ""), q("cutoff", ""), q("step", "")
                vmin = _parse_finite_float(vmin_raw, "vmin") if vmin_raw != "" else None
                vmax = _parse_finite_float(vmax_raw, "vmax") if vmax_raw != "" else None
                cutoff = _parse_finite_float(cutoff_raw, "cutoff") if cutoff_raw != "" else None
                step = _parse_finite_float(step_raw, "step") if step_raw not in ("", "0") else None
                palette = q("palette", "default") or "default"
                bbox, out_w = _parse_bbox_query()
                if mode == "aicon" or param in aicon_engine.AICON_ONLY_PARAMS:
                    if merge_runs:
                        png_bytes, legend = self.state.aicon_engine.render_merged_overlay_png(
                            run_id=run_id,
                            merge_run_ids=merge_runs,
                            param=param,
                            hour=hour,
                            vmin=vmin,
                            vmax=vmax,
                            cutoff=cutoff,
                            palette=palette,
                            step=step,
                            bbox=bbox,
                            out_w=out_w,
                        )
                    elif mean_runs:
                        png_bytes, legend = self.state.aicon_engine.render_mean_overlay_png(
                            run_id=run_id,
                            ref_run_ids=mean_runs,
                            param=param,
                            hour=hour,
                            vmin=vmin,
                            vmax=vmax,
                            cutoff=cutoff,
                            palette=palette,
                            step=step,
                            bbox=bbox,
                            out_w=out_w,
                        )
                    elif ref_run and ref_run != run_id:
                        png_bytes, legend = self.state.aicon_engine.render_diff_overlay_png(
                            run_id=run_id,
                            ref_run_id=ref_run,
                            param=param,
                            hour=hour,
                            vmin=vmin,
                            vmax=vmax,
                            cutoff=cutoff,
                            palette=palette,
                            bbox=bbox,
                            out_w=out_w,
                        )
                    else:
                        png_bytes, legend = self.state.aicon_engine.render_overlay_png(
                            run_id=run_id,
                            param=param,
                            hour=hour,
                            vmin=vmin,
                            vmax=vmax,
                            cutoff=cutoff,
                            palette=palette,
                            step=step,
                            bbox=bbox,
                            out_w=out_w,
                        )
                    leg_enc = urllib.parse.quote(json.dumps(legend, ensure_ascii=False))
                    self._send_bytes(
                        200, png_bytes, "image/png",
                        extra_headers={"X-Legend-JSON": leg_enc},
                        cache_control=("private, max-age=3600" if q("run") else "no-store"),
                        etag=_make_png_etag(png_bytes, leg_enc),
                    )
                    return
                if merge_runs:
                    png_bytes, legend = self.state.icon_eu_engine.render_merged_overlay_png(
                        run_id=run_id,
                        merge_run_ids=merge_runs,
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
                        bbox=bbox,
                        out_w=out_w,
                        gust_fast=gust_fast,
                    )
                elif mean_runs:
                    png_bytes, legend = self.state.icon_eu_engine.render_mean_overlay_png(
                        run_id=run_id,
                        ref_run_ids=mean_runs,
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
                        bbox=bbox,
                        out_w=out_w,
                        gust_fast=gust_fast,
                    )
                elif ref_run and ref_run != run_id:
                    png_bytes, legend = self.state.icon_eu_engine.render_diff_overlay_png(
                        run_id=run_id,
                        ref_run_id=ref_run,
                        param=param,
                        hour=hour,
                        mode=mode,
                        threshold=threshold,
                        op=op,
                        vmin=vmin,
                        vmax=vmax,
                        cutoff=cutoff,
                        palette=palette,
                        bbox=bbox,
                        out_w=out_w,
                        gust_fast=gust_fast,
                    )
                else:
                    png_bytes, legend = self.state.icon_eu_engine.render_overlay_png(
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
                        bbox=bbox,
                        out_w=out_w,
                        gust_fast=gust_fast,
                    )
                leg_enc = urllib.parse.quote(json.dumps(legend, ensure_ascii=False))
                cc_layer = "private, max-age=3600" if (q("run") and not legend.get("gust_fast_used")) else "no-store"
                self._send_bytes(
                    200, png_bytes, "image/png",
                    extra_headers={"X-Legend-JSON": leg_enc},
                    cache_control=cc_layer,
                    etag=_make_png_etag(png_bytes, leg_enc),
                )
                return

            if path == "/api/icon-eu/region-stats":
                run_id = q("run") or self.state.icon_eu_engine.find_latest_complete_run()
                param = q("param", "t2m")
                hour = int(q("hour", "24"))
                mode = q("mode", "det")
                region_id = q("region", "DE-ST") or "DE-ST"
                thr_raw = q("threshold", "")
                threshold = _parse_finite_float(thr_raw, "threshold") if thr_raw != "" else None
                op = q("op", "ge")
                gust_fast = q("gust_fast") in ("1", "true", "yes")
                skip_ts = q("skip_ts") in ("1", "true", "yes")
                ref_run = q("ref_run", "").strip()
                mean_runs = _parse_mean_runs(run_id)
                merge_runs = _parse_merge_runs(run_id)
                bbox, _ow = _parse_bbox_query()
                if mode == "aicon" or param in aicon_engine.AICON_ONLY_PARAMS or hour > 120:
                    data = region_stats.compute_region_stats(
                        catalog=self.state.region_catalog,
                        model="aicon",
                        engine=self.state.aicon_engine,
                        run_id=run_id,
                        param=param,
                        hour=hour,
                        mode="det",
                        region_id=region_id,
                        threshold=threshold,
                        op=op,
                        ref_run=ref_run,
                        mean_runs=mean_runs,
                        merge_runs=merge_runs,
                        custom_bbox=bbox,
                        skip_ts=skip_ts,
                    )
                else:
                    data = region_stats.compute_region_stats(
                        catalog=self.state.region_catalog,
                        model="icon-eu",
                        engine=self.state.icon_eu_engine,
                        run_id=run_id,
                        param=param,
                        hour=hour,
                        mode=mode,
                        region_id=region_id,
                        threshold=threshold,
                        op=op,
                        gust_fast=gust_fast,
                        ref_run=ref_run,
                        mean_runs=mean_runs,
                        merge_runs=merge_runs,
                        custom_bbox=bbox,
                        aicon_eng=self.state.aicon_engine,
                        skip_ts=skip_ts,
                    )
                self._send_json(200, data)
                return

            if path == "/api/icon-eu/region-compare":
                run_id = q("run") or self.state.icon_eu_engine.find_latest_complete_run()
                compare_raw = q("compare_runs", "")
                compare_runs = [x.strip() for x in compare_raw.split(",") if x.strip()][:4]
                param = q("param", "t2m")
                hour = int(q("hour", "24"))
                mode = q("mode", "det")
                region_id = q("region", "DE-ST") or "DE-ST"
                thr_raw = q("threshold", "")
                threshold = _parse_finite_float(thr_raw, "threshold") if thr_raw != "" else None
                op = q("op", "ge")
                gust_fast = q("gust_fast") in ("1", "true", "yes")
                include_prob = q("prob", "1") not in ("0", "false", "no")
                bbox, _ow = _parse_bbox_query()
                if mode == "aicon" or param in aicon_engine.AICON_ONLY_PARAMS or hour > 120:
                    data = region_stats.compute_region_compare(
                        catalog=self.state.region_catalog,
                        model="aicon",
                        engine=self.state.aicon_engine,
                        run_id=run_id,
                        compare_runs=compare_runs,
                        param=param,
                        hour=hour,
                        region_id=region_id,
                        threshold=threshold,
                        op=op,
                        include_prob=False,
                        custom_bbox=bbox,
                    )
                else:
                    data = region_stats.compute_region_compare(
                        catalog=self.state.region_catalog,
                        model="icon-eu",
                        engine=self.state.icon_eu_engine,
                        run_id=run_id,
                        compare_runs=compare_runs,
                        param=param,
                        hour=min(120, max(0, hour)),
                        region_id=region_id,
                        threshold=threshold,
                        op=op,
                        gust_fast=gust_fast,
                        include_prob=include_prob,
                        custom_bbox=bbox,
                    )
                self._send_json(200, data)
                return

            if path == "/api/icon-eu/point":
                run_id = q("run") or self.state.icon_eu_engine.find_latest_complete_run()
                param = q("param", "t2m")
                hour = int(q("hour", "24"))
                lat = _parse_finite_float(q("lat", "51.0504"), "lat")
                lon = _parse_finite_float(q("lon", "13.7373"), "lon")
                thr_raw = q("threshold", "")
                threshold = _parse_finite_float(thr_raw, "threshold") if thr_raw != "" else None
                op = q("op", "ge")
                mode_q = q("mode", "")
                merge_runs = _parse_merge_runs(run_id)
                include_members = q("members") in ("1", "true", "yes")
                include_prob_ts = q("prob_ts") in ("1", "true", "yes")
                gust_fast = q("gust_fast") in ("1", "true", "yes")
                skip_ts = q("skip_ts") in ("1", "true", "yes")
                if merge_runs and (mode_q == "aicon" or param in aicon_engine.AICON_ONLY_PARAMS):
                    data = self.state.aicon_engine.query_point_merged(
                        run_id=run_id, merge_run_ids=merge_runs, param=param, hour=hour, lat=lat, lon=lon, skip_ts=skip_ts
                    )
                    if param in aicon_engine.AICON_ONLY_PARAMS:
                        data["aicon_only"] = True
                    self._send_json(200, data)
                    return
                if param in aicon_engine.AICON_ONLY_PARAMS:
                    data = self.state.aicon_engine.query_point(
                        run_id=run_id, param=param, hour=hour, lat=lat, lon=lon, skip_ts=skip_ts
                    )
                    data["aicon_only"] = True
                    data["aicon"] = self.state.aicon_engine.get_point_overlay_series(
                        run_id=run_id, param=param, hour=hour, lat=lat, lon=lon, skip_ts=skip_ts
                    )
                    self._send_json(200, data)
                    return
                if merge_runs:
                    data = self.state.icon_eu_engine.query_point_merged(
                        run_id=run_id,
                        merge_run_ids=merge_runs,
                        param=param,
                        hour=hour,
                        lat=lat,
                        lon=lon,
                        threshold=threshold,
                        op=op,
                        include_members=include_members,
                        include_prob_ts=include_prob_ts,
                        gust_fast=gust_fast,
                        skip_ts=skip_ts,
                    )
                    data["aicon"] = None
                    self._send_json(200, data)
                    return
                if hour > 120:
                    data = self.state.aicon_engine.query_point(
                        run_id=run_id, param=param, hour=hour, lat=lat, lon=lon, skip_ts=skip_ts
                    )
                    data["aicon_only"] = True
                    data["hour"] = hour
                    data["aicon"] = self.state.aicon_engine.get_point_overlay_series(
                        run_id=run_id, param=param, hour=hour, lat=lat, lon=lon, skip_ts=skip_ts
                    )
                    self._send_json(200, data, head_only=head_only)
                    return
                data = self.state.icon_eu_engine.query_point(
                    run_id=run_id,
                    param=param,
                    hour=max(0, hour),
                    lat=lat,
                    lon=lon,
                    threshold=threshold,
                    op=op,
                    include_members=include_members,
                    include_prob_ts=include_prob_ts,
                    gust_fast=gust_fast,
                    skip_ts=skip_ts,
                )
                if param in aicon_engine.AICON_PARAM_CONFIG:
                    data["aicon"] = self.state.aicon_engine.get_point_overlay_series(
                        run_id=run_id, param=param, hour=hour, lat=lat, lon=lon, skip_ts=skip_ts
                    )
                else:
                    data["aicon"] = None
                self._send_json(200, data)
                return

            if path == "/api/icon-eu/point-compare":
                run_id = q("run") or self.state.icon_eu_engine.find_latest_complete_run()
                compare_raw = q("compare_runs", "")
                compare_runs = [x.strip() for x in compare_raw.split(",") if x.strip()][:4]
                param = q("param", "t2m")
                hour = int(q("hour", "24"))
                mode = q("mode", "det")
                lat = _parse_finite_float(q("lat", "51.0504"), "lat")
                lon = _parse_finite_float(q("lon", "13.7373"), "lon")
                if mode == "aicon" or param in aicon_engine.AICON_ONLY_PARAMS:
                    data = self.state.aicon_engine.query_point_compare(
                        run_id=run_id, compare_runs=compare_runs, param=param, hour=hour, lat=lat, lon=lon
                    )
                    self._send_json(200, data)
                    return
                thr_raw = q("threshold", "")
                threshold = _parse_finite_float(thr_raw, "threshold") if thr_raw != "" else None
                op = q("op", "ge")
                gust_fast = q("gust_fast") in ("1", "true", "yes")
                include_prob = q("prob", "1") not in ("0", "false", "no")
                data = self.state.icon_eu_engine.query_point_compare(
                    run_id=run_id,
                    compare_runs=compare_runs,
                    param=param,
                    hour=min(120, max(0, hour)),
                    lat=lat,
                    lon=lon,
                    threshold=threshold,
                    op=op,
                    gust_fast=gust_fast,
                    include_prob=include_prob,
                )
                self._send_json(200, data)
                return

            # --- ECMWF AIFS API ---
            if path == "/api/aifs/meta":
                force = q("refresh") in ("1", "true", "yes")
                run_id = q("run") or None
                self._send_json(
                    200,
                    self.state.aifs_engine.get_meta(force_run_refresh=force, run_id=run_id),
                )
                return

            if path == "/api/aifs/borders.geo.json":
                f = self.state.aifs_engine.borders_path
                if not f.exists():
                    self._send_json(404, {"ok": False, "error": "europe_borders.geo.json fehlt."})
                    return
                raw, gz, etag = self.state.get_static_asset(f, compress=True)
                self._send_bytes(200, raw, "application/json; charset=utf-8", cache_control="public, max-age=86400", etag=etag, compressible=True, precompressed_gz=gz)
                return

            if path == "/api/aifs/de-states.geo.json":
                f = self.state.aifs_engine.de_states_path
                if not f.exists():
                    self._send_json(404, {"ok": False, "error": "bundeslaender_de.geo.json fehlt."})
                    return
                raw, gz, etag = self.state.get_static_asset(f, compress=True)
                self._send_bytes(200, raw, "application/json; charset=utf-8", cache_control="public, max-age=86400", etag=etag, compressible=True, precompressed_gz=gz)
                return

            if path == "/api/aifs/base-relief.png":
                bbox, out_w = _parse_bbox_query()
                _send_relief(self.state.aifs_engine, bbox, out_w)
                return

            if path == "/api/aifs/preload-status":
                run_id = q("run") or self.state.aifs_engine.find_latest_complete_run()
                self._send_json(200, self.state.aifs_engine.get_preload_status(run_id))
                return

            if path == "/api/aifs/contours.png":
                run_id = q("run") or self.state.aifs_engine.find_latest_complete_run()
                ref_run = q("ref_run", "").strip()
                mean_runs = _parse_mean_runs(run_id)
                merge_runs = _parse_merge_runs(run_id)
                cscale = _parse_contour_scale()
                param = q("param", "t2m")
                hour = int(q("hour", "24"))
                mode = q("mode", "det")
                bbox, out_w = _parse_bbox_query()
                if merge_runs:
                    thr_raw = q("threshold", "")
                    threshold = _parse_finite_float(thr_raw, "threshold") if thr_raw != "" else None
                    op = q("op", "ge")
                    png_bytes = self.state.aifs_engine.render_merged_contours_png(
                        run_id=run_id,
                        merge_run_ids=merge_runs,
                        param=param,
                        hour=hour,
                        mode=mode,
                        threshold=threshold,
                        op=op,
                        bbox=bbox,
                        out_w=out_w,
                        scale=cscale,
                    )
                elif mean_runs:
                    thr_raw = q("threshold", "")
                    threshold = _parse_finite_float(thr_raw, "threshold") if thr_raw != "" else None
                    op = q("op", "ge")
                    png_bytes = self.state.aifs_engine.render_mean_contours_png(
                        run_id=run_id,
                        ref_run_ids=mean_runs,
                        param=param,
                        hour=hour,
                        mode=mode,
                        threshold=threshold,
                        op=op,
                        bbox=bbox,
                        out_w=out_w,
                        scale=cscale,
                    )
                elif ref_run and ref_run != run_id:
                    thr_raw = q("threshold", "")
                    threshold = _parse_finite_float(thr_raw, "threshold") if thr_raw != "" else None
                    op = q("op", "ge")
                    png_bytes = self.state.aifs_engine.render_diff_contours_png(
                        run_id=run_id,
                        ref_run_id=ref_run,
                        param=param,
                        hour=hour,
                        mode=mode,
                        threshold=threshold,
                        op=op,
                        bbox=bbox,
                        out_w=out_w,
                        scale=cscale,
                    )
                else:
                    png_bytes = self.state.aifs_engine.render_contours_png(
                        run_id=run_id, param=param, hour=hour, mode=mode, bbox=bbox, out_w=out_w, scale=cscale
                    )
                is_gust_eps = (param.startswith("gust") or param.startswith("vmax")) and mode.startswith("eps")
                self._send_bytes(
                    200, png_bytes, "image/png",
                    cache_control=("private, max-age=3600" if (q("run") and not is_gust_eps) else "no-store"),
                    etag=_make_png_etag(png_bytes),
                )
                return

            if path == "/api/aifs/layer.png":
                run_id = q("run") or self.state.aifs_engine.find_latest_complete_run()
                ref_run = q("ref_run", "").strip()
                mean_runs = _parse_mean_runs(run_id)
                merge_runs = _parse_merge_runs(run_id)
                param = q("param", "t2m")
                hour = int(q("hour", "24"))
                mode = q("mode", "det")
                thr_raw = q("threshold", "")
                threshold = _parse_finite_float(thr_raw, "threshold") if thr_raw != "" else None
                op = q("op", "ge")
                vmin_raw, vmax_raw, cutoff_raw, step_raw = q("vmin", ""), q("vmax", ""), q("cutoff", ""), q("step", "")
                vmin = _parse_finite_float(vmin_raw, "vmin") if vmin_raw != "" else None
                vmax = _parse_finite_float(vmax_raw, "vmax") if vmax_raw != "" else None
                cutoff = _parse_finite_float(cutoff_raw, "cutoff") if cutoff_raw != "" else None
                step = _parse_finite_float(step_raw, "step") if step_raw not in ("", "0") else None
                palette = q("palette", "default") or "default"
                bbox, out_w = _parse_bbox_query()
                if merge_runs:
                    png_bytes, legend = self.state.aifs_engine.render_merged_overlay_png(
                        run_id=run_id,
                        merge_run_ids=merge_runs,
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
                        bbox=bbox,
                        out_w=out_w,
                    )
                elif mean_runs:
                    png_bytes, legend = self.state.aifs_engine.render_mean_overlay_png(
                        run_id=run_id,
                        ref_run_ids=mean_runs,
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
                        bbox=bbox,
                        out_w=out_w,
                    )
                elif ref_run and ref_run != run_id:
                    png_bytes, legend = self.state.aifs_engine.render_diff_overlay_png(
                        run_id=run_id,
                        ref_run_id=ref_run,
                        param=param,
                        hour=hour,
                        mode=mode,
                        threshold=threshold,
                        op=op,
                        vmin=vmin,
                        vmax=vmax,
                        cutoff=cutoff,
                        palette=palette,
                        bbox=bbox,
                        out_w=out_w,
                    )
                else:
                    png_bytes, legend = self.state.aifs_engine.render_overlay_png(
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
                        bbox=bbox,
                        out_w=out_w,
                    )
                leg_enc = urllib.parse.quote(json.dumps(legend, ensure_ascii=False))
                cc_layer = "private, max-age=3600" if (q("run") and not legend.get("gust_fast_used")) else "no-store"
                self._send_bytes(
                    200, png_bytes, "image/png",
                    extra_headers={"X-Legend-JSON": leg_enc},
                    cache_control=cc_layer,
                    etag=_make_png_etag(png_bytes, leg_enc),
                )
                return

            if path == "/api/aifs/region-stats":
                run_id = q("run") or self.state.aifs_engine.find_latest_complete_run()
                param = q("param", "t2m")
                hour = int(q("hour", "24"))
                mode = q("mode", "det")
                region_id = q("region", "DE-ST") or "DE-ST"
                thr_raw = q("threshold", "")
                threshold = _parse_finite_float(thr_raw, "threshold") if thr_raw != "" else None
                op = q("op", "ge")
                skip_ts = q("skip_ts") in ("1", "true", "yes")
                ref_run = q("ref_run", "").strip()
                mean_runs = _parse_mean_runs(run_id)
                merge_runs = _parse_merge_runs(run_id)
                bbox, _ow = _parse_bbox_query()
                data = region_stats.compute_region_stats(
                    catalog=self.state.region_catalog,
                    model="aifs",
                    engine=self.state.aifs_engine,
                    run_id=run_id,
                    param=param,
                    hour=hour,
                    mode=mode,
                    region_id=region_id,
                    threshold=threshold,
                    op=op,
                    ref_run=ref_run,
                    mean_runs=mean_runs,
                    merge_runs=merge_runs,
                    custom_bbox=bbox,
                    skip_ts=skip_ts,
                )
                self._send_json(200, data)
                return

            if path == "/api/aifs/region-compare":
                run_id = q("run") or self.state.aifs_engine.find_latest_complete_run()
                compare_raw = q("compare_runs", "")
                compare_runs = [x.strip() for x in compare_raw.split(",") if x.strip()][:4]
                param = q("param", "t2m")
                hour = int(q("hour", "24"))
                region_id = q("region", "DE-ST") or "DE-ST"
                thr_raw = q("threshold", "")
                threshold = _parse_finite_float(thr_raw, "threshold") if thr_raw != "" else None
                op = q("op", "ge")
                include_prob = q("prob", "1") not in ("0", "false", "no")
                bbox, _ow = _parse_bbox_query()
                data = region_stats.compute_region_compare(
                    catalog=self.state.region_catalog,
                    model="aifs",
                    engine=self.state.aifs_engine,
                    run_id=run_id,
                    compare_runs=compare_runs,
                    param=param,
                    hour=hour,
                    region_id=region_id,
                    threshold=threshold,
                    op=op,
                    include_prob=include_prob,
                    custom_bbox=bbox,
                )
                self._send_json(200, data)
                return

            if path == "/api/aifs/point":
                run_id = q("run") or self.state.aifs_engine.find_latest_complete_run()
                param = q("param", "t2m")
                hour = int(q("hour", "24"))
                lat = _parse_finite_float(q("lat", "51.0504"), "lat")
                lon = _parse_finite_float(q("lon", "13.7373"), "lon")
                thr_raw = q("threshold", "")
                threshold = _parse_finite_float(thr_raw, "threshold") if thr_raw != "" else None
                op = q("op", "ge")
                merge_runs = _parse_merge_runs(run_id)
                include_members = q("members") in ("1", "true", "yes")
                include_prob_ts = q("prob_ts") in ("1", "true", "yes")
                skip_ts = q("skip_ts") in ("1", "true", "yes")
                if merge_runs:
                    data = self.state.aifs_engine.query_point_merged(
                        run_id=run_id,
                        merge_run_ids=merge_runs,
                        param=param,
                        hour=hour,
                        lat=lat,
                        lon=lon,
                        threshold=threshold,
                        op=op,
                        include_members=include_members,
                        include_prob_ts=include_prob_ts,
                        skip_ts=skip_ts,
                    )
                else:
                    data = self.state.aifs_engine.query_point(
                        run_id=run_id,
                        param=param,
                        hour=hour,
                        lat=lat,
                        lon=lon,
                        threshold=threshold,
                        op=op,
                        include_members=include_members,
                        include_prob_ts=include_prob_ts,
                        skip_ts=skip_ts,
                    )
                self._send_json(200, data)
                return

            if path == "/api/aifs/point-compare":
                run_id = q("run") or self.state.aifs_engine.find_latest_complete_run()
                compare_raw = q("compare_runs", "")
                compare_runs = [x.strip() for x in compare_raw.split(",") if x.strip()][:4]
                param = q("param", "t2m")
                hour = int(q("hour", "24"))
                lat = _parse_finite_float(q("lat", "51.0504"), "lat")
                lon = _parse_finite_float(q("lon", "13.7373"), "lon")
                thr_raw = q("threshold", "")
                threshold = _parse_finite_float(thr_raw, "threshold") if thr_raw != "" else None
                op = q("op", "ge")
                include_prob = q("prob", "1") not in ("0", "false", "no")
                data = self.state.aifs_engine.query_point_compare(
                    run_id=run_id,
                    compare_runs=compare_runs,
                    param=param,
                    hour=hour,
                    lat=lat,
                    lon=lon,
                    threshold=threshold,
                    op=op,
                    include_prob=include_prob,
                )
                self._send_json(200, data)
                return

            # --- ECMWF IFS API ---
            if path == "/api/ifs/meta":
                force = q("refresh") in ("1", "true", "yes")
                run_id = q("run") or None
                gust_fast = q("gust_fast") in ("1", "true", "yes")
                self._send_json(200, self.state.ifs_engine.get_meta(force_run_refresh=force, run_id=run_id, gust_fast=gust_fast))
                return

            if path == "/api/ifs/borders.geo.json":
                f = self.state.ifs_engine.borders_path
                if not f.exists():
                    self._send_json(404, {"ok": False, "error": "europe_borders.geo.json fehlt."})
                    return
                raw, gz, etag = self.state.get_static_asset(f, compress=True)
                self._send_bytes(200, raw, "application/json; charset=utf-8", cache_control="public, max-age=86400", etag=etag, compressible=True, precompressed_gz=gz)
                return

            if path == "/api/ifs/de-states.geo.json":
                f = self.state.ifs_engine.de_states_path
                if not f.exists():
                    self._send_json(404, {"ok": False, "error": "bundeslaender_de.geo.json fehlt."})
                    return
                raw, gz, etag = self.state.get_static_asset(f, compress=True)
                self._send_bytes(200, raw, "application/json; charset=utf-8", cache_control="public, max-age=86400", etag=etag, compressible=True, precompressed_gz=gz)
                return

            if path == "/api/ifs/base-relief.png":
                bbox, out_w = _parse_bbox_query()
                _send_relief(self.state.ifs_engine, bbox, out_w)
                return

            if path == "/api/ifs/preload-status":
                run_id = q("run") or self.state.ifs_engine.find_latest_complete_run()
                gust_fast = q("gust_fast") in ("1", "true", "yes")
                self._send_json(200, self.state.ifs_engine.get_preload_status(run_id, gust_fast=gust_fast), head_only=head_only)
                return

            if path == "/api/ifs/isobars.png":
                run_id = q("run") or self.state.ifs_engine.find_latest_complete_run()
                mean_runs = _parse_mean_runs(run_id)
                merge_runs = _parse_merge_runs(run_id)
                cscale = _parse_contour_scale()
                hour = int(q("hour", "24"))
                mode = q("mode", "det")
                bbox, out_w = _parse_bbox_query()
                png_bytes = self.state.ifs_engine.render_isobar_overlay_png(
                    run_id=run_id, hour=hour, mode=mode,
                    mean_runs=mean_runs, merge_runs=merge_runs,
                    bbox=bbox, out_w=out_w, scale=cscale,
                )
                self._send_bytes(
                    200, png_bytes, "image/png",
                    cache_control=("private, max-age=3600" if q("run") else "no-store"),
                    etag=_make_png_etag(png_bytes), head_only=head_only,
                )
                return

            if path == "/api/ifs/contours.png":
                run_id = q("run") or self.state.ifs_engine.find_latest_complete_run()
                ref_run = q("ref_run", "").strip()
                mean_runs = _parse_mean_runs(run_id)
                merge_runs = _parse_merge_runs(run_id)
                cscale = _parse_contour_scale()
                param = q("param", "t2m")
                hour = int(q("hour", "24"))
                mode = q("mode", "det")
                gust_fast = q("gust_fast") in ("1", "true", "yes")
                thr_raw = q("threshold", "")
                threshold = _parse_finite_float(thr_raw, "threshold") if thr_raw != "" else None
                op = q("op", "ge")
                bbox, out_w = _parse_bbox_query()
                if merge_runs:
                    png_bytes = self.state.ifs_engine.render_merged_contours_png(
                        run_id=run_id, merge_run_ids=merge_runs, param=param, hour=hour, mode=mode,
                        threshold=threshold, op=op, bbox=bbox, out_w=out_w, scale=cscale, gust_fast=gust_fast,
                    )
                elif mean_runs:
                    png_bytes = self.state.ifs_engine.render_mean_contours_png(
                        run_id=run_id, ref_run_ids=mean_runs, param=param, hour=hour, mode=mode,
                        threshold=threshold, op=op, bbox=bbox, out_w=out_w, scale=cscale, gust_fast=gust_fast,
                    )
                elif ref_run and ref_run != run_id:
                    png_bytes = self.state.ifs_engine.render_diff_contours_png(
                        run_id=run_id, ref_run_id=ref_run, param=param, hour=hour, mode=mode,
                        threshold=threshold, op=op, bbox=bbox, out_w=out_w, scale=cscale, gust_fast=gust_fast,
                    )
                else:
                    png_bytes = self.state.ifs_engine.render_contours_png(
                        run_id=run_id, param=param, hour=hour, mode=mode, bbox=bbox, out_w=out_w, scale=cscale, gust_fast=gust_fast,
                    )
                is_gust_eps = (param.startswith("gust") or param.startswith("vmax")) and mode.startswith("eps")
                self._send_bytes(
                    200, png_bytes, "image/png",
                    cache_control=("private, max-age=3600" if (q("run") and not is_gust_eps) else "no-store"),
                    etag=_make_png_etag(png_bytes), head_only=head_only,
                )
                return

            if path == "/api/ifs/layer.png":
                run_id = q("run") or self.state.ifs_engine.find_latest_complete_run()
                ref_run = q("ref_run", "").strip()
                mean_runs = _parse_mean_runs(run_id)
                merge_runs = _parse_merge_runs(run_id)
                param = q("param", "t2m")
                hour = int(q("hour", "24"))
                mode = q("mode", "det")
                gust_fast = q("gust_fast") in ("1", "true", "yes")
                thr_raw = q("threshold", "")
                threshold = _parse_finite_float(thr_raw, "threshold") if thr_raw != "" else None
                op = q("op", "ge")
                vmin_raw, vmax_raw, cutoff_raw, step_raw = q("vmin", ""), q("vmax", ""), q("cutoff", ""), q("step", "")
                vmin = _parse_finite_float(vmin_raw, "vmin") if vmin_raw != "" else None
                vmax = _parse_finite_float(vmax_raw, "vmax") if vmax_raw != "" else None
                cutoff = _parse_finite_float(cutoff_raw, "cutoff") if cutoff_raw != "" else None
                step = _parse_finite_float(step_raw, "step") if step_raw not in ("", "0") else None
                palette = q("palette", "default") or "default"
                bbox, out_w = _parse_bbox_query()
                if merge_runs:
                    png_bytes, legend = self.state.ifs_engine.render_merged_overlay_png(
                        run_id=run_id, merge_run_ids=merge_runs, param=param, hour=hour, mode=mode,
                        threshold=threshold, op=op, vmin=vmin, vmax=vmax, cutoff=cutoff,
                        palette=palette, step=step, bbox=bbox, out_w=out_w, gust_fast=gust_fast,
                    )
                elif mean_runs:
                    png_bytes, legend = self.state.ifs_engine.render_mean_overlay_png(
                        run_id=run_id, ref_run_ids=mean_runs, param=param, hour=hour, mode=mode,
                        threshold=threshold, op=op, vmin=vmin, vmax=vmax, cutoff=cutoff,
                        palette=palette, step=step, bbox=bbox, out_w=out_w, gust_fast=gust_fast,
                    )
                elif ref_run and ref_run != run_id:
                    png_bytes, legend = self.state.ifs_engine.render_diff_overlay_png(
                        run_id=run_id, ref_run_id=ref_run, param=param, hour=hour, mode=mode,
                        threshold=threshold, op=op, vmin=vmin, vmax=vmax, cutoff=cutoff,
                        palette=palette, bbox=bbox, out_w=out_w, gust_fast=gust_fast,
                    )
                else:
                    png_bytes, legend = self.state.ifs_engine.render_overlay_png(
                        run_id=run_id, param=param, hour=hour, mode=mode,
                        threshold=threshold, op=op, vmin=vmin, vmax=vmax, cutoff=cutoff,
                        palette=palette, step=step, bbox=bbox, out_w=out_w, gust_fast=gust_fast,
                    )
                leg_enc = urllib.parse.quote(json.dumps(legend, ensure_ascii=False))
                cc_layer = "private, max-age=3600" if (q("run") and not legend.get("gust_fast_used")) else "no-store"
                self._send_bytes(
                    200, png_bytes, "image/png",
                    extra_headers={"X-Legend-JSON": leg_enc},
                    cache_control=cc_layer,
                    etag=_make_png_etag(png_bytes, leg_enc),
                    head_only=head_only,
                )
                return

            if path == "/api/ifs/region-stats":
                run_id = q("run") or self.state.ifs_engine.find_latest_complete_run()
                param = q("param", "t2m")
                hour = int(q("hour", "24"))
                mode = q("mode", "det")
                region_id = q("region", "DE-ST") or "DE-ST"
                gust_fast = q("gust_fast") in ("1", "true", "yes")
                thr_raw = q("threshold", "")
                threshold = _parse_finite_float(thr_raw, "threshold") if thr_raw != "" else None
                op = q("op", "") or None
                skip_ts = q("skip_ts") in ("1", "true", "yes")
                ref_run = q("ref_run", "").strip()
                mean_runs = _parse_mean_runs(run_id)
                merge_runs = _parse_merge_runs(run_id)
                bbox, _ow = _parse_bbox_query()
                data = region_stats.compute_region_stats(
                    catalog=self.state.region_catalog,
                    model="ifs",
                    engine=self.state.ifs_engine,
                    run_id=run_id, param=param, hour=hour, mode=mode, region_id=region_id,
                    threshold=threshold, op=op, gust_fast=gust_fast, ref_run=ref_run,
                    mean_runs=mean_runs, merge_runs=merge_runs, custom_bbox=bbox, skip_ts=skip_ts,
                )
                self._send_json(200, data, head_only=head_only)
                return

            if path == "/api/ifs/region-compare":
                run_id = q("run") or self.state.ifs_engine.find_latest_complete_run()
                compare_raw = q("compare_runs", "")
                compare_runs = [x.strip() for x in compare_raw.split(",") if x.strip()][:4]
                param = q("param", "t2m")
                hour = int(q("hour", "24"))
                region_id = q("region", "DE-ST") or "DE-ST"
                gust_fast = q("gust_fast") in ("1", "true", "yes")
                thr_raw = q("threshold", "")
                threshold = _parse_finite_float(thr_raw, "threshold") if thr_raw != "" else None
                op = q("op", "") or None
                include_prob = q("prob", "1") not in ("0", "false", "no")
                bbox, _ow = _parse_bbox_query()
                data = region_stats.compute_region_compare(
                    catalog=self.state.region_catalog,
                    model="ifs",
                    engine=self.state.ifs_engine,
                    run_id=run_id, compare_runs=compare_runs, param=param, hour=hour,
                    region_id=region_id, threshold=threshold, op=op, gust_fast=gust_fast,
                    include_prob=include_prob, custom_bbox=bbox,
                )
                self._send_json(200, data, head_only=head_only)
                return

            if path == "/api/ifs/point":
                run_id = q("run") or self.state.ifs_engine.find_latest_complete_run()
                param = q("param", "t2m")
                hour = int(q("hour", "24"))
                lat = _parse_finite_float(q("lat", "51.0504"), "lat")
                lon = _parse_finite_float(q("lon", "13.7373"), "lon")
                gust_fast = q("gust_fast") in ("1", "true", "yes")
                thr_raw = q("threshold", "")
                threshold = _parse_finite_float(thr_raw, "threshold") if thr_raw != "" else None
                op = q("op", "ge")
                include_members = q("members") in ("1", "true", "yes")
                include_prob_ts = q("prob_ts") in ("1", "true", "yes")
                skip_ts = q("skip_ts") in ("1", "true", "yes")
                merge_runs = _parse_merge_runs(run_id)
                if merge_runs:
                    data = self.state.ifs_engine.query_point_merged(
                        run_id=run_id, merge_run_ids=merge_runs, param=param, hour=hour,
                        lat=lat, lon=lon, threshold=threshold, op=op,
                        include_members=include_members, include_prob_ts=include_prob_ts,
                        gust_fast=gust_fast, skip_ts=skip_ts,
                    )
                else:
                    data = self.state.ifs_engine.query_point(
                        run_id=run_id, param=param, hour=hour,
                        lat=lat, lon=lon, threshold=threshold, op=op,
                        include_members=include_members, include_prob_ts=include_prob_ts,
                        gust_fast=gust_fast, skip_ts=skip_ts,
                    )
                self._send_json(200, data, head_only=head_only)
                return

            if path == "/api/ifs/point-compare":
                run_id = q("run") or self.state.ifs_engine.find_latest_complete_run()
                compare_raw = q("compare_runs", "")
                compare_runs = [x.strip() for x in compare_raw.split(",") if x.strip()][:4]
                param = q("param", "t2m")
                hour = int(q("hour", "24"))
                lat = _parse_finite_float(q("lat", "51.0504"), "lat")
                lon = _parse_finite_float(q("lon", "13.7373"), "lon")
                gust_fast = q("gust_fast") in ("1", "true", "yes")
                thr_raw = q("threshold", "")
                threshold = _parse_finite_float(thr_raw, "threshold") if thr_raw != "" else None
                op = q("op", "ge")
                include_prob = q("prob", "1") not in ("0", "false", "no")
                data = self.state.ifs_engine.query_point_compare(
                    run_id=run_id, compare_runs=compare_runs, param=param, hour=hour,
                    lat=lat, lon=lon, threshold=threshold, op=op,
                    gust_fast=gust_fast, include_prob=include_prob,
                )
                self._send_json(200, data, head_only=head_only)
                return

            # --- DWD AICON API ---
            if path == "/api/aicon/meta":
                force = q("refresh") in ("1", "true", "yes")
                run_id = q("run") or None
                self._send_json(200, self.state.aicon_engine.get_meta(force_run_refresh=force, run_id=run_id))
                return

            if path == "/api/aicon/borders.geo.json":
                f = self.state.aicon_engine.borders_path
                if not f.exists():
                    self._send_json(404, {"ok": False, "error": "europe_borders.geo.json fehlt."})
                    return
                raw, gz, etag = self.state.get_static_asset(f, compress=True)
                self._send_bytes(200, raw, "application/json; charset=utf-8", cache_control="public, max-age=86400", etag=etag, compressible=True, precompressed_gz=gz)
                return

            if path == "/api/aicon/de-states.geo.json":
                f = self.state.aicon_engine.de_states_path
                if not f.exists():
                    self._send_json(404, {"ok": False, "error": "bundeslaender_de.geo.json fehlt."})
                    return
                raw, gz, etag = self.state.get_static_asset(f, compress=True)
                self._send_bytes(200, raw, "application/json; charset=utf-8", cache_control="public, max-age=86400", etag=etag, compressible=True, precompressed_gz=gz)
                return

            if path == "/api/aicon/base-relief.png":
                bbox, out_w = _parse_bbox_query()
                _send_relief(self.state.aicon_engine, bbox, out_w)
                return

            if path == "/api/aicon/preload-status":
                run_id = q("run") or self.state.aicon_engine.find_latest_complete_run()
                self._send_json(200, self.state.aicon_engine.get_preload_status(run_id))
                return

            if path == "/api/aicon/contours.png":
                run_id = q("run") or self.state.aicon_engine.find_latest_complete_run()
                ref_run = q("ref_run", "").strip()
                mean_runs = _parse_mean_runs(run_id)
                merge_runs = _parse_merge_runs(run_id)
                cscale = _parse_contour_scale()
                param = q("param", "t2m")
                hour = int(q("hour", "24"))
                bbox, out_w = _parse_bbox_query()
                if merge_runs:
                    png_bytes = self.state.aicon_engine.render_merged_contours_png(
                        run_id=run_id, merge_run_ids=merge_runs, param=param, hour=hour, bbox=bbox, out_w=out_w, scale=cscale
                    )
                elif mean_runs:
                    png_bytes = self.state.aicon_engine.render_mean_contours_png(
                        run_id=run_id, ref_run_ids=mean_runs, param=param, hour=hour, bbox=bbox, out_w=out_w, scale=cscale
                    )
                elif ref_run and ref_run != run_id:
                    png_bytes = self.state.aicon_engine.render_diff_contours_png(
                        run_id=run_id, ref_run_id=ref_run, param=param, hour=hour, bbox=bbox, out_w=out_w, scale=cscale
                    )
                else:
                    png_bytes = self.state.aicon_engine.render_contours_png(
                        run_id=run_id, param=param, hour=hour, bbox=bbox, out_w=out_w, scale=cscale
                    )
                self._send_bytes(
                    200, png_bytes, "image/png",
                    cache_control=("private, max-age=3600" if q("run") else "no-store"),
                    etag=_make_png_etag(png_bytes),
                )
                return

            if path == "/api/aicon/layer.png":
                run_id = q("run") or self.state.aicon_engine.find_latest_complete_run()
                ref_run = q("ref_run", "").strip()
                mean_runs = _parse_mean_runs(run_id)
                merge_runs = _parse_merge_runs(run_id)
                param = q("param", "t2m")
                hour = int(q("hour", "24"))
                vmin_raw, vmax_raw, cutoff_raw, step_raw = q("vmin", ""), q("vmax", ""), q("cutoff", ""), q("step", "")
                vmin = _parse_finite_float(vmin_raw, "vmin") if vmin_raw != "" else None
                vmax = _parse_finite_float(vmax_raw, "vmax") if vmax_raw != "" else None
                cutoff = _parse_finite_float(cutoff_raw, "cutoff") if cutoff_raw != "" else None
                step = _parse_finite_float(step_raw, "step") if step_raw not in ("", "0") else None
                palette = q("palette", "default") or "default"
                bbox, out_w = _parse_bbox_query()
                if merge_runs:
                    png_bytes, legend = self.state.aicon_engine.render_merged_overlay_png(
                        run_id=run_id,
                        merge_run_ids=merge_runs,
                        param=param,
                        hour=hour,
                        vmin=vmin,
                        vmax=vmax,
                        cutoff=cutoff,
                        palette=palette,
                        step=step,
                        bbox=bbox,
                        out_w=out_w,
                    )
                elif mean_runs:
                    png_bytes, legend = self.state.aicon_engine.render_mean_overlay_png(
                        run_id=run_id,
                        ref_run_ids=mean_runs,
                        param=param,
                        hour=hour,
                        vmin=vmin,
                        vmax=vmax,
                        cutoff=cutoff,
                        palette=palette,
                        step=step,
                        bbox=bbox,
                        out_w=out_w,
                    )
                elif ref_run and ref_run != run_id:
                    png_bytes, legend = self.state.aicon_engine.render_diff_overlay_png(
                        run_id=run_id,
                        ref_run_id=ref_run,
                        param=param,
                        hour=hour,
                        vmin=vmin,
                        vmax=vmax,
                        cutoff=cutoff,
                        palette=palette,
                        bbox=bbox,
                        out_w=out_w,
                    )
                else:
                    png_bytes, legend = self.state.aicon_engine.render_overlay_png(
                        run_id=run_id,
                        param=param,
                        hour=hour,
                        vmin=vmin,
                        vmax=vmax,
                        cutoff=cutoff,
                        palette=palette,
                        step=step,
                        bbox=bbox,
                        out_w=out_w,
                    )
                leg_enc = urllib.parse.quote(json.dumps(legend, ensure_ascii=False))
                self._send_bytes(
                    200, png_bytes, "image/png",
                    extra_headers={"X-Legend-JSON": leg_enc},
                    cache_control=("private, max-age=3600" if q("run") else "no-store"),
                    etag=_make_png_etag(png_bytes, leg_enc),
                )
                return

            if path == "/api/aicon/region-stats":
                run_id = q("run") or self.state.aicon_engine.find_latest_complete_run()
                param = q("param", "t2m")
                hour = int(q("hour", "24"))
                region_id = q("region", "DE-ST") or "DE-ST"
                thr_raw = q("threshold", "")
                threshold = _parse_finite_float(thr_raw, "threshold") if thr_raw != "" else None
                op = q("op", "") or None
                skip_ts = q("skip_ts") in ("1", "true", "yes")
                ref_run = q("ref_run", "").strip()
                mean_runs = _parse_mean_runs(run_id)
                merge_runs = _parse_merge_runs(run_id)
                bbox, _ow = _parse_bbox_query()
                data = region_stats.compute_region_stats(
                    catalog=self.state.region_catalog,
                    model="aicon",
                    engine=self.state.aicon_engine,
                    run_id=run_id,
                    param=param,
                    hour=hour,
                    mode="det",
                    region_id=region_id,
                    threshold=threshold,
                    op=op,
                    ref_run=ref_run,
                    mean_runs=mean_runs,
                    merge_runs=merge_runs,
                    custom_bbox=bbox,
                    skip_ts=skip_ts,
                )
                self._send_json(200, data, head_only=head_only)
                return

            if path == "/api/aicon/region-compare":
                run_id = q("run") or self.state.aicon_engine.find_latest_complete_run()
                compare_raw = q("compare_runs", "")
                compare_runs = [x.strip() for x in compare_raw.split(",") if x.strip()][:4]
                param = q("param", "t2m")
                hour = int(q("hour", "24"))
                region_id = q("region", "DE-ST") or "DE-ST"
                thr_raw = q("threshold", "")
                threshold = _parse_finite_float(thr_raw, "threshold") if thr_raw != "" else None
                op = q("op", "") or None
                bbox, _ow = _parse_bbox_query()
                data = region_stats.compute_region_compare(
                    catalog=self.state.region_catalog,
                    model="aicon",
                    engine=self.state.aicon_engine,
                    run_id=run_id,
                    compare_runs=compare_runs,
                    param=param,
                    hour=hour,
                    region_id=region_id,
                    threshold=threshold,
                    op=op,
                    include_prob=False,
                    custom_bbox=bbox,
                )
                self._send_json(200, data)
                return

            if path == "/api/aicon/point":
                run_id = q("run") or self.state.aicon_engine.find_latest_complete_run()
                param = q("param", "t2m")
                hour = int(q("hour", "24"))
                lat = _parse_finite_float(q("lat", "51.0504"), "lat")
                lon = _parse_finite_float(q("lon", "13.7373"), "lon")
                skip_ts = q("skip_ts") in ("1", "true", "yes")
                merge_runs = _parse_merge_runs(run_id)
                if merge_runs:
                    data = self.state.aicon_engine.query_point_merged(
                        run_id=run_id, merge_run_ids=merge_runs, param=param, hour=hour, lat=lat, lon=lon, skip_ts=skip_ts
                    )
                else:
                    data = self.state.aicon_engine.query_point(
                        run_id=run_id, param=param, hour=hour, lat=lat, lon=lon, skip_ts=skip_ts
                    )
                self._send_json(200, data)
                return

            if path == "/api/aicon/point-compare":
                run_id = q("run") or self.state.aicon_engine.find_latest_complete_run()
                compare_raw = q("compare_runs", "")
                compare_runs = [x.strip() for x in compare_raw.split(",") if x.strip()][:4]
                param = q("param", "t2m")
                hour = int(q("hour", "24"))
                lat = _parse_finite_float(q("lat", "51.0504"), "lat")
                lon = _parse_finite_float(q("lon", "13.7373"), "lon")
                data = self.state.aicon_engine.query_point_compare(
                    run_id=run_id, compare_runs=compare_runs, param=param, hour=hour, lat=lat, lon=lon
                )
                self._send_json(200, data)
                return

            if d2_path == "/api/icon-d2/point-compare":
                run_id = q("run") or d2_eng.find_latest_complete_run()
                compare_raw = q("compare_runs", "")
                compare_runs = [x.strip() for x in compare_raw.split(",") if x.strip()][:4]
                param = q("param", d2_def_param)
                hour = int(q("hour", d2_def_hour))
                lat = _parse_finite_float(q("lat", "51.0504"), "lat")
                lon = _parse_finite_float(q("lon", "13.7373"), "lon")
                thr_raw = q("threshold", "")
                threshold = _parse_finite_float(thr_raw, "threshold") if thr_raw != "" else None
                op = q("op", "ge")
                gust_fast = q("gust_fast") in ("1", "true", "yes")
                include_prob = q("prob", "1") not in ("0", "false", "no")
                data = d2_eng.query_point_compare(
                    run_id=run_id,
                    compare_runs=compare_runs,
                    param=param,
                    hour=hour,
                    lat=lat,
                    lon=lon,
                    threshold=threshold,
                    op=op,
                    gust_fast=gust_fast,
                    include_prob=include_prob,
                )
                self._send_json(200, data)
                return

            if d2_path == "/api/icon-d2/point":
                run_id = q("run") or d2_eng.find_latest_complete_run()
                param = q("param", d2_def_param)
                hour = int(q("hour", d2_def_hour))
                lat = _parse_finite_float(q("lat", "51.0504"), "lat")
                lon = _parse_finite_float(q("lon", "13.7373"), "lon")
                thr_raw = q("threshold", "")
                threshold = _parse_finite_float(thr_raw, "threshold") if thr_raw != "" else None
                op = q("op", "ge")
                include_radar = q("radar") in ("1", "true", "yes")
                include_members = q("members") in ("1", "true", "yes")
                include_prob_ts = q("prob_ts") in ("1", "true", "yes")
                gust_fast = q("gust_fast") in ("1", "true", "yes")
                skip_ts = q("skip_ts") in ("1", "true", "yes")
                merge_runs = _parse_merge_runs(run_id)
                if merge_runs:
                    data = d2_eng.query_point_merged(
                        run_id=run_id,
                        merge_run_ids=merge_runs,
                        param=param,
                        hour=hour,
                        lat=lat,
                        lon=lon,
                        threshold=threshold,
                        op=op,
                        include_radar=include_radar,
                        include_members=include_members,
                        include_prob_ts=include_prob_ts,
                        gust_fast=gust_fast,
                        skip_ts=skip_ts,
                    )
                else:
                    data = d2_eng.query_point(
                        run_id=run_id,
                        param=param,
                        hour=hour,
                        lat=lat,
                        lon=lon,
                        threshold=threshold,
                        op=op,
                        include_radar=include_radar,
                        include_members=include_members,
                        include_prob_ts=include_prob_ts,
                        gust_fast=gust_fast,
                        skip_ts=skip_ts,
                    )
                self._send_json(200, data)
                return
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        except Exception as exc:
            print(f"[Portal API] Fehler bei {self.path}: {exc}", file=sys.stderr, flush=True)
            self._send_json(500, {"ok": False, "error": str(exc)}, head_only=head_only)
            return

        self._send_json(404, {"ok": False, "error": f"Unbekannter Pfad: {path}"}, head_only=head_only)

    def do_POST(self) -> None:
        try:
            self._handle_post()
        finally:
            self._drain_request_body()

    def _handle_post(self) -> None:
        path = urllib.parse.urlsplit(self.path).path
        require_loopback = path in (
            "/api/shutdown",
            "/api/portal/cloud-sync/config",
            "/api/portal/cloud-sync/github-trigger",
        )
        csrf_err = self._check_csrf(require_loopback=require_loopback)
        if csrf_err is not None:
            self._drain_request_body()
            self._send_json(csrf_err[0], {"ok": False, "error": csrf_err[1]})
            return

        if path in (
            "/api/portal/cache/clear",
            "/api/portal/preload",
            "/api/portal/cache/config",
            "/api/portal/cloud-sync/config",
            "/api/portal/cloud-sync/start",
            "/api/portal/cloud-sync/github-trigger",
            "/api/portal/notes",
            "/api/icon-eu/refresh-runs",
            "/api/icon-eu/preload",
            "/api/icon-eu/clear-old-cache",
            "/api/aifs/preload",
            "/api/aifs/clear-old-cache",
            "/api/ifs/refresh-runs",
            "/api/ifs/preload",
            "/api/ifs/clear-old-cache",
            "/api/aicon/preload",
            "/api/aicon/clear-old-cache",
            "/api/icon-d2/refresh-runs",
            "/api/icon-d2/preload",
            "/api/icon-d2/clear-old-cache",
            "/api/icon-ruc/refresh-runs",
            "/api/icon-ruc/preload",
            "/api/icon-ruc/clear-old-cache",
        ):
            try:
                self._cached_json_body = self._read_json_body()
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
                return
        else:
            self._cached_json_body = None

        if path == "/api/shutdown":
            self.close_connection = True
            self._send_json(200, {"ok": True, "message": "Server wird beendet."})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return

        if path == "/api/portal/cache/clear":
            try:
                body = self._read_json_body()
                self._send_json(200, self.state.clear_portal_cache(body))
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
            return

        if path == "/api/portal/preload":
            try:
                body = self._read_json_body()
                res = self.state.start_portal_preload(body)
                status = 202 if res.get("ok") else (409 if "läuft bereits" in str(res.get("error", "")) else 400)
                self._send_json(status, res)
            except Exception as exc:
                print(f"[Portal Preload] Fehler: {exc}", file=sys.stderr, flush=True)
                self._send_json(500, {"ok": False, "error": str(exc)})
            return

        if path == "/api/portal/preload-cancel":
            self._send_json(200, self.state.cancel_portal_preload())
            return

        if path == "/api/portal/cache/config":
            try:
                body = self._read_json_body()
                cfg = icon_d2_engine.save_cache_config(self.state.base_dir, body)
                if cfg.get("auto_prune_enabled"):
                    pruned = self.state.apply_auto_prune()
                else:
                    pruned = {
                        "removed": [],
                        "removed_count": 0,
                        "freed_mb": 0.0,
                        "max_runs": cfg["auto_prune_max_runs"],
                    }
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "cache_config": cfg,
                        "pruned": pruned,
                        "info": self.state.get_startup_info(fast=True),
                    },
                )
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
            return

        if path == "/api/portal/cloud-sync/config":
            try:
                body = self._read_json_body()
                prev_remote = self.state.cloud_sync.load_config().get("remote")
                new_cfg = self.state.cloud_sync.save_config(body)
                need_refresh = bool(body.get("refresh_manifest")) or (new_cfg.get("remote") != prev_remote)
                info = self.state.cloud_sync.get_info(
                    include_manifest=True,
                    force_manifest=need_refresh,
                    cached_only=not need_refresh,
                )
                self._send_json(200, {"ok": True, **info})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
            return

        if path == "/api/portal/cloud-sync/start":
            try:
                body = self._read_json_body()
                if any(k in body for k in ("remote", "max_runs_per_model", "auto_sync_on_start", "models", "model_order")):
                    self.state.cloud_sync.save_config(body)
                res = self.state.cloud_sync.start_sync(
                    models=body.get("models") if isinstance(body.get("models"), list) else None,
                    max_runs_per_model=body.get("max_runs_per_model"),
                    remote_override=body.get("remote") if isinstance(body.get("remote"), str) else None,
                )
                status = 202 if res.get("ok") else (409 if "läuft bereits" in str(res.get("error", "")) else 400)
                self._send_json(status, res)
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
            return

        if path == "/api/portal/cloud-sync/cancel":
            self._send_json(200, self.state.cloud_sync.cancel_sync())
            return

        if path == "/api/portal/cloud-sync/github-trigger":
            try:
                body = self._read_json_body()
                res = self.state.cloud_sync.trigger_github_workflow(
                    force_reload=bool(body.get("force", False)),
                )
                status = 202 if res.get("ok") else (409 if res.get("already_running") else 400)
                self._send_json(status, res)
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
            return

        if path == "/api/portal/notes":
            try:
                body = self._read_json_body()
                saved = self.state.save_notes(body.get("notes", []))
                self._send_json(200, {"ok": True, "notes": saved})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
            return

        if path == "/api/refresh":
            if not self.state.mosmix_lock.acquire(blocking=False):
                self._send_json(
                    409,
                    {"ok": False, "error": "Es läuft bereits eine MOSMIX-Aktualisierung."},
                )
                return
            try:
                self.state.mosmix_updating = True
                print("\n[MOSMIX Live-Reload] Anfrage erhalten...", flush=True)
                result = mosmix.run_update(
                    script_dir=self.state.base_dir,
                    output_dir=self.state.output_dir,
                    hours=self.state.mosmix_hours,
                    workers=self.state.workers,
                    refresh_stations=False,
                )
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "elapsed_s": result["elapsed_s"],
                        "ok_count": result["ok_count"],
                        "total_count": result["total_count"],
                        "errors": result["errors"],
                        "payload": result["payload"],
                    },
                )
            except Exception as exc:
                print(f"[MOSMIX Live-Reload] Fehler: {exc}", file=sys.stderr, flush=True)
                self._send_json(500, {"ok": False, "error": str(exc)})
            finally:
                self.state.mosmix_updating = False
                self.state.mosmix_lock.release()
            return

        if path == "/api/icon-eu/refresh-runs":
            try:
                body = self._read_json_body()
                gust_fast = bool(body.get("gust_fast"))
                meta = self.state.icon_eu_engine.get_meta(force_run_refresh=True, gust_fast=gust_fast)
                self._send_json(200, {"ok": True, "meta": self.state.enrich_eu_meta_with_aicon(meta, force_refresh=True)})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
            return

        if path == "/api/icon-eu/preload":
            try:
                body = self._read_json_body()
                run_id = body.get("run") or self.state.icon_eu_engine.find_latest_complete_run()
                scope = body.get("scope", "all_det")
                param = body.get("param", "t2m")
                eps_horizon = str(body.get("eps_horizon") or "120h")
                gust_fast = bool(body.get("gust_fast"))
                if scope in ("aicon_param", "aicon_surface"):
                    aicon_scope = "param_det" if scope == "aicon_param" else "surface_3h"
                    res = self.state.aicon_engine.start_preload_job(
                        run_id=run_id, scope=aicon_scope, param=param
                    )
                    self._send_json(202 if res.get("ok") else 409, res)
                    return
                res = self.state.icon_eu_engine.start_preload_job(
                    run_id=run_id,
                    scope=scope,
                    param=param,
                    eps_horizon=eps_horizon,
                    gust_fast=gust_fast,
                )
                self._send_json(202 if res.get("ok") else 409, res)
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            except Exception as exc:
                print(f"[ICON-EU Preload] Fehler: {exc}", file=sys.stderr, flush=True)
                self._send_json(500, {"ok": False, "error": str(exc)})
            return

        if path == "/api/icon-eu/preload-cancel":
            aicon_res = None
            if self.state._get_engine_preload_status(self.state.aicon_engine).get("running"):
                aicon_res = self.state.aicon_engine.cancel_preload_job()
            eu_res = self.state.icon_eu_engine.cancel_preload_job()
            out_res = dict(eu_res) if isinstance(eu_res, dict) else {"ok": True}
            if aicon_res is not None:
                out_res["aicon"] = aicon_res
            self._send_json(200, out_res)
            return

        if path == "/api/icon-eu/clear-old-cache":
            try:
                body = self._read_json_body()
                run_id = body.get("run") or self.state.icon_eu_engine.find_latest_complete_run()
                self._send_json(200, self.state.icon_eu_engine.clear_old_runs(keep_run_id=run_id))
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
            return

        if path == "/api/aifs/refresh-runs":
            try:
                meta = self.state.aifs_engine.get_meta(force_run_refresh=True)
                self._send_json(200, {"ok": True, "meta": meta})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
            return

        if path == "/api/aifs/preload":
            try:
                body = self._read_json_body()
                run_id = body.get("run") or self.state.aifs_engine.find_latest_complete_run()
                scope = body.get("scope", "all_det")
                param = body.get("param", "t2m")
                eps_horizon = str(body.get("eps_horizon") or "180h")
                res = self.state.aifs_engine.start_preload_job(
                    run_id=run_id,
                    scope=scope,
                    param=param,
                    eps_horizon=eps_horizon,
                )
                self._send_json(202 if res.get("ok") else 409, res)
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            except Exception as exc:
                print(f"[AIFS Preload] Fehler: {exc}", file=sys.stderr, flush=True)
                self._send_json(500, {"ok": False, "error": str(exc)})
            return

        if path == "/api/aifs/preload-cancel":
            self._send_json(200, self.state.aifs_engine.cancel_preload_job())
            return

        if path == "/api/aifs/clear-old-cache":
            try:
                body = self._read_json_body()
                run_id = body.get("run") or self.state.aifs_engine.find_latest_complete_run()
                self._send_json(200, self.state.aifs_engine.clear_old_runs(keep_run_id=run_id))
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
            return

        if path == "/api/ifs/refresh-runs":
            try:
                body = self._read_json_body()
                gust_fast = bool(body.get("gust_fast"))
                meta = self.state.ifs_engine.get_meta(force_run_refresh=True, gust_fast=gust_fast)
                self._send_json(200, {"ok": True, "meta": meta})
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
            return

        if path == "/api/ifs/preload":
            try:
                body = self._read_json_body()
                run_id = body.get("run") or self.state.ifs_engine.find_latest_complete_run()
                scope = body.get("scope", "all_det")
                param = body.get("param", "t2m")
                eps_horizon = str(body.get("eps_horizon") or "240h")
                gust_horizon = str(body.get("gust_horizon") or "180h")
                gust_fast = bool(body.get("gust_fast", True))
                res = self.state.ifs_engine.start_preload_job(
                    run_id=run_id, scope=scope, param=param,
                    eps_horizon=eps_horizon, gust_horizon=gust_horizon, gust_fast=gust_fast,
                )
                self._send_json(202 if res.get("ok") else 409, res)
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            except Exception as exc:
                print(f"[IFS Preload] Fehler: {exc}", file=sys.stderr, flush=True)
                self._send_json(500, {"ok": False, "error": str(exc)})
            return

        if path == "/api/ifs/preload-cancel":
            self._send_json(200, self.state.ifs_engine.cancel_preload_job())
            return

        if path == "/api/ifs/clear-old-cache":
            try:
                body = self._read_json_body()
                run_id = body.get("run") or self.state.ifs_engine.find_latest_complete_run()
                self._send_json(200, self.state.ifs_engine.clear_old_runs(keep_run_id=run_id))
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
            return

        if path == "/api/aicon/refresh-runs":
            try:
                meta = self.state.aicon_engine.get_meta(force_run_refresh=True)
                self._send_json(200, {"ok": True, "meta": meta})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
            return

        if path == "/api/aicon/preload":
            try:
                body = self._read_json_body()
                run_id = body.get("run") or self.state.aicon_engine.find_latest_complete_run()
                scope = body.get("scope", "surface_3h")
                param = body.get("param", "t2m")
                res = self.state.aicon_engine.start_preload_job(run_id=run_id, scope=scope, param=param)
                self._send_json(202 if res.get("ok") else 409, res)
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            except Exception as exc:
                print(f"[AICON Preload] Fehler: {exc}", file=sys.stderr, flush=True)
                self._send_json(500, {"ok": False, "error": str(exc)})
            return

        if path == "/api/aicon/preload-cancel":
            self._send_json(200, self.state.aicon_engine.cancel_preload_job())
            return

        if path == "/api/aicon/clear-old-cache":
            try:
                body = self._read_json_body()
                run_id = body.get("run") or self.state.aicon_engine.find_latest_complete_run()
                self._send_json(200, self.state.aicon_engine.clear_old_runs(keep_run_id=run_id))
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
            return

        d2_is_ruc = path.startswith("/api/icon-ruc/")
        d2_path = path.replace("/api/icon-ruc/", "/api/icon-d2/", 1) if d2_is_ruc else path
        d2_eng = self.state.icon_ruc_engine if d2_is_ruc else self.state.icon_engine
        d2_def_param = "tot_prec" if d2_is_ruc else "t2m"
        d2_log_label = "ICON-D2-RUC" if d2_is_ruc else "ICON-D2"

        if d2_path == "/api/icon-d2/refresh-runs":
            try:
                body = self._read_json_body()
                gust_fast = bool(body.get("gust_fast"))
                meta = d2_eng.get_meta(force_run_refresh=True, gust_fast=gust_fast)
                self._send_json(200, {"ok": True, "meta": meta})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
            return

        if d2_path == "/api/icon-d2/preload":
            try:
                body = self._read_json_body()
                run_id = body.get("run") or d2_eng.find_latest_complete_run()
                scope = body.get("scope")
                if not scope:
                    # Abwärtskompatibilität für kind=det|eps
                    kind = body.get("kind", "det")
                    scope = "param_eps" if kind == "eps" else "param_det"
                param = body.get("param", d2_def_param)
                gust_fast = bool(body.get("gust_fast"))
                res = d2_eng.start_preload_job(
                    run_id=run_id,
                    scope=scope,
                    param=param,
                    gust_fast=gust_fast,
                )
                status = 202 if res.get("ok") else 409
                self._send_json(status, res)
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            except Exception as exc:
                print(f"[{d2_log_label} Preload] Fehler: {exc}", file=sys.stderr, flush=True)
                self._send_json(500, {"ok": False, "error": str(exc)})
            return

        if d2_path == "/api/icon-d2/preload-cancel":
            self._send_json(200, d2_eng.cancel_preload_job())
            return

        if d2_path == "/api/icon-d2/clear-old-cache":
            try:
                body = self._read_json_body()
                run_id = body.get("run") or d2_eng.find_latest_complete_run()
                self._send_json(200, d2_eng.clear_old_runs(keep_run_id=run_id))
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
            return

        self._send_json(404, {"ok": False, "error": f"Unbekannter Pfad: {path}"})

    _QUIET_POLL_PATHS = (
        "/api/portal/preload-status",
        "/api/portal/status-lite",
        "/api/portal/cloud-sync/status",
        "/api/portal/cloud-sync/github-status",
        "/api/icon-d2/preload-status",
        "/api/icon-ruc/preload-status",
        "/api/icon-eu/preload-status",
        "/api/aifs/preload-status",
        "/api/ifs/preload-status",
        "/api/aicon/preload-status",
        "/api/health",
    )

    def log_message(self, fmt: str, *args: Any) -> None:
        msg = fmt % args
        path_only = getattr(self, "path", "").split("?", 1)[0]
        if path_only in self._QUIET_POLL_PATHS and ('" 200 ' in msg or '" 304 ' in msg):
            return
        if '" 304 ' in msg:
            return
        print(f"[HTTP] {self.address_string()} - {msg}", flush=True)


class ReusableThreadingHTTPServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, server_address: Any, RequestHandlerClass: Any) -> None:
        super().__init__(server_address, RequestHandlerClass)
        r_fd, w_fd = os.pipe()
        os.set_blocking(r_fd, False)
        os.set_blocking(w_fd, False)
        self._wake_r = r_fd
        self._wake_w = w_fd
        self._shutting_down = False
        self._stopped_evt = threading.Event()
        self._stopped_evt.set()

    def serve_forever(self, poll_interval: float = 0.5) -> None:
        self._shutting_down = False
        self._stopped_evt.clear()
        sel = selectors.DefaultSelector()
        try:
            sel.register(self, selectors.EVENT_READ, data="accept")
            sel.register(self._wake_r, selectors.EVENT_READ, data="wake")
            while not self._shutting_down:
                events = sel.select(timeout=None)
                for key, _mask in events:
                    if key.data == "wake":
                        try:
                            os.read(self._wake_r, 4096)
                        except OSError:
                            pass
                        if self._shutting_down:
                            return
                    else:
                        self._handle_request_noblock()
                self.service_actions()
        finally:
            sel.close()
            self._shutting_down = False
            self._stopped_evt.set()

    def shutdown(self) -> None:
        self._shutting_down = True
        try:
            os.write(self._wake_w, b"\x00")
        except OSError:
            pass
        self._stopped_evt.wait(timeout=5.0)

    def server_close(self) -> None:
        for attr in ("_wake_r", "_wake_w"):
            fd = getattr(self, attr, None)
            if fd is not None and fd >= 0:
                setattr(self, attr, -1)
                try:
                    os.close(fd)
                except OSError:
                    pass
        super().server_close()


def _probe_portal(port: int) -> Tuple[bool, str]:
    """Prüft, ob auf dem Port unser Wetter-Portal läuft und gibt (is_portal, code_sig) zurück."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1.5) as resp:
            if resp.status != 200:
                return False, ""
            data = json.loads(resp.read().decode("utf-8"))
            if data.get("ok") and data.get("portal"):
                return True, str(data.get("code_sig") or "")
            return False, ""
    except Exception:
        return False, ""


def _request_shutdown(port: int) -> None:
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/shutdown",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2.0):
            pass
    except Exception:
        pass


def bind_server_or_detect_portal(
    start_port: int,
    handler: Any,
    host: str = "0.0.0.0",
    max_tries: int = 20,
) -> Tuple[Optional[ReusableThreadingHTTPServer], int, str]:
    """Bindet an einen freien Port, erkennt aktuelle Instanzen oder ersetzt veraltete Server."""
    import time as _time

    def _try_bind(bind_host: str, port: int) -> Tuple[ReusableThreadingHTTPServer, str]:
        try:
            return ReusableThreadingHTTPServer((bind_host, port), handler), bind_host
        except PermissionError:
            if bind_host != "127.0.0.1":
                return ReusableThreadingHTTPServer(("127.0.0.1", port), handler), "127.0.0.1"
            raise

    for port in range(start_port, start_port + max_tries):
        try:
            httpd, actual_host = _try_bind(host, port)
            return httpd, port, actual_host
        except OSError as exc:
            if exc.errno != errno.EADDRINUSE:
                raise
            is_portal, remote_sig = _probe_portal(port)
            if is_portal and remote_sig == SERVER_CODE_SIG:
                return None, port, host
            if is_portal:
                print(f"   Veralteter Portal-Server auf Port {port} erkannt – starte neu...", flush=True)
                _request_shutdown(port)
                for _ in range(10):
                    _time.sleep(0.25)
                    try:
                        httpd, actual_host = _try_bind(host, port)
                        return httpd, port, actual_host
                    except OSError as exc2:
                        if exc2.errno != errno.EADDRINUSE:
                            raise
            print(f"   Port {port} ist bereits belegt, probiere Port {port + 1}...", flush=True)
    raise RuntimeError(
        f"Kein freier Port im Bereich {start_port}–{start_port + max_tries - 1} gefunden."
    )


def main() -> int:
    base_dir = pathlib.Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description="Startet das kombinierte Wetter-Prognose-Portal.")
    parser.add_argument("--host", default="0.0.0.0", help="Bind-Adresse (Standard: 0.0.0.0 für Mac + WLAN-Geräte).")
    parser.add_argument("--port", type=int, default=8765, help="Port (Standard: 8765).")
    parser.add_argument("--hours", type=int, default=72, help="MOSMIX-Stundenhorizont (Standard: 72).")
    parser.add_argument("--workers", type=int, default=12, help="Download-Threads (Standard: 12).")
    parser.add_argument("--no-open", action="store_true", help="Browser nicht automatisch öffnen.")
    args = parser.parse_args()
    url_early = f"http://127.0.0.1:{args.port}/"
    is_portal_early, sig_early = _probe_portal(args.port)
    if is_portal_early and sig_early == SERVER_CODE_SIG:
        print(f"\nℹ️  Das Wetter-Prognose-Portal läuft bereits unter: {url_early}", flush=True)
        if not args.no_open:
            webbrowser.open(url_early)
        return 0

    state = PortalState(base_dir=base_dir, mosmix_hours=args.hours, workers=args.workers)
    handler = functools.partial(PortalRequestHandler, portal_state=state)
    httpd, port, actual_host = bind_server_or_detect_portal(args.port, handler, host=args.host)
    state.bind_host = actual_host
    state.bind_port = port
    url = f"http://127.0.0.1:{port}/"

    if httpd is None:
        state.shutdown_resources()
        print(f"\nℹ️  Das Wetter-Prognose-Portal läuft bereits unter: {url}", flush=True)
        if not args.no_open:
            webbrowser.open(url)
        return 0

    prune_res = state.apply_auto_prune()
    if prune_res.get("removed_count", 0) > 0:
        print(
            f"   🧹 Auto-Cleanup: {prune_res['removed_count']} alte Läufe gelöscht (> {prune_res['max_runs']} Läufe/Modell, {prune_res['freed_mb']:.1f} MB frei)",
            flush=True,
        )

    lan_ip = cloud_sync.detect_lan_ip() if actual_host in ("0.0.0.0", "::") else None
    print(f"\n🌤️  Wetter-Prognose-Portal gestartet: {url}", flush=True)
    if lan_ip:
        print(f"   📱 Tablet / Handy (WLAN): http://{lan_ip}:{port}/", flush=True)
    print(f"   • ICON-D2 Deutschland : {url}icon-d2", flush=True)
    print(f"   • ICON-EU Europa      : {url}icon-eu", flush=True)
    print(f"   • ECMWF AIFS Europa   : {url}aifs", flush=True)
    print(f"   • DWD AICON Europa    : {url}aicon", flush=True)
    print(f"   • MOSMIX Sichtweiten  : {url}mosmix", flush=True)

    cs_info = state.cloud_sync.get_info(include_manifest=False)
    if cs_info.get("configured") and cs_info.get("config", {}).get("auto_sync_on_start"):
        print("   ☁️  Auto-Cloud-Sync aktiv – synchronisiere Google-Drive-Cache im Hintergrund…", flush=True)
        _sync_timer = threading.Timer(1.2, state.cloud_sync.start_sync)
        _sync_timer.daemon = True
        _sync_timer.start()

    print("   Zum Beenden dieses Terminal-Fenster schließen oder Strg+C drücken.\n", flush=True)

    if not args.no_open:
        _open_timer = threading.Timer(0.5, lambda: webbrowser.open(url))
        _open_timer.daemon = True
        _open_timer.start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nPortal wird beendet...", flush=True)
    finally:
        state.shutdown_resources()
        grib_mp_worker.shutdown_decode_pool()
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
