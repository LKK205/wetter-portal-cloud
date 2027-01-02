#!/usr/bin/env python3
"""
Gebietsmittelung (Flächenmittel & Gebietsstatistik) über Bundesländer, Regionen,
Landkreise und benutzerdefinierte Rechtecke für ICON-D2, ICON-EU, AICON und ECMWF AIFS.

Nutzt flächentreue cos(lat)-Gewichtung und exakte Polygon-Masken (matplotlib.path.Path)
mit schnellem In-Memory-Caching der Rastermasken.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import pathlib
import threading
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
from matplotlib.path import Path as MplPath

import aicon_engine
import aifs_engine
import ifs_engine
import icon_d2_engine as d2_mod
import icon_eu_engine as eu_mod
import icon_ruc_engine as ruc_mod


MACRO_REGIONS: List[Tuple[str, str, Tuple[str, ...]]] = [
    ("DE-ALL", "Deutschland (gesamt)", (
        "DE-BW", "DE-BY", "DE-BE", "DE-BB", "DE-HB", "DE-HH", "DE-HE", "DE-MV",
        "DE-NI", "DE-NW", "DE-RP", "DE-SL", "DE-SN", "DE-ST", "DE-SH", "DE-TH",
    )),
    ("REG-MITTE", "Mitteldeutschland (ST / SN / TH)", ("DE-ST", "DE-SN", "DE-TH")),
    ("REG-NORD", "Norddeutschland (SH / HH / NI / HB / MV)", ("DE-SH", "DE-HH", "DE-NI", "DE-HB", "DE-MV")),
    ("REG-OST", "Ostdeutschland (BB / BE / MV / SN / ST / TH)", ("DE-BB", "DE-BE", "DE-MV", "DE-SN", "DE-ST", "DE-TH")),
    ("REG-WEST", "Westdeutschland (NW / HE / RP / SL)", ("DE-NW", "DE-HE", "DE-RP", "DE-SL")),
    ("REG-SUED", "Süddeutschland (BY / BW)", ("DE-BY", "DE-BW")),
]


def _extract_polygons(geometry: Dict[str, Any]) -> List[List[np.ndarray]]:
    """Extrahiert eine Liste von Polygonen; jedes Polygon ist [outer_ring, hole1, ...], je als (N,2)-(lon,lat)-Array."""
    gtype = geometry.get("type")
    coords = geometry.get("coordinates")
    if not coords:
        return []
    raw_polys: List[Any] = []
    if gtype == "Polygon":
        raw_polys = [coords]
    elif gtype == "MultiPolygon":
        raw_polys = list(coords)
    else:
        return []

    out: List[List[np.ndarray]] = []
    for poly in raw_polys:
        rings: List[np.ndarray] = []
        for ring in poly:
            if not ring or len(ring) < 3:
                continue
            arr = np.asarray([[float(pt[0]), float(pt[1])] for pt in ring], dtype=np.float64)
            rings.append(arr)
        if rings:
            out.append(rings)
    return out


def _polygons_bbox(polygons: Sequence[Sequence[np.ndarray]]) -> Tuple[float, float, float, float]:
    """Gibt (lat_min, lat_max, lon_min, lon_max) zurück."""
    lon_lo, lon_hi = 999.0, -999.0
    lat_lo, lat_hi = 999.0, -999.0
    for poly in polygons:
        outer = poly[0]
        lon_lo = min(lon_lo, float(np.min(outer[:, 0])))
        lon_hi = max(lon_hi, float(np.max(outer[:, 0])))
        lat_lo = min(lat_lo, float(np.min(outer[:, 1])))
        lat_hi = max(lat_hi, float(np.max(outer[:, 1])))
    return lat_lo, lat_hi, lon_lo, lon_hi


def _polygons_centroid(polygons: Sequence[Sequence[np.ndarray]]) -> Tuple[float, float]:
    """Flächengewichteter näherungsweiser Schwerpunkt (lat, lon) über die Außenringe."""
    best_area = -1.0
    best_pt = (51.15, 10.45)
    total_w = 0.0
    sum_lon = 0.0
    sum_lat = 0.0
    for poly in polygons:
        outer = poly[0]
        x = outer[:, 0]
        y = outer[:, 1]
        # Shoelace-Fläche
        area = 0.5 * abs(float(np.sum(x[:-1] * y[1:] - x[1:] * y[:-1])))
        cx = float(np.mean(x))
        cy = float(np.mean(y))
        if area > best_area:
            best_area = area
            best_pt = (cy, cx)
        w = max(area, 1e-8)
        total_w += w
        sum_lon += cx * w
        sum_lat += cy * w
    if total_w > 0:
        return (sum_lat / total_w, sum_lon / total_w)
    return best_pt


def _point_in_polygons(lon: float, lat: float, polygons: Sequence[Sequence[np.ndarray]]) -> bool:
    pt = np.array([[lon, lat]], dtype=np.float64)
    for poly in polygons:
        if MplPath(poly[0]).contains_points(pt)[0]:
            in_hole = False
            for hole in poly[1:]:
                if MplPath(hole).contains_points(pt)[0]:
                    in_hole = True
                    break
            if not in_hole:
                return True
    return False


def _rasterize_polygons(
    polygons: Sequence[Sequence[np.ndarray]],
    lats_1d: np.ndarray,
    lons_1d: np.ndarray,
) -> Tuple[np.ndarray, bool]:
    """Erstellt eine (NY, NX)-Bool-Maske aller Gitterpunkte in `polygons`. Fallback: nächster Punkt zum Schwerpunkt."""
    ny = len(lats_1d)
    nx = len(lons_1d)
    mask = np.zeros((ny, nx), dtype=bool)
    lat_lo, lat_hi, lon_lo, lon_hi = _polygons_bbox(polygons)

    row_idx = np.where((lats_1d >= lat_lo - 1e-6) & (lats_1d <= lat_hi + 1e-6))[0]
    col_idx = np.where((lons_1d >= lon_lo - 1e-6) & (lons_1d <= lon_hi + 1e-6))[0]

    if row_idx.size > 0 and col_idx.size > 0:
        sub_lats = lats_1d[row_idx]
        sub_lons = lons_1d[col_idx]
        lon2d, lat2d = np.meshgrid(sub_lons, sub_lats)
        pts = np.column_stack((lon2d.ravel(), lat2d.ravel()))
        sub_mask = np.zeros(pts.shape[0], dtype=bool)
        for poly in polygons:
            outer = poly[0]
            p_lon_lo, p_lon_hi = float(np.min(outer[:, 0])), float(np.max(outer[:, 0]))
            p_lat_lo, p_lat_hi = float(np.min(outer[:, 1])), float(np.max(outer[:, 1]))
            cand = (
                (pts[:, 0] >= p_lon_lo)
                & (pts[:, 0] <= p_lon_hi)
                & (pts[:, 1] >= p_lat_lo)
                & (pts[:, 1] <= p_lat_hi)
            )
            if not np.any(cand):
                continue
            cand_pts = pts[cand]
            inside = MplPath(outer).contains_points(cand_pts)
            if np.any(inside):
                for hole in poly[1:]:
                    inside &= ~MplPath(hole).contains_points(cand_pts)
                cand_indices = np.where(cand)[0]
                sub_mask[cand_indices[inside]] = True
        mask[np.ix_(row_idx, col_idx)] = sub_mask.reshape(row_idx.size, col_idx.size)

    fallback = False
    if not np.any(mask):
        clat, clon = _polygons_centroid(polygons)
        r = int(np.argmin(np.abs(lats_1d - clat)))
        c = int(np.argmin(np.abs(lons_1d - clon)))
        mask[r, c] = True
        fallback = True
    return mask, fallback


def _outer_rings_for_frontend(polygons: Sequence[Sequence[np.ndarray]], max_pts_per_ring: int = 240) -> List[List[List[float]]]:
    """Gibt Außenringe als [[[lon, lat], ...], ...] für schnelles SVG-Highlighting auf der Karte zurück."""
    out: List[List[List[float]]] = []
    for poly in polygons:
        outer = poly[0]
        n = len(outer)
        if n < 3:
            continue
        if n > max_pts_per_ring:
            step = max(1, n // max_pts_per_ring)
            sub = outer[::step]
            if not np.allclose(sub[-1], outer[-1]):
                sub = np.vstack([sub, outer[-1:]])
        else:
            sub = outer
        out.append([[round(float(p[0]), 4), round(float(p[1]), 4)] for p in sub])
    return out


class RegionCatalog:
    """Verwaltet Bundesländer, Regionen und Landkreise inkl. gecachter Rastermasken."""

    def __init__(self, base_dir: pathlib.Path) -> None:
        self.base_dir = base_dir
        self.data_dir = base_dir / "data"
        self._lock = threading.Lock()
        self._loaded = False
        self._regions: Dict[str, Dict[str, Any]] = {}
        self._ordered_ids: List[str] = []
        self._mask_cache: Dict[Tuple[str, str], Tuple[np.ndarray, np.ndarray, bool]] = {}

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        with self._lock:
            if self._loaded:
                return
            states_by_id: Dict[str, Dict[str, Any]] = {}
            states_file = self.data_dir / "bundeslaender_de.geo.json"
            if states_file.exists():
                raw = json.loads(states_file.read_text(encoding="utf-8"))
                for feat in raw.get("features", []):
                    props = feat.get("properties") or {}
                    rid = str(props.get("id") or "").strip()
                    name = str(props.get("name") or rid).strip()
                    polys = _extract_polygons(feat.get("geometry") or {})
                    if not rid or not polys:
                        continue
                    bbox = _polygons_bbox(polys)
                    states_by_id[rid] = {
                        "id": rid,
                        "name": name,
                        "group": "state",
                        "state_code": rid.replace("DE-", ""),
                        "polygons": polys,
                        "bbox": [round(x, 4) for x in bbox],
                        "rings": _outer_rings_for_frontend(polys, max_pts_per_ring=220),
                    }

            # 1. Makro-Regionen (Deutschland, Mitteldeutschland, ...)
            for mid, mname, member_ids in MACRO_REGIONS:
                combined_polys: List[List[np.ndarray]] = []
                for sid in member_ids:
                    if sid in states_by_id:
                        combined_polys.extend(states_by_id[sid]["polygons"])
                if not combined_polys:
                    continue
                bbox = _polygons_bbox(combined_polys)
                self._regions[mid] = {
                    "id": mid,
                    "name": mname,
                    "group": "macro",
                    "state_code": "",
                    "polygons": combined_polys,
                    "bbox": [round(x, 4) for x in bbox],
                    "rings": _outer_rings_for_frontend(combined_polys, max_pts_per_ring=120),
                }
                self._ordered_ids.append(mid)

            # 2. Alle 16 Bundesländer alphabetisch
            for st in sorted(states_by_id.values(), key=lambda x: x["name"]):
                self._regions[st["id"]] = st
                self._ordered_ids.append(st["id"])

            # 3. Landkreise / kreisfreie Städte mit Bundesland-Zuordnung
            counties_file = self.data_dir / "landkreise_de.geo.json"
            if counties_file.exists():
                raw_lk = json.loads(counties_file.read_text(encoding="utf-8"))
                lk_items: List[Dict[str, Any]] = []
                state_list = list(states_by_id.values())
                for idx, feat in enumerate(raw_lk.get("features", [])):
                    props = feat.get("properties") or {}
                    name = str(props.get("name") or f"Kreis {idx + 1}").strip()
                    polys = _extract_polygons(feat.get("geometry") or {})
                    if not polys:
                        continue
                    bbox = _polygons_bbox(polys)
                    clat, clon = _polygons_centroid(polys)
                    st_code = ""
                    for st in state_list:
                        sb = st["bbox"]
                        if sb[0] <= clat <= sb[1] and sb[2] <= clon <= sb[3]:
                            if _point_in_polygons(clon, clat, st["polygons"]):
                                st_code = st["state_code"]
                                break
                    lk_items.append(
                        {
                            "id": f"LK-{idx:03d}",
                            "base_name": name,
                            "name": f"{name} ({st_code})" if st_code else name,
                            "group": "county",
                            "state_code": st_code,
                            "polygons": polys,
                            "bbox": [round(x, 4) for x in bbox],
                            "rings": _outer_rings_for_frontend(polys, max_pts_per_ring=120),
                        }
                    )
                # Doppelte Namen (z. B. Stadt/Landkreis) sauber nummerieren
                seen_names: Dict[str, int] = {}
                for it in lk_items:
                    seen_names[it["name"]] = seen_names.get(it["name"], 0) + 1
                dup_idx: Dict[str, int] = {}
                for it in lk_items:
                    nm = it["name"]
                    if seen_names.get(nm, 0) > 1:
                        c = dup_idx.get(nm, 0) + 1
                        dup_idx[nm] = c
                        it["name"] = f"{nm} #{c}"
                for it in sorted(lk_items, key=lambda x: x["name"].lower()):
                    self._regions[it["id"]] = it
                    self._ordered_ids.append(it["id"])

            self._loaded = True

    def list_regions(self) -> List[Dict[str, Any]]:
        self._ensure_loaded()
        return [
            {
                "id": self._regions[rid]["id"],
                "name": self._regions[rid]["name"],
                "group": self._regions[rid]["group"],
                "state_code": self._regions[rid]["state_code"],
                "bbox": self._regions[rid]["bbox"],
            }
            for rid in self._ordered_ids
        ]

    def get_region(self, region_id: str) -> Optional[Dict[str, Any]]:
        self._ensure_loaded()
        return self._regions.get(region_id)

    def get_mask_and_weights(
        self,
        region_id: str,
        grid_key: str,
        lats_1d: np.ndarray,
        lons_1d: np.ndarray,
        custom_bbox: Optional[Tuple[float, float, float, float]] = None,
    ) -> Tuple[np.ndarray, np.ndarray, bool, Dict[str, Any]]:
        """Gibt (mask_2d, weights_2d, fallback_nearest, region_meta) zurück."""
        if region_id == "CUSTOM_BBOX":
            if custom_bbox is None:
                raise ValueError("Für CUSTOM_BBOX müssen lat_min, lat_max, lon_min, lon_max angegeben werden.")
            lat_lo, lat_hi, lon_lo, lon_hi = custom_bbox
            if lat_lo > lat_hi:
                lat_lo, lat_hi = lat_hi, lat_lo
            if lon_lo > lon_hi:
                lon_lo, lon_hi = lon_hi, lon_lo
            lat_m = (lats_1d >= lat_lo) & (lats_1d <= lat_hi)
            lon_m = (lons_1d >= lon_lo) & (lons_1d <= lon_hi)
            mask = np.outer(lat_m, lon_m)
            fallback = False
            if not np.any(mask):
                r = int(np.argmin(np.abs(lats_1d - 0.5 * (lat_lo + lat_hi))))
                c = int(np.argmin(np.abs(lons_1d - 0.5 * (lon_lo + lon_hi))))
                mask[r, c] = True
                fallback = True
            cos_w = np.cos(np.radians(lats_1d)).astype(np.float64)[:, None]
            weights = np.where(mask, cos_w, 0.0)
            rings = [[[
                [round(lon_lo, 4), round(lat_lo, 4)],
                [round(lon_hi, 4), round(lat_lo, 4)],
                [round(lon_hi, 4), round(lat_hi, 4)],
                [round(lon_lo, 4), round(lat_hi, 4)],
                [round(lon_lo, 4), round(lat_lo, 4)],
            ]][0]]
            meta = {
                "id": "CUSTOM_BBOX",
                "name": f"Ausschnitt ({lat_lo:.2f}–{lat_hi:.2f}°N, {lon_lo:.2f}–{lon_hi:.2f}°E)",
                "group": "custom",
                "bbox": [round(lat_lo, 4), round(lat_hi, 4), round(lon_lo, 4), round(lon_hi, 4)],
                "rings": rings,
            }
            return mask, weights, fallback, meta

        reg = self.get_region(region_id)
        if reg is None:
            raise ValueError(f"Unbekanntes Gebiet: {region_id}")

        ckey = (region_id, grid_key)
        with self._lock:
            hit = self._mask_cache.get(ckey)
        if hit is None:
            mask, fallback = _rasterize_polygons(reg["polygons"], lats_1d, lons_1d)
            cos_w = np.cos(np.radians(lats_1d)).astype(np.float64)[:, None]
            weights = np.where(mask, cos_w, 0.0)
            with self._lock:
                self._mask_cache[ckey] = (mask, weights, fallback)
        else:
            mask, weights, fallback = hit

        meta = {
            "id": reg["id"],
            "name": reg["name"],
            "group": reg["group"],
            "bbox": reg["bbox"],
            "rings": reg["rings"],
        }
        return mask, weights, fallback, meta


def _weighted_spatial_stats(
    field: np.ndarray,
    mask: np.ndarray,
    weights: np.ndarray,
    digits: int = 2,
    threshold: Optional[float] = None,
    op: str = "ge",
) -> Dict[str, Any]:
    """Berechnet cos(lat)-gewichtetes Flächenmittel und räumliche Kennzahlen über maskierte Zellen."""
    fin = mask & np.isfinite(field)
    total_cells = int(np.sum(mask))
    valid_cells = int(np.sum(fin))
    if valid_cells == 0:
        return {
            "mean": None,
            "min": None,
            "p10": None,
            "p50": None,
            "p90": None,
            "max": None,
            "std": None,
            "valid_cells": 0,
            "total_cells": total_cells,
            "coverage_pct": 0.0,
            "area_hit_pct": None,
        }
    vals = field[fin].astype(np.float64)
    w = weights[fin].astype(np.float64)
    w_sum = float(np.sum(w))
    w_mean = float(np.sum(vals * w) / w_sum) if w_sum > 0 else float(np.mean(vals))
    w_var = float(np.sum(w * ((vals - w_mean) ** 2)) / w_sum) if w_sum > 0 else float(np.var(vals))
    p10, p50, p90 = np.percentile(vals, [10, 50, 90])

    area_hit_pct: Optional[float] = None
    if threshold is not None and math.isfinite(threshold):
        hits = (vals <= threshold) if op == "le" else (vals >= threshold)
        hit_w = float(np.sum(w[hits]))
        area_hit_pct = round((hit_w / w_sum) * 100.0, 1) if w_sum > 0 else round(float(np.mean(hits)) * 100.0, 1)

    return {
        "mean": round(w_mean, digits),
        "min": round(float(np.min(vals)), digits),
        "p10": round(float(p10), digits),
        "p50": round(float(p50), digits),
        "p90": round(float(p90), digits),
        "max": round(float(np.max(vals)), digits),
        "std": round(math.sqrt(max(0.0, w_var)), digits),
        "valid_cells": valid_cells,
        "total_cells": total_cells,
        "coverage_pct": round((valid_cells / max(total_cells, 1)) * 100.0, 1),
        "area_hit_pct": area_hit_pct,
    }


def _eps_member_area_means(
    stack: np.ndarray,
    mask: np.ndarray,
    weights: np.ndarray,
    digits: int = 2,
    threshold: Optional[float] = None,
    op: str = "ge",
) -> Dict[str, Any]:
    """Berechnet pro Ensemble-Member das cos(lat)-gewichtete Gebietsmittel und dessen Ensemble-Verteilung."""
    sub = stack[:, mask].astype(np.float64)  # (M, N_cells)
    w = weights[mask].astype(np.float64)     # (N_cells,)
    fin = np.isfinite(sub)
    w_mat = np.where(fin, w[None, :], 0.0)
    w_sum = np.sum(w_mat, axis=1)
    num = np.sum(np.where(fin, sub * w[None, :], 0.0), axis=1)
    m_means = np.where(w_sum > 0, num / np.maximum(w_sum, 1e-12), np.nan)
    valid = m_means[np.isfinite(m_means)]
    if valid.size == 0:
        return {
            "available": False,
            "members_count": int(stack.shape[0]),
            "mean": None,
            "p10": None,
            "p50": None,
            "p90": None,
            "min": None,
            "max": None,
            "spread": None,
            "prob": None,
            "members": [],
        }
    p10, p50, p90 = np.percentile(valid, [10, 50, 90])
    prob: Optional[float] = None
    if threshold is not None and math.isfinite(threshold):
        hits = np.sum((valid <= threshold) if op == "le" else (valid >= threshold))
        prob = round(float(hits / valid.size * 100.0), 1)
    return {
        "available": True,
        "members_count": int(stack.shape[0]),
        "mean": round(float(np.mean(valid)), digits),
        "p10": round(float(p10), digits),
        "p50": round(float(p50), digits),
        "p90": round(float(p90), digits),
        "min": round(float(np.min(valid)), digits),
        "max": round(float(np.max(valid)), digits),
        "spread": round(float(p90 - p10), digits),
        "prob": prob,
        "members": [round(float(x), digits) if math.isfinite(x) else None for x in m_means],
    }


def _weighted_scalar_mean(field: np.ndarray, mask: np.ndarray, weights: np.ndarray, digits: int = 2) -> Optional[float]:
    fin = mask & np.isfinite(field)
    if not np.any(fin):
        return None
    w = weights[fin].astype(np.float64)
    w_sum = float(np.sum(w))
    if w_sum <= 0:
        return None
    val = float(np.sum(field[fin].astype(np.float64) * w) / w_sum)
    return round(val, digits) if math.isfinite(val) else None


def _weighted_mean_masked_1d(vals_1d: np.ndarray, w_1d: np.ndarray, digits: int = 2) -> Optional[float]:
    fin = np.isfinite(vals_1d)
    if not np.any(fin):
        return None
    w = w_1d[fin]
    w_sum = float(np.sum(w))
    if w_sum <= 0:
        return None
    val = float(np.sum(vals_1d[fin] * w) / w_sum)
    return round(val, digits) if math.isfinite(val) else None


def _eps_member_area_stats_sub(
    sub_2d: np.ndarray,
    w_1d: np.ndarray,
    digits: int = 2,
    threshold: Optional[float] = None,
    op: str = "ge",
    include_prob: bool = True,
) -> Tuple[Optional[float], Optional[float], Optional[float], Optional[float], Optional[float], Optional[float]]:
    """Berechnet (mean, p10, p50, p90, spread, prob) über die cos(lat)-gewichteten Member-Gebietsmittel."""
    fin = np.isfinite(sub_2d)
    w_mat = np.where(fin, w_1d[None, :], 0.0)
    w_sum = np.sum(w_mat, axis=1)
    num = np.sum(np.where(fin, sub_2d * w_1d[None, :], 0.0), axis=1)
    m_means = np.where(w_sum > 0, num / np.maximum(w_sum, 1e-12), np.nan)
    valid = m_means[np.isfinite(m_means)]
    if valid.size == 0:
        return None, None, None, None, None, None
    p10, p50, p90 = np.percentile(valid, [10, 50, 90])
    mv = round(float(np.mean(valid)), digits)
    p10v = round(float(p10), digits)
    p50v = round(float(p50), digits)
    p90v = round(float(p90), digits)
    spv = round(float(p90 - p10), digits)
    prv: Optional[float] = None
    if include_prob and threshold is not None and math.isfinite(threshold):
        hits = np.sum((valid <= threshold) if op == "le" else (valid >= threshold))
        prv = round(float(hits / valid.size * 100.0), 1)
    return mv, p10v, p50v, p90v, spv, prv


def compute_region_stats(
    catalog: RegionCatalog,
    model: str,
    engine: Any,
    run_id: str,
    param: str,
    hour: int,
    mode: str,
    region_id: str,
    threshold: Optional[float] = None,
    op: str = "ge",
    gust_fast: bool = False,
    ref_run: str = "",
    mean_runs: Sequence[str] = (),
    merge_runs: Sequence[str] = (),
    custom_bbox: Optional[Tuple[float, float, float, float]] = None,
    aicon_eng: Optional[Any] = None,
    skip_ts: bool = False,
) -> Dict[str, Any]:
    """Berechnet vollständige Gebietsmittel-Statistiken inkl. 0..max_h Zeitverlauf für ein Modell."""
    model_norm = model.lower().strip()
    if model_norm == "icon-d2":
        param_cfg = d2_mod.PARAM_CONFIG
        det_lats, det_lons, det_key = d2_mod.LATS, d2_mod.LONS, "d2"
        eps_lats, eps_lons, eps_key = d2_mod.LATS, d2_mod.LONS, "d2"
        max_h = 48
        ts_all_hours = d2_mod.HOURS_1H
        eps_step = 1
        model_label = "ICON-D2"
    elif model_norm == "icon-ruc":
        param_cfg = ruc_mod.RUC_PARAM_CONFIG
        det_lats, det_lons, det_key = d2_mod.LATS, d2_mod.LONS, "d2"
        eps_lats, eps_lons, eps_key = d2_mod.LATS, d2_mod.LONS, "d2"
        max_h = ruc_mod.RUC_MAX_HOUR
        ts_all_hours = ruc_mod.RUC_HOURS_1H
        eps_step = 1
        model_label = "ICON-D2-RUC"
    elif model_norm == "icon-eu":
        param_cfg = eu_mod.EU_PARAM_CONFIG
        det_lats, det_lons, det_key = eu_mod.EU_LATS_DET, eu_mod.EU_LONS_DET, "eu_det"
        eps_lats, eps_lons, eps_key = eu_mod.EU_LATS_EPS, eu_mod.EU_LONS_EPS, "eu_eps"
        max_h = 120
        ts_all_hours = eu_mod.EU_HOURS_DET
        eps_step = 6
        model_label = "ICON-EU"
    elif model_norm == "aifs":
        param_cfg = aifs_engine.AIFS_PARAM_CONFIG
        det_lats, det_lons, det_key = aifs_engine.AIFS_LATS, aifs_engine.AIFS_LONS, "aifs"
        eps_lats, eps_lons, eps_key = aifs_engine.AIFS_LATS, aifs_engine.AIFS_LONS, "aifs"
        max_h = aifs_engine.AIFS_MAX_HOUR
        ts_all_hours = aifs_engine.AIFS_HOURS
        eps_step = 6
        model_label = "ECMWF AIFS"
    elif model_norm == "ifs":
        param_cfg = ifs_engine.IFS_PARAM_CONFIG
        det_lats, det_lons, det_key = ifs_engine.IFS_DET_LATS, ifs_engine.IFS_DET_LONS, "eu_eps"
        eps_lats, eps_lons, eps_key = ifs_engine.IFS_EPS_LATS, ifs_engine.IFS_EPS_LONS, "aifs"
        max_h = engine.param_max_hour(run_id, param)
        ts_all_hours = engine.valid_hours_for_param(run_id, param, mode="det")
        eps_step = 6
        model_label = "ECMWF IFS"
    elif model_norm == "aicon":
        param_cfg = aicon_engine.AICON_PARAM_CONFIG
        det_lats, det_lons, det_key = aicon_engine.AICON_LATS, aicon_engine.AICON_LONS, "eu_eps"
        eps_lats, eps_lons, eps_key = aicon_engine.AICON_LATS, aicon_engine.AICON_LONS, "eu_eps"
        max_h = engine.get_run_max_hour(run_id)
        ts_all_hours = list(range(0, max_h + 1, aicon_engine.AICON_STEP_H))
        eps_step = 0
        model_label = "DWD AICON"
    else:
        raise ValueError(f"Unbekanntes Modell für Gebietsmittel: {model}")

    if param not in param_cfg:
        raise ValueError(f"Unbekannter Parameter für {model_label}: {param}")
    cfg = param_cfg[param]
    eps_supported = bool(cfg.get("eps_supported", False)) and model_norm != "aicon"
    decs = int(cfg.get("decimals", 1))
    digits = 1 if decs == 0 else 2
    thr = cfg["default_threshold"] if threshold is None else float(threshold)
    op_norm = "le" if op == "le" else "ge"
    eff_mode = "det" if model_norm == "aicon" else (mode if mode in d2_mod.VALID_MODES else "det")
    if eff_mode != "det" and not eps_supported:
        eff_mode = "det"

    det_mask, det_w, det_fb, reg_meta = catalog.get_mask_and_weights(
        region_id, det_key, det_lats, det_lons, custom_bbox=custom_bbox
    )
    if eps_key == det_key:
        eps_mask, eps_w, eps_fb = det_mask, det_w, det_fb
    else:
        eps_mask, eps_w, eps_fb, _ = catalog.get_mask_and_weights(
            region_id, eps_key, eps_lats, eps_lons, custom_bbox=custom_bbox
        )

    clean_merge_runs = [str(r).strip() for r in merge_runs if str(r or "").strip() and str(r).strip() != run_id][:4]
    clean_mean_runs = [str(r).strip() for r in mean_runs if str(r or "").strip() and str(r).strip() != run_id][:4]
    clean_ref_run = str(ref_run or "").strip()
    if clean_ref_run == run_id:
        clean_ref_run = ""

    # Aktiven Karten-Layer berechnen (inkl. Kombi-Lauf, Lauf-Mittel oder Lauf-Diff!)
    active_kind = "normal"
    active_legend: Dict[str, Any] = {}
    per_run_area: List[Dict[str, Any]] = []
    merged_info: Optional[Dict[str, Any]] = None
    if clean_merge_runs:
        active_kind = "merge"
        if model_norm == "aicon":
            active_field, active_legend, _c, _b = engine.compute_merged_layer(
                run_id=run_id, merge_run_ids=clean_merge_runs, param=param, hour=hour
            )
        elif model_norm in ("icon-d2", "icon-ruc", "icon-eu"):
            active_field, active_legend, _c, _b = engine.compute_merged_layer(
                run_id=run_id, merge_run_ids=clean_merge_runs, param=param, hour=hour,
                mode=eff_mode, threshold=thr, op=op_norm, gust_fast=gust_fast,
            )
        else:
            active_field, active_legend, _c, _b = engine.compute_merged_layer(
                run_id=run_id, merge_run_ids=clean_merge_runs, param=param, hour=hour,
                mode=eff_mode, threshold=thr, op=op_norm,
            )
        merged_info = {
            "det_count": int(active_legend.get("det_count", 1 + len(clean_merge_runs))),
            "eps_member_count": int(active_legend.get("eps_member_count", 0)),
            "overlap_min_h": int(active_legend.get("overlap_min_h", 0)),
            "overlap_max_h": int(active_legend.get("overlap_max_h", max_h)),
        }
        used_runs = active_legend.get("used_runs") or [run_id]
        aligned_from = active_legend.get("aligned_from")
        common_start_dt = d2_mod.parse_run_dt(aligned_from) if aligned_from else None
        use_mask, use_w = (det_mask, det_w) if eff_mode == "det" else (eps_mask, eps_w)
        for rid in used_runs:
            rmax_r = engine.get_run_max_hour(rid) if model_norm == "aicon" else (engine.param_max_hour(rid, param) if model_norm == "ifs" else max_h)
            rh, dh = d2_mod.compute_ref_hour(run_id, rid, hour, rmax_r)
            if rh is None:
                continue
            align_h = 0
            if common_start_dt is not None:
                cand = int(round((common_start_dt - d2_mod.parse_run_dt(rid)).total_seconds() / 3600.0))
                if 0 < cand <= rh:
                    align_h = cand
            if model_norm == "aicon":
                rf = engine._get_aligned_field(rid, param, rh, align_start_h=align_h)
            elif model_norm in ("icon-d2", "icon-ruc", "icon-eu"):
                rf = engine._get_aligned_field(rid, param, rh, eff_mode, thr, op_norm, gust_fast=gust_fast, align_start_h=align_h)
            else:
                rf = engine._get_aligned_field(rid, param, rh, eff_mode, thr, op_norm, align_start_h=align_h)
            r_mean = _weighted_scalar_mean(rf, use_mask, use_w, digits=digits)
            per_run_area.append({
                "run_id": rid,
                "label": d2_mod.format_run_short(rid),
                "lead_h": rh,
                "delta_h": dh,
                "mean": r_mean,
            })
    elif clean_mean_runs:
        active_kind = "mean"
        if model_norm == "aicon":
            active_field, active_legend, _c, _b = engine.compute_mean_layer(
                run_id=run_id, ref_run_ids=clean_mean_runs, param=param, hour=hour
            )
        elif model_norm in ("icon-d2", "icon-ruc", "icon-eu"):
            active_field, active_legend, _c, _b = engine.compute_mean_layer(
                run_id=run_id, ref_run_ids=clean_mean_runs, param=param, hour=hour,
                mode=eff_mode, threshold=thr, op=op_norm, gust_fast=gust_fast,
            )
        else:
            active_field, active_legend, _c, _b = engine.compute_mean_layer(
                run_id=run_id, ref_run_ids=clean_mean_runs, param=param, hour=hour,
                mode=eff_mode, threshold=thr, op=op_norm,
            )
        # Einzelne Läufe ebenfalls als Gebietsmittel ausweisen
        used_runs = active_legend.get("used_runs") or [run_id]
        aligned_from = active_legend.get("aligned_from")
        common_start_dt = d2_mod.parse_run_dt(aligned_from) if aligned_from else None
        use_mask, use_w = (det_mask, det_w) if eff_mode == "det" else (eps_mask, eps_w)
        for rid in used_runs:
            rmax_r = engine.get_run_max_hour(rid) if model_norm == "aicon" else (engine.param_max_hour(rid, param) if model_norm == "ifs" else max_h)
            rh, dh = d2_mod.compute_ref_hour(run_id, rid, hour, rmax_r)
            if rh is None:
                continue
            align_h = 0
            if common_start_dt is not None:
                cand = int(round((common_start_dt - d2_mod.parse_run_dt(rid)).total_seconds() / 3600.0))
                if 0 < cand <= rh:
                    align_h = cand
            if model_norm == "aicon":
                rf = engine._get_aligned_field(rid, param, rh, align_start_h=align_h)
            elif model_norm in ("icon-d2", "icon-ruc", "icon-eu"):
                rf = engine._get_aligned_field(rid, param, rh, eff_mode, thr, op_norm, gust_fast=gust_fast, align_start_h=align_h)
            else:
                rf = engine._get_aligned_field(rid, param, rh, eff_mode, thr, op_norm, align_start_h=align_h)
            r_mean = _weighted_scalar_mean(rf, use_mask, use_w, digits=digits)
            per_run_area.append({
                "run_id": rid,
                "label": d2_mod.format_run_short(rid),
                "lead_h": rh,
                "delta_h": dh,
                "mean": r_mean,
            })
    elif clean_ref_run:
        active_kind = "diff"
        if model_norm == "aicon":
            active_field, active_legend, _c = engine.compute_diff_layer(
                run_id=run_id, ref_run_id=clean_ref_run, param=param, hour=hour
            )
        elif model_norm in ("icon-d2", "icon-ruc", "icon-eu"):
            active_field, active_legend, _c = engine.compute_diff_layer(
                run_id=run_id, ref_run_id=clean_ref_run, param=param, hour=hour,
                mode=eff_mode, threshold=thr, op=op_norm, gust_fast=gust_fast,
            )
        else:
            active_field, active_legend, _c = engine.compute_diff_layer(
                run_id=run_id, ref_run_id=clean_ref_run, param=param, hour=hour,
                mode=eff_mode, threshold=thr, op=op_norm,
            )
    else:
        if model_norm == "aicon":
            active_field, active_legend, _c, _b = engine.compute_layer(run_id=run_id, param=param, hour=hour)
        elif model_norm in ("icon-d2", "icon-ruc", "icon-eu"):
            active_field, active_legend, _c, _b = engine.compute_layer(
                run_id=run_id, param=param, hour=hour, mode=eff_mode, threshold=thr, op=op_norm, gust_fast=gust_fast
            )
        else:
            active_field, active_legend, _c, _b = engine.compute_layer(
                run_id=run_id, param=param, hour=hour, mode=eff_mode, threshold=thr, op=op_norm
            )

    active_is_eps = eff_mode != "det"
    act_mask = eps_mask if active_is_eps else det_mask
    act_w = eps_w if active_is_eps else det_w
    act_fb = eps_fb if active_is_eps else det_fb
    act_unit = active_legend.get("unit") or ("%" if eff_mode == "eps_prob" else cfg["unit"])
    act_digits = 1 if (eff_mode == "eps_prob" or decs == 0) else 2
    active_stats = _weighted_spatial_stats(
        active_field,
        act_mask,
        act_w,
        digits=act_digits,
        threshold=None if (active_kind == "diff" or eff_mode in ("eps_prob", "eps_spread")) else thr,
        op=op_norm,
    )

    # Hauptlauf-Gebietsstats zum gewählten Zeitpunkt (aus Cache oder aktiv geladen)
    def _get_det(rid: str, p: str, h: int) -> np.ndarray:
        if model_norm in ("icon-d2", "icon-ruc"):
            return engine.get_derived_det(rid, p, h)
        return engine.get_det_grid(rid, p, h)

    def _get_eps(rid: str, p: str, h: int) -> np.ndarray:
        if model_norm in ("icon-d2", "icon-ruc"):
            return engine.get_derived_eps(rid, p, h, gust_fast=gust_fast)
        if model_norm == "icon-eu":
            return engine.get_eps_grid(rid, p, h, gust_fast=gust_fast)
        return engine.get_eps_grid(rid, p, h)

    def _is_eps_cached(rid: str, p: str, h: int, files_set: Optional[set] = None) -> bool:
        if not eps_supported:
            return False
        if eps_step > 1 and (h % eps_step != 0):
            return False
        if model_norm in ("icon-d2", "icon-ruc", "icon-eu"):
            return bool(engine.is_eps_cached(rid, p, h, gust_fast=gust_fast, files_set=files_set))
        return bool(engine.is_eps_cached(rid, p, h, files_set=files_set))

    det_stats: Optional[Dict[str, Any]] = None
    if active_kind == "normal" and eff_mode == "det":
        det_stats = active_stats
    elif engine.is_det_cached(run_id, param, hour):
        det_stats = _weighted_spatial_stats(
            _get_det(run_id, param, hour), det_mask, det_w, digits=digits, threshold=thr, op=op_norm
        )

    # EPS-Gebietsmittel-Verteilung über alle Member (wenn aktiv oder bereits gecacht)
    eps_area: Dict[str, Any] = {"available": False, "members_count": 0}
    if eps_supported and (eps_step <= 1 or hour % eps_step == 0):
        if active_kind == "merge" and model_norm != "aicon":
            try:
                all_m_runs = [run_id] + clean_merge_runs
                all_cached = all(
                    (rh := d2_mod.compute_ref_hour(run_id, rid, hour, max_h)[0]) is not None and _is_eps_cached(rid, param, rh)
                    for rid in all_m_runs
                )
                if active_is_eps or all_cached:
                    pooled_stack, m_meta = (
                        engine.get_merged_eps_stack(run_id, clean_merge_runs, param, hour, gust_fast=gust_fast)
                        if model_norm in ("icon-d2", "icon-ruc", "icon-eu")
                        else engine.get_merged_eps_stack(run_id, clean_merge_runs, param, hour)
                    )
                    eps_area = _eps_member_area_means(pooled_stack, eps_mask, eps_w, digits=digits, threshold=thr, op=op_norm)
                    if merged_info is not None:
                        merged_info["eps_member_count"] = int(m_meta.get("eps_member_count", pooled_stack.shape[0]))
                    if eff_mode == "eps_mean":
                        eps_area["spatial_min"] = active_stats["min"]
                        eps_area["spatial_max"] = active_stats["max"]
                    else:
                        s_mean = np.nanmean(pooled_stack, axis=0)
                        sp_st = _weighted_spatial_stats(s_mean.astype(np.float32), eps_mask, eps_w, digits=digits)
                        eps_area["spatial_min"] = sp_st["min"]
                        eps_area["spatial_max"] = sp_st["max"]
            except Exception:
                pass
        else:
            eps_ready = (active_kind == "normal" and active_is_eps) or _is_eps_cached(run_id, param, hour)
            if eps_ready:
                eps_stack = _get_eps(run_id, param, hour)
                eps_area = _eps_member_area_means(eps_stack, eps_mask, eps_w, digits=digits, threshold=thr, op=op_norm)
                # Räumliche Spanne des EPS-Mittel-Feldes zusätzlich berechnen
                if active_kind == "normal" and eff_mode == "eps_mean":
                    eps_area["spatial_min"] = active_stats["min"]
                    eps_area["spatial_max"] = active_stats["max"]
                else:
                    s_mean, _p10, _p50, _p90 = (
                        engine._get_eps_summary(run_id, param, hour, gust_fast=gust_fast)
                        if model_norm in ("icon-d2", "icon-ruc", "icon-eu")
                        else engine._get_eps_summary(run_id, param, hour)
                    )
                    sp_st = _weighted_spatial_stats(s_mean.astype(np.float32), eps_mask, eps_w, digits=digits)
                    eps_area["spatial_min"] = sp_st["min"]
                    eps_area["spatial_max"] = sp_st["max"]

    # Zeitverlauf des Gebietsmittels über alle gecachten Zeitschritte (sehr schnell!)
    run_dt = d2_mod.parse_run_dt(run_id)
    timeseries: Optional[List[Dict[str, Any]]] = None
    if not skip_ts:
        ts_hours = d2_mod.utc00_hours_for_run(run_id, max_h) if param in d2_mod.PARAMS_24H else ts_all_hours
        timeseries = []
        run_files = engine._list_run_files(run_id) if hasattr(engine, "_list_run_files") else None
        aicon_files = (
            aicon_eng._list_run_files(run_id)
            if (model_norm == "icon-eu" and aicon_eng is not None and hasattr(aicon_eng, "_list_run_files"))
            else None
        )

        # Optional: AICON-Overlay-Zeitreihe im ICON-EU-Modus (nur gecachte Schritte)
        aicon_mask = None
        aicon_w = None
        aicon_max_h = 0
        if model_norm == "icon-eu" and aicon_eng is not None and param in aicon_engine.AICON_PARAM_CONFIG and aicon_eng.grid_cache_path.exists():
            aicon_mask, aicon_w, _afb, _ = catalog.get_mask_and_weights(
                region_id, "eu_eps", aicon_engine.AICON_LATS, aicon_engine.AICON_LONS, custom_bbox=custom_bbox
            )
            aicon_max_h = aicon_eng.get_run_max_hour(run_id)

        for h in ts_hours:
            det_c = engine.is_det_cached(run_id, param, h, files_set=run_files)
            eps_c = _is_eps_cached(run_id, param, h, files_set=run_files)
            if model_norm in ("icon-d2", "icon-ruc") and param not in d2_mod.PARAMS_24H and not det_c and not eps_c and (h % 3 != 0):
                continue
            vdt = run_dt + dt.timedelta(hours=h)
            d_mean = d_min = d_max = None
            if det_c:
                g = _get_det(run_id, param, h)
                fin = det_mask & np.isfinite(g)
                if np.any(fin):
                    vals = g[fin].astype(np.float64)
                    w = det_w[fin]
                    ws = float(np.sum(w))
                    if ws > 0:
                        d_mean = round(float(np.sum(vals * w) / ws), digits)
                        d_min = round(float(np.min(vals)), digits)
                        d_max = round(float(np.max(vals)), digits)

            e_mean = e_p10 = e_p50 = e_p90 = None
            if eps_c:
                s_mean, s_p10, s_p50, s_p90 = (
                    engine._get_eps_summary(run_id, param, h, gust_fast=gust_fast)
                    if model_norm in ("icon-d2", "icon-ruc", "icon-eu")
                    else engine._get_eps_summary(run_id, param, h)
                )
                # Flächenmittel des EPS-Mittel-Feldes == Mittel der Member-Flächenmittel!
                e_mean = _weighted_scalar_mean(s_mean.astype(np.float32), eps_mask, eps_w, digits=digits)
                e_p10 = _weighted_scalar_mean(s_p10.astype(np.float32), eps_mask, eps_w, digits=digits)
                e_p50 = _weighted_scalar_mean(s_p50.astype(np.float32), eps_mask, eps_w, digits=digits)
                e_p90 = _weighted_scalar_mean(s_p90.astype(np.float32), eps_mask, eps_w, digits=digits)

            a_mean = None
            if aicon_mask is not None and aicon_w is not None and aicon_eng is not None and h <= aicon_max_h and h % 3 == 0:
                if aicon_eng.is_det_cached(run_id, param, h, files_set=aicon_files):
                    no_z = param in ("tot_prec", "snow_prec") or param in aicon_engine.AICON_PREC_WINDOWS or param in aicon_engine.AICON_SNOW_WINDOWS
                    if not (no_z and h == 0):
                        a_mean = _weighted_scalar_mean(aicon_eng.get_det_grid(run_id, param, h), aicon_mask, aicon_w, digits=digits)

            timeseries.append(
                {
                    "hour": int(h),
                    "time_local": d2_mod.format_local_dt(vdt, short=False),
                    "time_short": d2_mod.format_local_dt(vdt, short=True),
                    "det_mean": d_mean,
                    "det_min": d_min,
                    "det_max": d_max,
                    "eps_mean": e_mean,
                    "eps_p10": e_p10,
                    "eps_p50": e_p50,
                    "eps_p90": e_p90,
                    "aicon_mean": a_mean,
                }
            )

    vdt_now = run_dt + dt.timedelta(hours=hour)
    return {
        "ok": True,
        "model": model_norm,
        "model_label": model_label,
        "run_id": run_id,
        "run_short": d2_mod.format_run_short(run_id),
        "param": param,
        "label": cfg["label"],
        "unit": cfg["unit"],
        "active_unit": act_unit,
        "decimals": decs,
        "mode": eff_mode,
        "active_kind": active_kind,
        "active_title": active_legend.get("title") or cfg["label"],
        "hour": int(hour),
        "time_local": d2_mod.format_local_dt(vdt_now, short=False),
        "time_short": d2_mod.format_local_dt(vdt_now, short=True),
        "threshold": thr,
        "op": op_norm,
        "eps_supported": eps_supported,
        "eps_step": eps_step,
        "region": reg_meta,
        "fallback_nearest": bool(act_fb),
        "active_stats": active_stats,
        "det_stats": det_stats,
        "eps_area": eps_area,
        "per_run_area": per_run_area,
        "used_runs": active_legend.get("used_runs") or ([run_id] if active_kind == "normal" else []),
        "skipped_runs": active_legend.get("skipped_runs") or [],
        "aligned_from": active_legend.get("aligned_from"),
        "merged_info": merged_info,
        "ref_run": clean_ref_run or None,
        "timeseries": timeseries,
        "ts_skipped": bool(skip_ts),
    }


def compute_region_compare(
    catalog: RegionCatalog,
    model: str,
    engine: Any,
    run_id: str,
    compare_runs: Sequence[str],
    param: str,
    hour: int,
    region_id: str,
    threshold: Optional[float] = None,
    op: str = "ge",
    gust_fast: bool = False,
    include_prob: bool = True,
    custom_bbox: Optional[Tuple[float, float, float, float]] = None,
) -> Dict[str, Any]:
    """Berechnet zeitlich (valid_utc) abgeglichene Gebietsmittel-Zeitreihen für bis zu 4 Läufe (Det & EPS)."""
    model_norm = model.lower().strip()
    if model_norm == "icon-d2":
        param_cfg = d2_mod.PARAM_CONFIG
        det_lats, det_lons, det_key = d2_mod.LATS, d2_mod.LONS, "d2"
        eps_lats, eps_lons, eps_key = d2_mod.LATS, d2_mod.LONS, "d2"
        max_h = 48
        det_step = 1
        eps_step = 1
        model_label = "ICON-D2"
        align_params: Tuple[str, ...] = ("tot_prec", "snow_prec", "dh_snow")
        invalid_h0_params: Tuple[str, ...] = ("gust6h", "gust24h", "sun6h", "sun12h")
    elif model_norm == "icon-ruc":
        param_cfg = ruc_mod.RUC_PARAM_CONFIG
        det_lats, det_lons, det_key = d2_mod.LATS, d2_mod.LONS, "d2"
        eps_lats, eps_lons, eps_key = d2_mod.LATS, d2_mod.LONS, "d2"
        max_h = ruc_mod.RUC_MAX_HOUR
        det_step = 1
        eps_step = 1
        model_label = "ICON-D2-RUC"
        align_params = ("tot_prec",)
        invalid_h0_params = ("gust1h", "gust6h", "gust24h", "sun1h", "sun6h", "sun12h")
    elif model_norm == "icon-eu":
        param_cfg = eu_mod.EU_PARAM_CONFIG
        det_lats, det_lons, det_key = eu_mod.EU_LATS_DET, eu_mod.EU_LONS_DET, "eu_det"
        eps_lats, eps_lons, eps_key = eu_mod.EU_LATS_EPS, eu_mod.EU_LONS_EPS, "eu_eps"
        max_h = 120
        det_step = 3
        eps_step = 6
        model_label = "ICON-EU"
        align_params = ("tot_prec", "snow_prec")
        invalid_h0_params = ("gust6h", "gust24h", "sun12h", "sun24h")
    elif model_norm == "aifs":
        param_cfg = aifs_engine.AIFS_PARAM_CONFIG
        det_lats, det_lons, det_key = aifs_engine.AIFS_LATS, aifs_engine.AIFS_LONS, "aifs"
        eps_lats, eps_lons, eps_key = aifs_engine.AIFS_LATS, aifs_engine.AIFS_LONS, "aifs"
        max_h = aifs_engine.AIFS_MAX_HOUR
        det_step = 6
        eps_step = 6
        model_label = "ECMWF AIFS"
        align_params = ("tot_prec", "snow_prec")
        invalid_h0_params = ("sun12h", "sun24h")
    elif model_norm == "ifs":
        param_cfg = ifs_engine.IFS_PARAM_CONFIG
        det_lats, det_lons, det_key = ifs_engine.IFS_DET_LATS, ifs_engine.IFS_DET_LONS, "eu_eps"
        eps_lats, eps_lons, eps_key = ifs_engine.IFS_EPS_LATS, ifs_engine.IFS_EPS_LONS, "aifs"
        max_h = engine.param_max_hour(run_id, param)
        det_step = 3
        eps_step = 6
        model_label = "ECMWF IFS"
        align_params = ("tot_prec", "snow_prec")
        invalid_h0_params = ("gust6h", "gust24h", "sun12h", "sun24h")
    elif model_norm == "aicon":
        param_cfg = aicon_engine.AICON_PARAM_CONFIG
        det_lats, det_lons, det_key = aicon_engine.AICON_LATS, aicon_engine.AICON_LONS, "eu_eps"
        eps_lats, eps_lons, eps_key = aicon_engine.AICON_LATS, aicon_engine.AICON_LONS, "eu_eps"
        max_h = engine.get_run_max_hour(run_id)
        det_step = aicon_engine.AICON_STEP_H
        eps_step = 0
        model_label = "DWD AICON"
        align_params = ("tot_prec", "snow_prec")
        invalid_h0_params = ()
    else:
        raise ValueError(f"Unbekanntes Modell für Gebietsmittel-Laufvergleich: {model}")

    if param not in param_cfg:
        raise ValueError(f"Unbekannter Parameter für {model_label}: {param}")
    cfg = param_cfg[param]
    eps_supported = bool(cfg.get("eps_supported", False)) and model_norm != "aicon"
    decs = int(cfg.get("decimals", 1))
    digits = 1 if decs == 0 else 2
    thr = cfg["default_threshold"] if threshold is None else float(threshold)
    op_norm = "le" if op == "le" else "ge"
    raw_p = cfg.get("raw_param")

    det_mask, det_w, det_fb, reg_meta = catalog.get_mask_and_weights(
        region_id, det_key, det_lats, det_lons, custom_bbox=custom_bbox
    )
    if eps_key == det_key:
        eps_mask, eps_w, _eps_fb = det_mask, det_w, det_fb
    else:
        eps_mask, eps_w, _eps_fb, _ = catalog.get_mask_and_weights(
            region_id, eps_key, eps_lats, eps_lons, custom_bbox=custom_bbox
        )
    det_w_sub = det_w[det_mask].astype(np.float64)
    eps_w_sub = eps_w[eps_mask].astype(np.float64)

    base_dt = d2_mod.parse_run_dt(run_id)
    all_runs: List[str] = [run_id]
    for cr in compare_runs:
        crs = str(cr or "").strip()
        if crs and crs not in all_runs and len(all_runs) < 5:
            all_runs.append(crs)

    files_by_run: Dict[str, Optional[set]] = {
        rid_i: (engine._list_run_files(rid_i) if hasattr(engine, "_list_run_files") else None)
        for rid_i in all_runs
    }

    def _get_det(rid: str, p: str, h: int) -> np.ndarray:
        if model_norm in ("icon-d2", "icon-ruc"):
            return engine.get_derived_det(rid, p, h)
        return engine.get_det_grid(rid, p, h)

    def _get_eps(rid: str, p: str, h: int) -> np.ndarray:
        if model_norm in ("icon-d2", "icon-ruc"):
            return engine.get_derived_eps(rid, p, h, gust_fast=gust_fast)
        if model_norm == "icon-eu":
            return engine.get_eps_grid(rid, p, h, gust_fast=gust_fast)
        return engine.get_eps_grid(rid, p, h)

    def _is_eps_cached(rid: str, p: str, h: int, files_set: Optional[set] = None) -> bool:
        if not eps_supported:
            return False
        if eps_step > 1 and (h % eps_step != 0):
            return False
        if model_norm in ("icon-d2", "icon-ruc", "icon-eu"):
            return bool(engine.is_eps_cached(rid, p, h, gust_fast=gust_fast, files_set=files_set))
        return bool(engine.is_eps_cached(rid, p, h, files_set=files_set))

    # Gemeinsame Zielzeit-Achse analog zu query_point_compare der jeweiligen Engine
    if model_norm in ("icon-d2", "icon-ruc"):
        raw_hours = d2_mod.utc00_hours_for_run(run_id, max_h) if param in d2_mod.PARAMS_24H else (ruc_mod.RUC_HOURS_1H if model_norm == "icon-ruc" else d2_mod.HOURS_1H)
        ts_hours: List[int] = []
        for h in raw_hours:
            if param in d2_mod.PARAMS_24H or h % 3 == 0 or h == int(hour):
                ts_hours.append(int(h))
                continue
            any_cached = False
            for rid_i in all_runs:
                rh_i, _dh = d2_mod.compute_ref_hour(run_id, rid_i, h, max_h)
                fs_i = files_by_run[rid_i]
                if rh_i is not None and (
                    engine.is_det_cached(rid_i, param, rh_i, files_set=fs_i)
                    or (eps_supported and _is_eps_cached(rid_i, param, rh_i, files_set=fs_i))
                ):
                    any_cached = True
                    break
            if any_cached:
                ts_hours.append(int(h))
    elif model_norm == "icon-eu":
        ts_hours = [int(h) for h in (d2_mod.utc00_hours_for_run(run_id, 120) if param in d2_mod.PARAMS_24H else eu_mod.EU_HOURS_DET)]
    elif model_norm == "aifs":
        ts_hours = [int(h) for h in (d2_mod.utc00_hours_for_run(run_id, aifs_engine.AIFS_MAX_HOUR) if param in d2_mod.PARAMS_24H else aifs_engine.AIFS_HOURS)]
    elif model_norm == "ifs":
        ts_hours = [int(h) for h in engine.valid_hours_for_param(run_id, param, mode="det")]
    else:
        ts_hours = [int(h) for h in (d2_mod.utc00_hours_for_run(run_id, max_h) if param in d2_mod.PARAMS_24H else range(0, max_h + 1, aicon_engine.AICON_STEP_H))]

    timeline = []
    for h in ts_hours:
        vdt = base_dt + dt.timedelta(hours=h)
        timeline.append(
            {
                "hour": int(h),
                "valid_utc": vdt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "time_short": d2_mod.format_local_dt(vdt, short=True),
                "time_local": d2_mod.format_local_dt(vdt, short=False),
            }
        )

    # Akkumulations-Abgleich vorab für ALLE Läufe vorbereiten, damit EPS-Methode einheitlich bleibt
    run_preps: List[Dict[str, Any]] = []
    for idx_r, rid in enumerate(all_runs):
        fs_r = files_by_run[rid]
        r_max = engine.get_run_max_hour(rid) if model_norm == "aicon" else (engine.param_max_hour(rid, param) if model_norm == "ifs" else max_h)
        delta_h = int(round((base_dt - d2_mod.parse_run_dt(rid)).total_seconds() / 3600.0))
        need_align = delta_h > 0 and param in align_params and (det_step <= 1 or delta_h % det_step == 0)
        det_align_sub: Optional[np.ndarray] = None
        eps_align_sub: Optional[np.ndarray] = None
        aligned_det: Optional[bool] = None
        aligned_eps: Optional[bool] = None

        if need_align:
            aligned_det = False
            if delta_h <= r_max:
                if model_norm in ("icon-d2", "icon-ruc") and raw_p:
                    if engine.is_raw_det_cached(rid, raw_p, delta_h, files_set=fs_r):
                        det_align_sub = engine.get_det_grid(rid, raw_p, delta_h)[det_mask].astype(np.float64)
                        aligned_det = True
                else:
                    if engine.is_det_cached(rid, param, delta_h, files_set=fs_r):
                        det_align_sub = engine.get_det_grid(rid, param, delta_h)[det_mask].astype(np.float64)
                        aligned_det = True

            if eps_supported:
                aligned_eps = False
                if delta_h <= r_max and (eps_step <= 1 or delta_h % eps_step == 0):
                    if model_norm in ("icon-d2", "icon-ruc") and raw_p:
                        if engine.is_raw_eps_cached(rid, raw_p, delta_h, files_set=fs_r):
                            eps_align_sub = engine.get_eps_grid(rid, raw_p, delta_h)[:, eps_mask].astype(np.float64)
                            aligned_eps = True
                    else:
                        if engine.is_eps_cached(rid, param, delta_h, files_set=fs_r):
                            eps_align_sub = engine.get_eps_grid(rid, param, delta_h)[:, eps_mask].astype(np.float64)
                            aligned_eps = True

        run_preps.append(
            {
                "idx_r": idx_r,
                "rid": rid,
                "fs_r": fs_r,
                "r_max": r_max,
                "delta_h": delta_h,
                "need_align": need_align,
                "det_align_sub": det_align_sub,
                "eps_align_sub": eps_align_sub,
                "aligned_det": aligned_det,
                "aligned_eps": aligned_eps,
            }
        )

    # Einheitliche EPS-Aggregation für alle Läufe (keine Mischung aus Summary-Mittel & Member-Perzentilen)
    use_member_eps = bool(eps_supported and (include_prob or any(p["eps_align_sub"] is not None for p in run_preps)))

    runs_payload: List[Dict[str, Any]] = []
    for prep in run_preps:
        idx_r = prep["idx_r"]
        rid = prep["rid"]
        fs_r = prep["fs_r"]
        r_max = prep["r_max"]
        delta_h = prep["delta_h"]
        det_align_sub = prep["det_align_sub"]
        eps_align_sub = prep["eps_align_sub"]

        det_vals: List[Optional[float]] = []
        mean_vals: List[Optional[float]] = []
        p50_vals: List[Optional[float]] = []
        p10_vals: List[Optional[float]] = []
        p90_vals: List[Optional[float]] = []
        spread_vals: List[Optional[float]] = []
        prob_vals: List[Optional[float]] = []
        c_det = 0
        c_eps = 0

        for h in ts_hours:
            rh = h + delta_h
            in_range = (0 <= rh <= r_max) and not (param in invalid_h0_params and rh <= 0)
            dv = None
            mv = p50v = p10v = p90v = spv = prv = None
            if in_range:
                if (det_step <= 1 or rh % det_step == 0) and engine.is_det_cached(rid, param, rh, files_set=fs_r):
                    c_det += 1
                    if det_align_sub is not None:
                        if model_norm in ("icon-d2", "icon-ruc") and raw_p:
                            raw_sub = engine.get_det_grid(rid, raw_p, rh)[det_mask].astype(np.float64)
                            diff_sub = (raw_sub - det_align_sub) if param == "dh_snow" else np.maximum(0.0, raw_sub - det_align_sub)
                        else:
                            raw_sub = engine.get_det_grid(rid, param, rh)[det_mask].astype(np.float64)
                            diff_sub = np.maximum(0.0, raw_sub - det_align_sub)
                        dv = _weighted_mean_masked_1d(diff_sub, det_w_sub, digits=digits)
                    else:
                        d_sub = _get_det(rid, param, rh)[det_mask].astype(np.float64)
                        dv = _weighted_mean_masked_1d(d_sub, det_w_sub, digits=digits)

                if eps_supported and (eps_step <= 1 or rh % eps_step == 0) and _is_eps_cached(rid, param, rh, files_set=fs_r):
                    c_eps += 1
                    if use_member_eps:
                        if eps_align_sub is not None:
                            if model_norm in ("icon-d2", "icon-ruc") and raw_p:
                                raw_eps_sub = engine.get_eps_grid(rid, raw_p, rh)[:, eps_mask].astype(np.float64)
                                sub_2d = (raw_eps_sub - eps_align_sub) if param == "dh_snow" else np.maximum(0.0, raw_eps_sub - eps_align_sub)
                            else:
                                raw_eps_sub = engine.get_eps_grid(rid, param, rh)[:, eps_mask].astype(np.float64)
                                sub_2d = np.maximum(0.0, raw_eps_sub - eps_align_sub)
                        else:
                            sub_2d = _get_eps(rid, param, rh)[:, eps_mask].astype(np.float64)
                        mv, p10v, p50v, p90v, spv, prv = _eps_member_area_stats_sub(
                            sub_2d, eps_w_sub, digits=digits, threshold=thr, op=op_norm, include_prob=include_prob
                        )
                    else:
                        s_mean, s_p10, s_p50, s_p90 = (
                            engine._get_eps_summary(rid, param, rh, gust_fast=gust_fast)
                            if model_norm in ("icon-d2", "icon-ruc", "icon-eu")
                            else engine._get_eps_summary(rid, param, rh)
                        )
                        mv = _weighted_mean_masked_1d(s_mean[eps_mask].astype(np.float64), eps_w_sub, digits=digits)
                        p10v = _weighted_mean_masked_1d(s_p10[eps_mask].astype(np.float64), eps_w_sub, digits=digits)
                        p50v = _weighted_mean_masked_1d(s_p50[eps_mask].astype(np.float64), eps_w_sub, digits=digits)
                        p90v = _weighted_mean_masked_1d(s_p90[eps_mask].astype(np.float64), eps_w_sub, digits=digits)
                        if p10v is not None and p90v is not None:
                            spv = round(float(p90v - p10v), digits)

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
                "label": d2_mod.format_run_short(rid),
                "delta_h": delta_h,
                "is_base": (idx_r == 0),
                "cached_det": c_det,
                "cached_eps": c_eps,
                "aligned_det": prep["aligned_det"],
                "aligned_eps": prep["aligned_eps"],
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
        "ok": True,
        "model": model_norm,
        "model_label": model_label,
        "base_run": run_id,
        "run_short": d2_mod.format_run_short(run_id),
        "param": param,
        "label": cfg["label"],
        "unit": cfg["unit"],
        "decimals": decs,
        "eps_supported": eps_supported,
        "exact_eps": bool(use_member_eps),
        "hour": int(hour),
        "threshold": thr,
        "op": op_norm,
        "region": reg_meta,
        "fallback_nearest": bool(det_fb),
        "aligned_param": param in align_params,
        "timeline": timeline,
        "runs": runs_payload,
        "mean_run": d2_mod.compute_run_compare_mean_series(runs_payload, len(ts_hours), digits=digits),
    }
