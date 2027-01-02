#!/usr/bin/env python3
"""
DWD MOSMIX_L Sichtweiten-Prognose (VV & VV10) für Sachsen-Anhalt, Sachsen und Thüringen.

Ruft die stündlichen MOSMIX_L-Einzelstationsdateien vom DWD Open Data Server ab,
erstellt CSV-Exporte und eine eigenständige interaktive HTML-Karte mit Zeitslider.

Mit --serve startet das Skript zusätzlich einen lokalen Mini-Webserver (127.0.0.1),
über den direkt auf der Website frische DWD-Daten nachgeladen werden können.

Benötigt ausschließlich die Python-3.9+-Standardbibliothek.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import datetime as dt
import functools
import gzip
import hashlib
import http.server
import io
import json
import math
import os
import pathlib
import random
import re
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    import urllib3

    _HAS_URLLIB3 = True
except ImportError:
    urllib3 = None  # type: ignore[assignment]
    _HAS_URLLIB3 = False

try:
    from zoneinfo import ZoneInfo

    LOCAL_TZ: dt.tzinfo = ZoneInfo("Europe/Berlin")
except Exception:
    LOCAL_TZ = dt.timezone(dt.timedelta(hours=1), name="MEZ")

KML_NS = "http://www.opengis.net/kml/2.2"
DWD_NS = "https://opendata.dwd.de/weather/lib/pointforecast_dwd_extension_V1_0.xsd"
ELEM_ATTR = f"{{{DWD_NS}}}elementName"

MOSMIX_L_SINGLE_URL = (
    "https://opendata.dwd.de/weather/local_forecasts/mos/MOSMIX_L/"
    "single_stations/{station_id}/kml/MOSMIX_L_LATEST_{station_id}.kmz"
)
BUNDESLAENDER_GEOJSON_URL = (
    "https://raw.githubusercontent.com/isellsoap/deutschlandGeoJSON/"
    "main/2_bundeslaender/2_hoch.geo.json"
)
STATION_CATALOG_URL = (
    "https://www.dwd.de/DE/leistungen/met_verfahren_mosmix/"
    "mosmix_stationskatalog.cfg?view=nasPublication&nn=16102"
)
TARGET_STATE_IDS = {"DE-ST", "DE-SN", "DE-TH"}
USER_AGENT = "Sichtweiten-MOS/1.0 (DWD Open Data Client; Python urllib)"

_HTTP_POOL_LOCK = threading.Lock()
_HTTP_POOL: Any = None
_HTTP_POOL_MAXSIZE = 0


def _get_http_pool(maxsize: int = 20) -> Any:
    global _HTTP_POOL, _HTTP_POOL_MAXSIZE
    if not (_HAS_URLLIB3 and urllib3 is not None):
        return None
    target = max(20, int(maxsize))
    with _HTTP_POOL_LOCK:
        if _HTTP_POOL is None or target > _HTTP_POOL_MAXSIZE:
            _HTTP_POOL_MAXSIZE = target
            retry_cfg = urllib3.Retry(total=0, redirect=5, raise_on_redirect=False)
            _HTTP_POOL = urllib3.PoolManager(
                num_pools=4,
                maxsize=_HTTP_POOL_MAXSIZE,
                retries=retry_cfg,
                headers={"User-Agent": USER_AGENT},
            )
        return _HTTP_POOL


def _atomic_write_text(path: pathlib.Path, content: str, encoding: str = "utf-8") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    try:
        tmp.write_text(content, encoding=encoding)
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _parse_retry_after(val: Optional[str]) -> Optional[float]:
    if not val:
        return None
    s = val.strip()
    try:
        sec = float(s)
        if math.isfinite(sec) and sec >= 0:
            return min(sec, 10.0)
    except ValueError:
        pass
    return None


def http_get_conditional(
    url: str,
    timeout: int = 20,
    retries: int = 3,
    accept_identity: bool = False,
    etag: Optional[str] = None,
    last_modified: Optional[str] = None,
    cancel_event: Optional[threading.Event] = None,
    pool_maxsize: int = 20,
) -> Tuple[int, bytes, Optional[str], Optional[str]]:
    """Lädt eine URL mit Keep-Alive, optionalem Conditional GET, Retry-After und Jitter-Backoff."""
    delays = [0.5, 1.5, 3.0]
    req_headers: Dict[str, str] = {"User-Agent": USER_AGENT}
    if accept_identity:
        req_headers["Accept-Encoding"] = "identity"
    if etag:
        req_headers["If-None-Match"] = etag
    if last_modified:
        req_headers["If-Modified-Since"] = last_modified

    pool = _get_http_pool(pool_maxsize)
    last_err: Optional[Exception] = None
    for attempt in range(retries):
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("MOSMIX-Download abgebrochen.")
        retry_after_s: Optional[float] = None
        try:
            if pool is not None:
                req_timeout = (
                    urllib3.Timeout(connect=6.0, read=float(timeout))
                    if urllib3 is not None
                    else float(timeout)
                )
                resp = pool.request(
                    "GET",
                    url,
                    headers=req_headers,
                    timeout=req_timeout,
                    decode_content=not accept_identity,
                )
                st = int(resp.status)
                if st == 304:
                    return 304, b"", resp.headers.get("ETag") or etag, resp.headers.get("Last-Modified") or last_modified
                if st == 404:
                    raise urllib.error.HTTPError(url, 404, "Not Found", resp.headers, None)  # type: ignore[arg-type]
                if st >= 300:
                    retry_after_s = _parse_retry_after(resp.headers.get("Retry-After"))
                    raise RuntimeError(f"HTTP {st} für {url}")
                return st, bytes(resp.data), resp.headers.get("ETag"), resp.headers.get("Last-Modified")

            req = urllib.request.Request(url, headers=req_headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                st = int(getattr(resp, "status", 200))
                if st >= 300:
                    raise RuntimeError(f"HTTP {st} für {url}")
                return st, resp.read(), resp.headers.get("ETag"), resp.headers.get("Last-Modified")
        except urllib.error.HTTPError as exc:
            last_err = exc
            if exc.code == 304:
                return 304, b"", etag, last_modified
            if exc.code == 404:
                raise
            retry_after_s = _parse_retry_after(exc.headers.get("Retry-After") if exc.headers else None)
        except InterruptedError:
            raise
        except Exception as exc:
            last_err = exc
        if attempt < retries - 1:
            base_delay = retry_after_s if retry_after_s is not None else delays[min(attempt, len(delays) - 1)]
            wait_s = base_delay * (0.8 + 0.4 * random.random())
            if cancel_event is not None:
                if cancel_event.wait(wait_s):
                    raise InterruptedError("MOSMIX-Download abgebrochen.")
            else:
                time.sleep(wait_s)
    raise RuntimeError(f"Download fehlgeschlagen nach {retries} Versuchen: {url} ({last_err})")


def http_get_bytes(url: str, timeout: int = 20, retries: int = 3) -> bytes:
    """Lädt eine URL mit HTTP Keep-Alive (urllib3) und exponentiellem Backoff bei Fehlern."""
    _st, data, _etag, _lm = http_get_conditional(url, timeout=timeout, retries=retries)
    return data


def ring_bbox(ring: Sequence[Sequence[float]]) -> Tuple[float, float, float, float]:
    xs = [p[0] for p in ring]
    ys = [p[1] for p in ring]
    return min(xs), min(ys), max(xs), max(ys)


def point_in_ring(lon: float, lat: float, ring: Sequence[Sequence[float]]) -> bool:
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if ((yi > lat) != (yj > lat)) and (lon < (xj - xi) * (lat - yi) / (yj - yi) + xi):
            inside = not inside
        j = i
    return inside


def build_state_index(
    geojson: Dict[str, Any],
) -> List[Tuple[str, str, List[Tuple[Tuple[float, float, float, float], Any]]]]:
    states = []
    for feat in geojson.get("features", []):
        props = feat.get("properties", {})
        fid = props.get("id")
        if fid not in TARGET_STATE_IDS:
            continue
        name = props.get("name", fid)
        geom = feat["geometry"]
        polys = [geom["coordinates"]] if geom["type"] == "Polygon" else geom["coordinates"]
        poly_boxes = [(ring_bbox(poly[0]), poly) for poly in polys]
        states.append((fid, name, poly_boxes))
    return states


def find_state(
    lon: float,
    lat: float,
    state_index: Sequence[Tuple[str, str, List[Tuple[Tuple[float, float, float, float], Any]]]],
) -> Optional[str]:
    for _code, name, poly_boxes in state_index:
        for (minx, miny, maxx, maxy), poly in poly_boxes:
            if minx <= lon <= maxx and miny <= lat <= maxy:
                if point_in_ring(lon, lat, poly[0]) and not any(
                    point_in_ring(lon, lat, hole) for hole in poly[1:]
                ):
                    return name
    return None


def dm_to_dd(val: float) -> float:
    """Konvertiert DWD-Katalogformat DD.MM (Grad.Minuten) in Dezimalgrad."""
    sign = -1.0 if val < 0 else 1.0
    av = abs(val)
    deg = int(av)
    mins = (av - deg) * 100.0
    return sign * (deg + mins / 60.0)


def refresh_reference_data(data_dir: pathlib.Path) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Aktualisiert GeoJSON-Grenzen und Stationsliste aus Online-Quellen."""
    data_dir.mkdir(parents=True, exist_ok=True)
    geo_path = data_dir / "bundeslaender_st_sn_th.geo.json"
    stations_path = data_dir / "stations_st_sn_th.json"

    print("Lade Bundesländergrenzen (deutschlandGeoJSON)...", flush=True)
    raw_geo = http_get_bytes(BUNDESLAENDER_GEOJSON_URL, timeout=30)
    full_geo = json.loads(raw_geo.decode("utf-8"))
    sub_geo = {
        "type": "FeatureCollection",
        "features": [
            f for f in full_geo.get("features", []) if f.get("properties", {}).get("id") in TARGET_STATE_IDS
        ],
    }
    _atomic_write_text(geo_path, json.dumps(sub_geo, ensure_ascii=False), encoding="utf-8")

    state_index = build_state_index(sub_geo)

    print("Lade offiziellen DWD MOSMIX-Stationskatalog...", flush=True)
    raw_cat = http_get_bytes(STATION_CATALOG_URL, timeout=30)
    lines = raw_cat.decode("latin1", errors="replace").splitlines()

    stations: List[Dict[str, Any]] = []
    for line in lines[2:]:
        if len(line) < 48:
            continue
        sid = line[0:5].strip()
        sname = line[11:31].strip()
        if not sid:
            continue
        try:
            lat = dm_to_dd(float(line[32:38].strip()))
            lon = dm_to_dd(float(line[39:46].strip()))
        except ValueError:
            continue
        elev_str = line[47:54].strip() if len(line) >= 54 else ""
        try:
            elev_m: Optional[float] = round(float(elev_str), 1)
        except ValueError:
            elev_m = None
        state_name = find_state(lon, lat, state_index)
        if state_name:
            stations.append(
                {
                    "station_id": sid,
                    "station_name": sname,
                    "bundesland": state_name,
                    "lat": round(lat, 5),
                    "lon": round(lon, 5),
                    "elev_m": elev_m,
                }
            )

    if not stations:
        raise RuntimeError("Stationskatalog lieferte keine Stationen für ST/SN/TH – bestehende Datei bleibt unverändert.")
    stations.sort(key=lambda r: (r["bundesland"], r["station_name"], r["station_id"]))
    _atomic_write_text(stations_path, json.dumps(stations, ensure_ascii=False, indent=2), encoding="utf-8")
    counts = dict(Counter(r["bundesland"] for r in stations))
    print(f"Stationsliste aktualisiert: {len(stations)} Stationen {counts}", flush=True)
    return sub_geo, stations


def load_reference_data(data_dir: pathlib.Path, refresh: bool) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    geo_path = data_dir / "bundeslaender_st_sn_th.geo.json"
    stations_path = data_dir / "stations_st_sn_th.json"
    if refresh or not geo_path.exists() or not stations_path.exists():
        return refresh_reference_data(data_dir)
    sub_geo = json.loads(geo_path.read_text(encoding="utf-8"))
    stations = json.loads(stations_path.read_text(encoding="utf-8"))
    return sub_geo, stations


def parse_dwd_float(token: str) -> Optional[float]:
    t = token.strip()
    if not t or t == "-":
        return None
    try:
        v = float(t)
        return v if math.isfinite(v) else None
    except ValueError:
        return None


def parse_iso_utc(ts_str: str) -> dt.datetime:
    s = ts_str.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    parsed = dt.datetime.fromisoformat(s)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def format_local_time(utc_dt: dt.datetime) -> str:
    loc = utc_dt.astimezone(LOCAL_TZ)
    tz_label = loc.tzname() or ""
    if tz_label == "CET":
        tz_label = "MEZ"
    elif tz_label == "CEST":
        tz_label = "MESZ"
    return f"{loc.strftime('%Y-%m-%d %H:%M')} {tz_label}".strip()


def format_local_short(utc_dt: dt.datetime) -> str:
    loc = utc_dt.astimezone(LOCAL_TZ)
    weekdays = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]
    wd = weekdays[loc.weekday()]
    return f"{wd}, {loc.strftime('%d.%m. %H:%M')}"


_RE_ISSUE = re.compile(r"<dwd:IssueTime>\s*([^<\s]+)\s*</dwd:IssueTime>")
_RE_TIMESTEP = re.compile(r"<dwd:TimeStep>\s*([^<\s]+)\s*</dwd:TimeStep>")
_RE_PM_BLOCK = re.compile(r"<kml:Placemark\b[^>]*>(.*?)</kml:Placemark>", re.S)
_RE_PM_NAME = re.compile(r"<kml:name>\s*(.*?)\s*</kml:name>", re.S)
_RE_PM_DESC = re.compile(r"<kml:description>\s*(.*?)\s*</kml:description>", re.S)
_RE_COORDS = re.compile(r"<kml:coordinates>\s*([^<]+?)\s*</kml:coordinates>", re.S)
_RE_FC_VV = re.compile(
    r'<dwd:Forecast[^>]*dwd:elementName="(VV|VV10)"[^>]*>\s*<dwd:value>\s*(.*?)\s*</dwd:value>',
    re.S,
)


def _parse_mosmix_kml_fast(kml_bytes: bytes, station: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Schneller gezielter Regex-Parser für VV & VV10 (vermeidet volles ElementTree-DOM)."""
    try:
        txt = kml_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return None
    m_pm = _RE_PM_BLOCK.search(txt)
    if m_pm is None:
        return None
    pm_txt = m_pm.group(1)
    m_issue = _RE_ISSUE.search(txt)
    issue_time = m_issue.group(1).strip() if m_issue else ""
    timesteps = [ts.strip() for ts in _RE_TIMESTEP.findall(txt) if ts.strip()]
    if not timesteps:
        return None
    m_name = _RE_PM_NAME.search(pm_txt)
    m_desc = _RE_PM_DESC.search(pm_txt)
    kml_name_text = (m_name.group(1).strip() if m_name else "") or station["station_id"]
    kml_desc = (m_desc.group(1).strip() if m_desc else "") or station["station_name"]
    lon = station["lon"]
    lat = station["lat"]
    elev_m = station.get("elev_m")
    m_coords = _RE_COORDS.search(pm_txt)
    if m_coords:
        parts = m_coords.group(1).strip().split(",")
        if len(parts) >= 2:
            try:
                lon = round(float(parts[0]), 5)
                lat = round(float(parts[1]), 5)
            except ValueError:
                return None
        if len(parts) >= 3:
            try:
                elev_m = round(float(parts[2]), 1)
            except ValueError:
                pass
    vv_map: Dict[str, Optional[int]] = {}
    vv10_map: Dict[str, Optional[int]] = {}
    found_any = False
    for en, val_text in _RE_FC_VV.findall(pm_txt):
        found_any = True
        tokens = val_text.split()
        target = vv_map if en == "VV" else vv10_map
        for ts, tok in zip(timesteps, tokens):
            v = parse_dwd_float(tok)
            target[ts] = int(round(v)) if v is not None else None
    if not found_any:
        return None
    return {
        "station_id": kml_name_text,
        "station_name": kml_desc,
        "bundesland": station["bundesland"],
        "lat": lat,
        "lon": lon,
        "elev_m": elev_m,
        "issue_time_utc": issue_time,
        "timesteps": timesteps,
        "vv_map": vv_map,
        "vv10_map": vv10_map,
    }


def _parse_mosmix_kml_exact(kml_bytes: bytes, station: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    sid = station["station_id"]
    root = ET.fromstring(kml_bytes)
    issue_elem = root.find(f".//{{{DWD_NS}}}IssueTime")
    issue_time = issue_elem.text.strip() if issue_elem is not None and issue_elem.text else ""
    timesteps = [
        (el.text or "").strip()
        for el in root.findall(f".//{{{DWD_NS}}}TimeStep")
        if el.text and el.text.strip()
    ]
    pm = root.find(f".//{{{KML_NS}}}Placemark")
    if pm is None:
        return None, f"{sid}: Kein Placemark im KML"

    kml_name_text = (pm.findtext(f"{{{KML_NS}}}name") or sid).strip()
    kml_desc = (pm.findtext(f"{{{KML_NS}}}description") or station["station_name"]).strip()
    coords_txt = (pm.findtext(f".//{{{KML_NS}}}coordinates") or "").strip()
    lon = station["lon"]
    lat = station["lat"]
    elev_m = station.get("elev_m")
    if coords_txt:
        parts = coords_txt.split(",")
        if len(parts) >= 2:
            lon = round(float(parts[0]), 5)
            lat = round(float(parts[1]), 5)
        if len(parts) >= 3:
            try:
                elev_m = round(float(parts[2]), 1)
            except ValueError:
                pass

    vv_map: Dict[str, Optional[int]] = {}
    vv10_map: Dict[str, Optional[int]] = {}
    for fc in pm.findall(f".//{{{DWD_NS}}}Forecast"):
        en = fc.attrib.get(ELEM_ATTR)
        if en not in ("VV", "VV10"):
            continue
        val_text = fc.findtext(f"{{{DWD_NS}}}value") or ""
        tokens = val_text.split()
        target = vv_map if en == "VV" else vv10_map
        for ts, tok in zip(timesteps, tokens):
            v = parse_dwd_float(tok)
            target[ts] = int(round(v)) if v is not None else None

    return {
        "station_id": kml_name_text,
        "station_name": kml_desc,
        "bundesland": station["bundesland"],
        "lat": lat,
        "lon": lon,
        "elev_m": elev_m,
        "issue_time_utc": issue_time,
        "timesteps": timesteps,
        "vv_map": vv_map,
        "vv10_map": vv10_map,
    }, None


def fetch_and_parse_station(
    station: Dict[str, Any],
    cache_entry: Optional[Dict[str, Any]] = None,
    cancel_event: Optional[threading.Event] = None,
    pool_maxsize: int = 20,
) -> Tuple[Optional[Dict[str, Any]], Optional[str], Optional[Dict[str, Any]]]:
    sid = station["station_id"]
    url = MOSMIX_L_SINGLE_URL.format(station_id=sid)
    cached_rec = cache_entry.get("record") if (isinstance(cache_entry, dict) and isinstance(cache_entry.get("record"), dict)) else None
    etag_in = cache_entry.get("etag") if (cached_rec and isinstance(cache_entry, dict)) else None
    lm_in = cache_entry.get("last_modified") if (cached_rec and isinstance(cache_entry, dict)) else None
    try:
        status, kmz_bytes, etag_out, lm_out = http_get_conditional(
            url,
            timeout=20,
            retries=3,
            accept_identity=True,
            etag=etag_in,
            last_modified=lm_in,
            cancel_event=cancel_event,
            pool_maxsize=pool_maxsize,
        )
        if status == 304 and cached_rec is not None:
            return cached_rec, None, {"etag": etag_out, "last_modified": lm_out, "record": cached_rec}
        with zipfile.ZipFile(io.BytesIO(kmz_bytes)) as zf:
            names = zf.namelist()
            if not names:
                return None, f"{sid}: Leeres KMZ-Archiv", None
            kml_name = next((n for n in names if n.lower().endswith(".kml")), names[0])
            kml_bytes = zf.read(kml_name)
        rec = _parse_mosmix_kml_fast(kml_bytes, station)
        if rec is None:
            rec, err = _parse_mosmix_kml_exact(kml_bytes, station)
            if rec is None:
                return None, err, None
        new_cache = {"etag": etag_out, "last_modified": lm_out, "record": rec}
        return rec, None, new_cache
    except InterruptedError:
        raise
    except urllib.error.HTTPError as exc:
        return None, f"{sid} ({station['station_name']}): HTTP {exc.code}", None
    except Exception as exc:
        return None, f"{sid} ({station['station_name']}): {exc}", None


def select_common_timesteps(records: Sequence[Dict[str, Any]], hours: int) -> Tuple[str, List[str]]:
    issue_counts = Counter(r["issue_time_utc"] for r in records if r["issue_time_utc"])
    dominant_issue = issue_counts.most_common(1)[0][0] if issue_counts else ""

    ts_counter = Counter(tuple(r["timesteps"]) for r in records if r["timesteps"])
    if not ts_counter:
        return dominant_issue, []
    common_all = list(ts_counter.most_common(1)[0][0])

    now_floor = dt.datetime.now(dt.timezone.utc).replace(minute=0, second=0, microsecond=0)
    future = [ts for ts in common_all if parse_iso_utc(ts) >= now_floor]
    selected = future[:hours] if future else common_all[:hours]
    return dominant_issue, selected


def simplify_ring(ring: Sequence[Sequence[float]], step: int = 3) -> List[List[float]]:
    if len(ring) <= 12:
        return [[round(p[0], 4), round(p[1], 4)] for p in ring]
    out = [[round(ring[i][0], 4), round(ring[i][1], 4)] for i in range(0, len(ring), step)]
    last = [round(ring[-1][0], 4), round(ring[-1][1], 4)]
    if out[-1] != last:
        out.append(last)
    return out


def simplify_geojson(geojson: Dict[str, Any], step: int = 3) -> Dict[str, Any]:
    feats = []
    for f in geojson.get("features", []):
        geom = f["geometry"]
        if geom["type"] == "Polygon":
            coords = [simplify_ring(r, step=step) for r in geom["coordinates"]]
        elif geom["type"] == "MultiPolygon":
            coords = [[simplify_ring(r, step=step) for r in poly] for poly in geom["coordinates"]]
        else:
            coords = geom["coordinates"]
        feats.append(
            {
                "type": "Feature",
                "properties": {
                    "id": f.get("properties", {}).get("id"),
                    "name": f.get("properties", {}).get("name"),
                },
                "geometry": {"type": geom["type"], "coordinates": coords},
            }
        )
    return {"type": "FeatureCollection", "features": feats}


def write_csv_exports(
    records: Sequence[Dict[str, Any]],
    selected_ts: Sequence[str],
    output_dir: pathlib.Path,
) -> Tuple[pathlib.Path, pathlib.Path, List[Dict[str, Any]]]:
    ts_dts = [parse_iso_utc(ts) for ts in selected_ts]
    ts_locals = [format_local_time(d) for d in ts_dts]

    long_csv = output_dir / "sichtweiten_st_sn_th_72h.csv"
    summary_csv = output_dir / "sichtweiten_stationen_summary.csv"
    summaries: List[Dict[str, Any]] = []

    long_tmp = long_csv.with_name(f"{long_csv.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    try:
        with long_tmp.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(
                [
                    "station_id",
                    "station_name",
                    "bundesland",
                    "lat",
                    "lon",
                    "elev_m",
                    "issue_time_utc",
                    "time_utc",
                    "time_local",
                    "vv_m",
                    "vv_km",
                    "vv10_pct",
                ]
            )
            for rec in records:
                min_vv: Optional[int] = None
                min_vv_time = ""
                max_vv10: Optional[int] = None
                max_vv10_time = ""
                h_vv_u1000 = 0
                h_vv10_ge30 = 0

                for ts, t_loc in zip(selected_ts, ts_locals):
                    vv = rec["vv_map"].get(ts)
                    vv10 = rec["vv10_map"].get(ts)
                    vv_km = round(vv / 1000.0, 2) if vv is not None else ""

                    writer.writerow(
                        [
                            rec["station_id"],
                            rec["station_name"],
                            rec["bundesland"],
                            rec["lat"],
                            rec["lon"],
                            "" if rec["elev_m"] is None else rec["elev_m"],
                            rec["issue_time_utc"],
                            ts,
                            t_loc,
                            "" if vv is None else vv,
                            vv_km,
                            "" if vv10 is None else vv10,
                        ]
                    )

                    if vv is not None:
                        if min_vv is None or vv < min_vv:
                            min_vv = vv
                            min_vv_time = t_loc
                        if vv < 1000:
                            h_vv_u1000 += 1
                    if vv10 is not None:
                        if max_vv10 is None or vv10 > max_vv10:
                            max_vv10 = vv10
                            max_vv10_time = t_loc
                        if vv10 >= 30:
                            h_vv10_ge30 += 1

                summaries.append(
                    {
                        "station_id": rec["station_id"],
                        "station_name": rec["station_name"],
                        "bundesland": rec["bundesland"],
                        "lat": rec["lat"],
                        "lon": rec["lon"],
                        "elev_m": rec["elev_m"],
                        "issue_time_utc": rec["issue_time_utc"],
                        "min_vv_m": min_vv,
                        "min_vv_km": round(min_vv / 1000.0, 2) if min_vv is not None else None,
                        "min_vv_time_local": min_vv_time,
                        "max_vv10_pct": max_vv10,
                        "max_vv10_time_local": max_vv10_time,
                        "hours_vv_under_1000m": h_vv_u1000,
                        "hours_vv10_ge_30pct": h_vv10_ge30,
                    }
                )
        os.replace(long_tmp, long_csv)
    except Exception:
        try:
            long_tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    summaries.sort(
        key=lambda s: (
            s["max_vv10_pct"] is None,
            -(s["max_vv10_pct"] if s["max_vv10_pct"] is not None else -1),
            s["min_vv_m"] is None,
            s["min_vv_m"] if s["min_vv_m"] is not None else 10**9,
            s["station_name"],
        )
    )

    sum_tmp = summary_csv.with_name(f"{summary_csv.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    try:
        with sum_tmp.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(
                [
                    "station_id",
                    "station_name",
                    "bundesland",
                    "lat",
                    "lon",
                    "elev_m",
                    "issue_time_utc",
                    "min_vv_m",
                    "min_vv_km",
                    "min_vv_time_local",
                    "max_vv10_pct",
                    "max_vv10_time_local",
                    "hours_vv_under_1000m",
                    "hours_vv10_ge_30pct",
                ]
            )
            for s in summaries:
                writer.writerow(
                    [
                        s["station_id"],
                        s["station_name"],
                        s["bundesland"],
                        s["lat"],
                        s["lon"],
                        "" if s["elev_m"] is None else s["elev_m"],
                        s["issue_time_utc"],
                        "" if s["min_vv_m"] is None else s["min_vv_m"],
                        "" if s["min_vv_km"] is None else s["min_vv_km"],
                        s["min_vv_time_local"],
                        "" if s["max_vv10_pct"] is None else s["max_vv10_pct"],
                        s["max_vv10_time_local"],
                        s["hours_vv_under_1000m"],
                        s["hours_vv10_ge_30pct"],
                    ]
                )
        os.replace(sum_tmp, summary_csv)
    except Exception:
        try:
            sum_tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    return long_csv, summary_csv, summaries


def build_payload(
    records: Sequence[Dict[str, Any]],
    selected_ts: Sequence[str],
    dominant_issue: str,
    geojson: Dict[str, Any],
) -> Dict[str, Any]:
    ts_dts = [parse_iso_utc(ts) for ts in selected_ts]
    issue_local = format_local_time(parse_iso_utc(dominant_issue)) if dominant_issue else "unbekannt"
    generated_local = format_local_time(dt.datetime.now(dt.timezone.utc))

    compact_stations = []
    for rec in records:
        vv_arr = [rec["vv_map"].get(ts) for ts in selected_ts]
        vv10_arr = [rec["vv10_map"].get(ts) for ts in selected_ts]
        vv_vals = [v for v in vv_arr if v is not None]
        vv10_vals = [v for v in vv10_arr if v is not None]
        compact_stations.append(
            {
                "id": rec["station_id"],
                "name": rec["station_name"],
                "state": rec["bundesland"],
                "lat": rec["lat"],
                "lon": rec["lon"],
                "elev": rec["elev_m"],
                "vv": vv_arr,
                "vv10": vv10_arr,
                "minVv": min(vv_vals) if vv_vals else None,
                "maxVv10": max(vv10_vals) if vv10_vals else None,
                "hLow": sum(1 for v in vv_vals if v < 1000),
                "hP30": sum(1 for v in vv10_vals if v >= 30),
            }
        )

    return {
        "meta": {
            "issueUtc": dominant_issue,
            "issueLocal": issue_local,
            "generatedLocal": generated_local,
            "hours": len(selected_ts),
            "stationCount": len(compact_stations),
        },
        "timesUtc": list(selected_ts),
        "timesLocal": [format_local_time(d) for d in ts_dts],
        "timesShort": [format_local_short(d) for d in ts_dts],
        "states": sorted({s["state"] for s in compact_stations}),
        "geo": simplify_geojson(geojson, step=3),
        "stations": compact_stations,
    }


def build_html_map(
    records: Sequence[Dict[str, Any]],
    selected_ts: Sequence[str],
    dominant_issue: str,
    geojson: Dict[str, Any],
    output_dir: pathlib.Path,
) -> Tuple[pathlib.Path, Dict[str, Any]]:
    payload = build_payload(records, selected_ts, dominant_issue, geojson)
    payload_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    html = HTML_TEMPLATE.replace("__PAYLOAD_JSON__", payload_json)
    out_path = output_dir / "sichtweiten_karte.html"
    _atomic_write_text(out_path, html, encoding="utf-8")
    return out_path, payload


def run_update(
    script_dir: pathlib.Path,
    output_dir: pathlib.Path,
    hours: int = 72,
    workers: int = 10,
    refresh_stations: bool = False,
    cancel_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    """Lädt MOSMIX_L-Daten für alle Stationen (mit Conditional GET) und aktualisiert CSV- und HTML-Dateien."""
    t0 = time.time()
    data_dir = script_dir / "data"
    cache_path = script_dir / "cache" / "mosmix" / "mosmix_cache.json"
    output_dir.mkdir(parents=True, exist_ok=True)

    http_cache: Dict[str, Dict[str, Any]] = {}
    if cache_path.exists():
        try:
            loaded = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                http_cache = loaded
        except Exception:
            http_cache = {}

    geojson, stations = load_reference_data(data_dir, refresh=refresh_stations)
    pool_maxsize = max(20, int(workers) + 4)
    print(f"Starte Abruf von {len(stations)} MOSMIX_L-Einzelstationen ({workers} Threads)...", flush=True)

    records: List[Dict[str, Any]] = []
    errors: List[str] = []
    new_http_cache: Dict[str, Dict[str, Any]] = {}
    cache_hits_304 = 0

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {
            pool.submit(
                fetch_and_parse_station,
                st,
                http_cache.get(st["station_id"]),
                cancel_event,
                pool_maxsize,
            ): st["station_id"]
            for st in stations
        }
        done_count = 0
        try:
            for fut in concurrent.futures.as_completed(futures):
                if cancel_event is not None and cancel_event.is_set():
                    for f in futures:
                        f.cancel()
                    raise InterruptedError("MOSMIX-Aktualisierung abgebrochen.")
                sid = futures[fut]
                rec, err, c_entry = fut.result()
                done_count += 1
                if rec is not None:
                    records.append(rec)
                    if c_entry is not None:
                        old_c = http_cache.get(sid)
                        if old_c is not None and old_c.get("record") is rec:
                            cache_hits_304 += 1
                        new_http_cache[sid] = c_entry
                elif err:
                    errors.append(err)
                if done_count % 50 == 0 or done_count == len(stations):
                    print(
                        f"  Fortschritt: {done_count}/{len(stations)} "
                        f"(OK: {len(records)}, 304-Cache: {cache_hits_304}, Fehler: {len(errors)})",
                        flush=True,
                    )
        except InterruptedError:
            for f in futures:
                f.cancel()
            raise

    if not records:
        raise RuntimeError("Keine Stationsdaten geladen.")

    if new_http_cache:
        try:
            _atomic_write_text(
                cache_path,
                json.dumps(new_http_cache, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )
        except Exception as exc:
            print(f"[MOSMIX Cache] Hinweis: Konnte Conditional-Cache nicht speichern: {exc}", flush=True)

    records.sort(key=lambda r: (r["bundesland"], r["station_name"], r["station_id"]))
    dominant_issue, selected_ts = select_common_timesteps(records, hours=max(1, hours))
    if not selected_ts:
        raise RuntimeError("Keine gemeinsamen Zeitschritte gefunden.")

    vv_ok = sum(1 for r in records if any(r["vv_map"].get(ts) is not None for ts in selected_ts))
    vv10_ok = sum(1 for r in records if any(r["vv10_map"].get(ts) is not None for ts in selected_ts))

    long_csv, summary_csv, summaries = write_csv_exports(records, selected_ts, output_dir)
    html_path, payload = build_html_map(records, selected_ts, dominant_issue, geojson, output_dir)

    elapsed = round(time.time() - t0, 1)
    state_counts = dict(Counter(r["bundesland"] for r in records))

    print(f"\nFertig in {elapsed:.1f} s!", flush=True)
    print(f"MOSMIX_L Laufzeit (IssueTime): {dominant_issue}", flush=True)
    print(f"Zeitraum: {selected_ts[0]} bis {selected_ts[-1]} ({len(selected_ts)} Stunden)", flush=True)
    print(f"Stationen OK: {len(records)}/{len(stations)} {state_counts} | Fehler: {len(errors)}", flush=True)
    print(f"Stationen mit VV-Werten: {vv_ok} | mit VV10-Werten: {vv10_ok}", flush=True)
    print(f"CSV (72h):     {long_csv}", flush=True)
    print(f"CSV (Summary): {summary_csv}", flush=True)
    print(f"HTML-Karte:    {html_path}", flush=True)

    if errors:
        print("\nFehlgeschlagene Stationen:", flush=True)
        for e in errors[:20]:
            print(f"  - {e}", flush=True)
        if len(errors) > 20:
            print(f"  ... und {len(errors) - 20} weitere", flush=True)

    print("\nTop 5 Stationen (höchste VV10 / niedrigste VV):", flush=True)
    for s in summaries[:5]:
        print(
            f"  - {s['station_name']} ({s['station_id']}, {s['bundesland']}): "
            f"Max VV10 = {s['max_vv10_pct']} %, Min VV = {s['min_vv_m']} m",
            flush=True,
        )

    return {
        "payload": payload,
        "elapsed_s": elapsed,
        "ok_count": len(records),
        "total_count": len(stations),
        "errors": errors,
        "long_csv": long_csv,
        "summary_csv": summary_csv,
        "html_path": html_path,
        "vv_ok": vv_ok,
        "vv10_ok": vv10_ok,
    }


class ServerState:
    def __init__(self, script_dir: pathlib.Path, output_dir: pathlib.Path, hours: int, workers: int) -> None:
        self.script_dir = script_dir
        self.output_dir = output_dir
        self.hours = hours
        self.workers = workers
        self.lock = threading.Lock()
        self.updating = False
        self._html_cache_lock = threading.Lock()
        self._html_cache: Optional[Tuple[int, int, bytes, Optional[bytes], str]] = None

    def get_html_asset(self, html_file: pathlib.Path) -> Tuple[bytes, Optional[bytes], str]:
        st = html_file.stat()
        with self._html_cache_lock:
            if self._html_cache and self._html_cache[0] == st.st_mtime_ns and self._html_cache[1] == st.st_size:
                return self._html_cache[2], self._html_cache[3], self._html_cache[4]
        raw = html_file.read_bytes()
        gz = gzip.compress(raw, compresslevel=5) if len(raw) >= 1536 else None
        etag = '"' + hashlib.blake2b(raw, digest_size=8).hexdigest() + '"'
        with self._html_cache_lock:
            self._html_cache = (st.st_mtime_ns, st.st_size, raw, gz, etag)
        return raw, gz, etag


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


class MosmixRequestHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 20.0

    def __init__(self, *args: Any, server_state: ServerState, **kwargs: Any) -> None:
        self.state = server_state
        super().__init__(*args, **kwargs)

    def handle(self) -> None:
        try:
            super().handle()
        except (ConnectionResetError, BrokenPipeError, TimeoutError, OSError):
            pass

    def _drain_request_body(self) -> None:
        raw_len = self.headers.get("Content-Length")
        if not raw_len:
            return
        try:
            remaining = int(raw_len)
        except ValueError:
            self.close_connection = True
            return
        if remaining > 4 * 1024 * 1024:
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
        cache_control: str = "no-store",
        etag: Optional[str] = None,
        compressible: bool = False,
        precompressed_gz: Optional[bytes] = None,
        head_only: bool = False,
    ) -> None:
        if etag and status == 200:
            inm = self.headers.get("If-None-Match", "")
            if inm:
                norm_etag = etag[2:].strip() if etag.startswith("W/") else etag.strip()
                tokens = [t.strip() for t in inm.split(",")]
                if any(t == "*" or (t[2:].strip() if t.startswith("W/") else t) == norm_etag for t in tokens):
                    self.send_response(304)
                    self.send_header("Cache-Control", cache_control)
                    self.send_header("ETag", etag)
                    if compressible:
                        self.send_header("Vary", "Accept-Encoding")
                    self.end_headers()
                    return
        payload = raw
        use_gz = False
        if compressible and len(raw) >= 1536 and _accepts_gzip(self.headers.get("Accept-Encoding", "")):
            payload = precompressed_gz if precompressed_gz is not None else gzip.compress(raw, compresslevel=1)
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
        self.end_headers()
        if not head_only:
            try:
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _send_json(self, status: int, data: Dict[str, Any], head_only: bool = False) -> None:
        raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send_bytes(
            status, raw, "application/json; charset=utf-8", cache_control="no-store", compressible=True, head_only=head_only
        )

    def _handle_get_or_head(self, head_only: bool = False) -> None:
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html", "/sichtweiten_karte.html"):
            html_file = self.state.output_dir / "sichtweiten_karte.html"
            if not html_file.exists():
                self._send_json(404, {"ok": False, "error": "sichtweiten_karte.html wurde noch nicht erzeugt."}, head_only=head_only)
                return
            raw, gz, etag = self.state.get_html_asset(html_file)
            self._send_bytes(
                200,
                raw,
                "text/html; charset=utf-8",
                cache_control="no-cache",
                etag=etag,
                compressible=True,
                precompressed_gz=gz,
                head_only=head_only,
            )
            return

        if path == "/api/health":
            self._send_json(
                200,
                {"ok": True, "updating": self.state.updating, "hours": self.state.hours},
                head_only=head_only,
            )
            return

        self._send_json(404, {"ok": False, "error": "Unbekannter Pfad"}, head_only=head_only)

    def do_GET(self) -> None:
        self._handle_get_or_head(head_only=False)

    def do_HEAD(self) -> None:
        self._handle_get_or_head(head_only=True)

    def do_POST(self) -> None:
        self._drain_request_body()
        path = self.path.split("?", 1)[0]
        if path != "/api/refresh":
            self._send_json(404, {"ok": False, "error": "Unbekannter Pfad"})
            return

        if not self.state.lock.acquire(blocking=False):
            self._send_json(
                409,
                {"ok": False, "error": "Es läuft bereits eine Aktualisierung. Bitte kurz warten."},
            )
            return

        try:
            self.state.updating = True
            print("\n[Live-Reload] Anfrage von der Website erhalten...", flush=True)
            result = run_update(
                script_dir=self.state.script_dir,
                output_dir=self.state.output_dir,
                hours=self.state.hours,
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
            print(f"[Live-Reload] Fehler: {exc}", file=sys.stderr, flush=True)
            self._send_json(500, {"ok": False, "error": str(exc)})
        finally:
            self.state.updating = False
            self.state.lock.release()

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"[HTTP] {self.address_string()} - {fmt % args}", flush=True)


class _ZeroWakeupHTTPServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, server_address: Any, RequestHandlerClass: Any) -> None:
        import selectors as _selectors
        self._selectors = _selectors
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
        sel = self._selectors.DefaultSelector()
        try:
            sel.register(self, self._selectors.EVENT_READ, data="accept")
            sel.register(self._wake_r, self._selectors.EVENT_READ, data="wake")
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


def run_server(
    script_dir: pathlib.Path,
    output_dir: pathlib.Path,
    hours: int,
    workers: int,
    port: int,
    no_open: bool,
) -> int:
    output_dir.mkdir(parents=True, exist_ok=True)
    html_file = output_dir / "sichtweiten_karte.html"
    if not html_file.exists():
        print("Noch keine HTML-Karte vorhanden – führe zuerst einen Initial-Abruf aus...", flush=True)
        run_update(script_dir=script_dir, output_dir=output_dir, hours=hours, workers=workers)

    state = ServerState(script_dir=script_dir, output_dir=output_dir, hours=hours, workers=workers)
    handler = functools.partial(MosmixRequestHandler, server_state=state)
    httpd = _ZeroWakeupHTTPServer(("127.0.0.1", port), handler)
    url = f"http://127.0.0.1:{port}/"
    print(f"\nLokaler Server gestartet: {url}", flush=True)
    print("Auf der Website kannst du jetzt direkt auf 'Neueste Daten laden' klicken.", flush=True)
    print("Zum Beenden dieses Terminal-Fenster schließen oder Strg+C drücken.\n", flush=True)

    if not no_open:
        _open_timer = threading.Timer(0.4, lambda: webbrowser.open(url))
        _open_timer.daemon = True
        _open_timer.start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nServer wird beendet...", flush=True)
    finally:
        httpd.server_close()
    return 0


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="de">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Sichtweiten-Prognose (DWD MOSMIX_L) – ST, SN &amp; TH</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" crossorigin="" />
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js" crossorigin=""></script>
<style>
  :root {
    --bg: #f4f6f9;
    --panel: #ffffff;
    --border: #d9e0e8;
    --text: #1c2733;
    --muted: #5c6b7a;
    --accent: #0f62fe;
    --accent-soft: #e8f0fe;
    --danger: #c62828;
    --warn: #e65100;
    --shadow: 0 2px 10px rgba(15, 30, 50, 0.08);
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.4;
  }
  .top-nav {
    background: #091e32;
    border-bottom: 1px solid rgba(255,255,255,0.12);
    color: #fff;
  }
  .top-nav-inner {
    max-width: 1520px;
    margin: 0 auto;
    padding: 0 20px;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px 18px;
    min-height: 44px;
  }
  .nav-brand {
    display: inline-flex;
    align-items: center;
    gap: 7px;
    font-weight: 700;
    font-size: 0.92rem;
    letter-spacing: -0.01em;
    color: #fff;
    margin-right: 8px;
    white-space: nowrap;
  }
  .nav-brand svg { width: 17px; height: 17px; color: #60a5fa; flex-shrink: 0; }
  .nav-links {
    display: flex;
    flex-wrap: wrap;
    gap: 2px;
  }
  .nav-links a {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    color: rgba(255,255,255,0.76);
    text-decoration: none;
    font-size: 0.83rem;
    font-weight: 550;
    padding: 11px 12px;
    border-bottom: 2px solid transparent;
    transition: color 0.15s, border-color 0.15s, background 0.15s;
    white-space: nowrap;
  }
  .nav-links a:hover {
    color: #fff;
    background: rgba(255,255,255,0.06);
  }
  .nav-links a.active {
    color: #fff;
    border-bottom-color: #60a5fa;
    background: rgba(255,255,255,0.07);
  }
  .nav-tag {
    font-size: 0.69rem;
    font-weight: 600;
    padding: 1px 5px;
    border-radius: 4px;
    background: rgba(255,255,255,0.12);
    color: rgba(255,255,255,0.82);
    font-variant-numeric: tabular-nums;
  }
  .nav-links a.active .nav-tag { background: rgba(96,165,250,0.24); color: #dbeafe; }
  header {
    background: linear-gradient(120deg, #0d2b45 0%, #1d4e7a 100%);
    color: #fff;
    padding: 14px 20px;
    box-shadow: var(--shadow);
  }
  .header-row {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    max-width: 1520px;
    margin: 0 auto;
  }
  header h1 {
    margin: 0;
    font-size: 1.2rem;
    font-weight: 650;
    letter-spacing: -0.01em;
  }
  .subtitle {
    margin-top: 3px;
    font-size: 0.82rem;
    color: rgba(255,255,255,0.82);
  }
  .header-right {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 10px;
  }
  .stats-row {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
  }
  .stat-pill {
    background: rgba(255,255,255,0.13);
    border: 1px solid rgba(255,255,255,0.2);
    border-radius: 10px;
    padding: 6px 12px;
    font-size: 0.8rem;
  }
  .stat-pill strong {
    font-size: 0.98rem;
    margin-right: 4px;
  }
  .refresh-btn {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    background: #ffffff;
    color: #0d2b45;
    border: 1px solid rgba(255,255,255,0.6);
    border-radius: 8px;
    padding: 7px 13px;
    font-size: 0.82rem;
    font-weight: 600;
    cursor: pointer;
    box-shadow: 0 1px 4px rgba(0,0,0,0.14);
    transition: background 0.15s, opacity 0.15s, transform 0.08s;
  }
  .refresh-btn svg { width: 14px; height: 14px; flex-shrink: 0; }
  .refresh-btn:hover:not(:disabled) {
    background: #e8f1fb;
  }
  .refresh-btn:disabled {
    opacity: 0.72;
    cursor: wait;
  }
  .refresh-banner {
    display: none;
    max-width: 1520px;
    margin: 12px auto 0;
    padding: 9px 14px;
    border-radius: 10px;
    font-size: 0.84rem;
    border: 1px solid var(--border);
    background: #eef4fc;
    color: #163a63;
  }
  .refresh-banner.show { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
  .refresh-banner.ok { background: #e9f7ee; border-color: #a9dfc0; color: #165a34; }
  .refresh-banner.warn { background: #fff7e6; border-color: #ffd591; color: #7a4600; }
  .refresh-banner.err { background: #fdecec; border-color: #f5b7b1; color: #7f1d1d; }
  .refresh-banner code {
    background: rgba(0,0,0,0.06);
    padding: 1px 5px;
    border-radius: 4px;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 0.8rem;
  }
  .banner-close {
    border: none;
    background: transparent;
    color: inherit;
    font-size: 1rem;
    cursor: pointer;
    padding: 0 4px;
    line-height: 1;
  }
  .container {
    max-width: 1520px;
    margin: 14px auto;
    padding: 0 16px 28px;
    display: flex;
    flex-direction: column;
    gap: 14px;
  }
  .controls {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 12px 16px;
    box-shadow: var(--shadow);
    display: flex;
    flex-direction: column;
    gap: 10px;
  }
  .ctrl-line {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 12px;
    justify-content: space-between;
  }
  .ctrl-divider {
    height: 1px;
    background: var(--border);
    opacity: 0.75;
  }
  .btn-group {
    display: inline-flex;
    border: 1px solid var(--border);
    border-radius: 8px;
    overflow: hidden;
    background: #fff;
  }
  button {
    font: inherit;
    cursor: pointer;
    border: 1px solid var(--border);
    background: #fff;
    color: var(--text);
    border-radius: 8px;
    padding: 6px 11px;
    font-size: 0.84rem;
    transition: background 0.15s, color 0.15s, border-color 0.15s;
  }
  button:hover { background: #f0f4f8; }
  .btn-group button {
    border: none;
    border-right: 1px solid var(--border);
    border-radius: 0;
  }
  .btn-group button:last-child { border-right: none; }
  button.active {
    background: var(--accent);
    color: #fff;
    border-color: var(--accent);
  }
  button.active:hover { background: #0353e9; }
  .extrem-btn.active {
    background: #7a1fa2;
    border-color: #7a1fa2;
  }
  .slider-wrap {
    flex: 1 1 320px;
    display: flex;
    align-items: center;
    gap: 8px;
    min-width: 260px;
  }
  .slider-wrap input[type="range"] {
    flex: 1;
    accent-color: var(--accent);
    cursor: pointer;
  }
  .time-badge {
    font-variant-numeric: tabular-nums;
    font-weight: 600;
    font-size: 0.88rem;
    background: var(--accent-soft);
    color: #0b41a1;
    border: 1px solid rgba(15, 98, 254, 0.18);
    padding: 5px 10px;
    border-radius: 8px;
    min-width: 175px;
    text-align: center;
  }
  html.dark-mode .time-badge {
    background: #172b47;
    color: #eef5ff;
    border-color: #2d4d7a;
  }
  .filters {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 12px;
    font-size: 0.84rem;
  }
  .filters label {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    cursor: pointer;
    user-select: none;
  }
  .search-input {
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 6px 10px;
    font-size: 0.84rem;
    min-width: 210px;
  }
  .main-grid {
    display: grid;
    grid-template-columns: minmax(0, 1.85fr) minmax(350px, 1fr);
    gap: 14px;
    align-items: stretch;
  }
  @media (max-width: 1060px) {
    .main-grid { grid-template-columns: 1fr; }
  }
  .card {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 12px;
    box-shadow: var(--shadow);
    overflow: hidden;
    display: flex;
    flex-direction: column;
  }
  .map-wrap {
    position: relative;
  }
  #map {
    width: 100%;
    height: 550px;
    background: #e9eff4;
  }
  .map-expand-btn {
    position: absolute;
    top: 10px;
    right: 58px;
    z-index: 600;
    background: rgba(255, 255, 255, 0.94);
    color: #0f172a;
    border: 1px solid rgba(15, 23, 42, 0.22);
    border-radius: 8px;
    padding: 5px 10px;
    font-size: 0.78rem;
    font-weight: 650;
    box-shadow: 0 2px 8px rgba(15, 30, 50, 0.14);
  }
  .map-expand-btn:hover { background: #e8f0fe; border-color: #93c5fd; }
  body.map-expanded .top-nav,
  body.map-expanded header,
  body.map-expanded .hint {
    display: none;
  }
  body.map-expanded .container {
    max-width: 100%;
    margin: 0;
    padding: 8px 12px 18px;
    gap: 8px;
  }
  body.map-expanded .controls {
    padding: 8px 12px;
    gap: 6px;
    position: sticky;
    top: 0;
    z-index: 700;
    border-radius: 10px;
  }
  body.map-expanded .main-grid {
    grid-template-columns: 1fr;
  }
  body.map-expanded #map {
    height: calc(100vh - 195px);
    min-height: 580px;
  }
  body.map-expanded .map-expand-btn {
    background: #0f172a;
    color: #fff;
    border-color: #0f172a;
  }
  body.map-expanded .map-expand-btn:hover { background: #1e293b; }
  .legend {
    padding: 8px 14px;
    border-top: 1px solid var(--border);
    background: #fafbfd;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 10px 14px;
    font-size: 0.78rem;
  }
  .legend-title { font-weight: 600; color: var(--text); margin-right: 4px; }
  .legend-item { display: inline-flex; align-items: center; gap: 5px; color: var(--muted); }
  .swatch {
    width: 12px;
    height: 12px;
    border-radius: 50%;
    border: 1px solid rgba(0,0,0,0.28);
    display: inline-block;
  }
  .detail-header {
    padding: 12px 16px;
    border-bottom: 1px solid var(--border);
    background: #fafbfd;
  }
  .detail-header h2 {
    margin: 0;
    font-size: 1rem;
    font-weight: 650;
  }
  .detail-meta {
    margin-top: 3px;
    font-size: 0.8rem;
    color: var(--muted);
  }
  .detail-body {
    padding: 12px 16px;
    display: flex;
    flex-direction: column;
    gap: 12px;
    flex: 1;
  }
  .kpi-grid {
    display: grid;
    grid-template-columns: repeat(2, 1fr);
    gap: 8px;
  }
  .kpi {
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 8px 10px;
    background: #fbfcfe;
  }
  .kpi .lbl { font-size: 0.72rem; color: var(--muted); }
  .kpi .val { font-size: 1.05rem; font-weight: 700; margin-top: 2px; font-variant-numeric: tabular-nums; }
  .chart-box {
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 8px 8px 4px;
    background: #fff;
  }
  .chart-title {
    font-size: 0.77rem;
    font-weight: 600;
    color: var(--muted);
    margin: 0 0 5px 4px;
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 6px;
  }
  .chart-controls {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    font-weight: 500;
    font-size: 0.74rem;
    color: var(--text);
  }
  .chart-controls select,
  .chart-controls input[type="number"] {
    font: inherit;
    font-size: 0.74rem;
    padding: 2px 5px;
    border: 1px solid var(--border);
    border-radius: 6px;
    background: #fff;
    color: var(--text);
  }
  .chart-controls input[type="number"] {
    width: 66px;
    font-variant-numeric: tabular-nums;
  }
  .cap-note {
    font-size: 0.72rem;
    color: #9a3412;
    background: #fff7ed;
    border: 1px solid #fed7aa;
    border-radius: 5px;
    padding: 1px 6px;
    font-weight: 500;
  }
  .chart-box svg {
    width: 100%;
    height: 150px;
    display: block;
    cursor: crosshair;
  }
  .placeholder {
    color: var(--muted);
    font-size: 0.88rem;
    padding: 20px 8px;
    text-align: center;
  }
  .table-header {
    padding: 10px 16px;
    border-bottom: 1px solid var(--border);
    display: flex;
    justify-content: space-between;
    align-items: center;
    background: #fafbfd;
    font-size: 0.88rem;
  }
  .table-wrap {
    max-height: 400px;
    overflow: auto;
  }
  table {
    width: 100%;
    border-collapse: collapse;
    font-size: 0.83rem;
    font-variant-numeric: tabular-nums;
  }
  thead th {
    position: sticky;
    top: 0;
    background: #eef2f6;
    border-bottom: 1px solid var(--border);
    padding: 8px 10px;
    text-align: left;
    font-weight: 600;
    cursor: pointer;
    user-select: none;
    white-space: nowrap;
  }
  thead th:hover { background: #e2e8f0; }
  thead th.num, tbody td.num { text-align: right; }
  tbody tr {
    border-bottom: 1px solid #edf1f5;
    cursor: pointer;
  }
  tbody tr:hover { background: #f3f7fc; }
  tbody tr.selected { background: #e5effd; }
  tbody td { padding: 6px 10px; white-space: nowrap; }
  .pill {
    display: inline-block;
    padding: 2px 7px;
    border-radius: 999px;
    font-weight: 600;
    font-size: 0.78rem;
    border: 1px solid rgba(0,0,0,0.12);
  }
  .hint {
    font-size: 0.76rem;
    color: var(--muted);
    text-align: right;
  }
</style>
</head>
<body>
<nav class="top-nav" aria-label="Hauptmenü">
  <div class="top-nav-inner">
    <div class="nav-brand">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M17.5 19H9a7 7 0 1 1 6.71-9h1.79a4.5 4.5 0 1 1 0 9Z"/></svg>
      Wetter-Prognose
    </div>
    <div class="nav-links">
      <a href="/mosmix" class="active">MOSMIX <span class="nav-tag">72h</span></a>
      <a href="/icon-d2" id="navIconD2">ICON-D2 <span class="nav-tag">48h</span></a>
      <a href="/icon-ruc" id="navIconRuc">ICON-RUC <span class="nav-tag">27h</span></a>
      <a href="/icon-eu" id="navIconEu">ICON-EU <span class="nav-tag">120h</span></a>
      <a href="/aifs" id="navAifs">AIFS <span class="nav-tag">180h</span></a>
      <a href="/ifs" id="navIfs">IFS <span class="nav-tag">240h</span></a>
    </div>
  </div>
</nav>
<header>
  <div class="header-row">
    <div>
      <h1>Sichtweiten-Prognose (DWD MOSMIX_L) – ST, SN &amp; TH</h1>
      <div class="subtitle" id="metaLine"></div>
    </div>
    <div class="header-right">
      <div class="stats-row">
        <div class="stat-pill"><strong id="statShown">0</strong> Stationen</div>
        <div class="stat-pill"><strong id="statLow">0</strong> VV &lt; 1000 m</div>
        <div class="stat-pill"><strong id="statProb">0</strong> VV10 ≥ 30 %</div>
      </div>
      <button id="btnRefresh" class="refresh-btn" title="Aktuelle MOSMIX_L-Daten vom DWD nachladen">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12a9 9 0 0 0-9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/><path d="M3 12a9 9 0 0 0 9 9 9.75 9.75 0 0 0 6.74-2.74L21 16"/><path d="M16 16h5v5"/></svg>
        Neueste Daten laden
      </button>
    </div>
  </div>
</header>

<div id="refreshBanner" class="refresh-banner" role="status">
  <span id="refreshBannerText"></span>
  <button id="refreshBannerClose" class="banner-close" aria-label="Hinweis schließen">×</button>
</div>

<div class="container">
  <section class="controls">
    <div class="ctrl-line">
      <div class="btn-group" role="group" aria-label="Anzeigemodus">
        <button id="modeVV" class="active">Sichtweite (VV)</button>
        <button id="modeVV10">Wahrsch. &lt; 1000 m (VV10)</button>
      </div>

      <div class="slider-wrap">
        <button id="btnPrev" title="Vorherige Stunde (←)">◀</button>
        <button id="btnPlay" title="Animation starten/pausieren">▶ Play</button>
        <button id="btnNext" title="Nächste Stunde (→)">▶</button>
        <input id="timeSlider" type="range" min="0" max="71" value="0" />
        <span class="time-badge" id="timeLabel">—</span>
      </div>

      <button id="btnExtrem" class="extrem-btn" title="Minimum VV bzw. Maximum VV10 über den gesamten Zeitraum">72h-Extrem</button>
    </div>

    <div class="ctrl-divider"></div>

    <div class="ctrl-line">
      <div class="filters">
        <span style="font-weight:600;color:var(--muted);">Länder:</span>
        <label><input type="checkbox" class="state-cb" value="Sachsen-Anhalt" checked /> Sachsen-Anhalt</label>
        <label><input type="checkbox" class="state-cb" value="Sachsen" checked /> Sachsen</label>
        <label><input type="checkbox" class="state-cb" value="Thüringen" checked /> Thüringen</label>
        <label style="margin-left:8px;"><input type="checkbox" id="cbCritical" /> Nur VV &lt; 1000 m oder VV10 ≥ 20 %</label>
      </div>
      <input id="searchInput" class="search-input" type="search" placeholder="Station oder ID suchen…" />
    </div>
  </section>

  <section class="main-grid">
    <div class="card">
      <div class="map-wrap">
        <div id="map"></div>
        <button id="btnExpandMap" class="map-expand-btn" type="button" title="Karten-Großansicht umschalten (Taste F / Esc)">⛶ Großansicht</button>
      </div>
      <div class="legend" id="legend"></div>
    </div>

    <div class="card">
      <div class="detail-header">
        <h2 id="detailName">Station auswählen</h2>
        <div class="detail-meta" id="detailMeta">Klicke auf einen Punkt auf der Karte oder eine Zeile in der Tabelle.</div>
      </div>
      <div class="detail-body" id="detailBody">
        <div class="placeholder">Hier erscheinen die 72-Stunden-Verläufe für Sichtweite (<strong>VV</strong>) und Wahrscheinlichkeit unter 1000 m (<strong>VV10</strong>).</div>
      </div>
    </div>
  </section>

  <section class="card">
    <div class="table-header">
      <div><strong>Stationsübersicht</strong> <span id="tableCount" style="color:var(--muted);"></span></div>
      <div style="font-size:0.78rem;color:var(--muted);">Spaltenkopf klicken zum Sortieren · Zeile klicken zum Zoomen · Klick ins Diagramm springt zur Stunde</div>
    </div>
    <div class="table-wrap">
      <table id="stationTable">
        <thead>
          <tr>
            <th data-key="name">Station</th>
            <th data-key="id">ID</th>
            <th data-key="state">Bundesland</th>
            <th data-key="elev" class="num">Höhe (m)</th>
            <th data-key="curVv" class="num">VV aktuell</th>
            <th data-key="curVv10" class="num">VV10 aktuell</th>
            <th data-key="minVv" class="num">Min VV (72h)</th>
            <th data-key="maxVv10" class="num">Max VV10 (72h)</th>
          </tr>
        </thead>
        <tbody id="tableBody"></tbody>
      </table>
    </div>
  </section>

  <div class="hint" id="footerInfo"></div>
</div>

<script id="mosmix-data" type="application/json">__PAYLOAD_JSON__</script>
<script>
(() => {
  let DATA = JSON.parse(document.getElementById("mosmix-data").textContent);
  const SS_VIEW_KEY = "portal_view_mosmix_v1";
  let savedView = null;
  try {
    const rawView = sessionStorage.getItem(SS_VIEW_KEY);
    if (rawView) savedView = JSON.parse(rawView);
  } catch (_e) { savedView = null; }

  const state = {
    mode: (savedView && (savedView.mode === "vv" || savedView.mode === "vv10")) ? savedView.mode : "vv", // "vv" | "vv10"
    hourIdx: (savedView && Number.isFinite(Number(savedView.hourIdx))) ? Math.max(0, Number(savedView.hourIdx)) : 0,
    extrem: Boolean(savedView && savedView.extrem),
    states: (savedView && Array.isArray(savedView.states) && savedView.states.length)
      ? new Set(savedView.states)
      : new Set(["Sachsen-Anhalt", "Sachsen", "Thüringen"]),
    criticalOnly: Boolean(savedView && savedView.criticalOnly),
    search: (savedView && typeof savedView.search === "string") ? savedView.search : "",
    selectedId: (savedView && typeof savedView.selectedId === "string") ? savedView.selectedId : null,
    sortKey: (savedView && typeof savedView.sortKey === "string") ? savedView.sortKey : "maxVv10",
    sortAsc: (savedView && typeof savedView.sortAsc === "boolean") ? savedView.sortAsc : false,
    playing: false,
    playTimer: null,
    vvYMaxMode: (savedView && typeof savedView.vvYMaxMode === "string") ? savedView.vvYMaxMode : "auto",  // "auto" | "1000" | "2000" | "5000" | "10000" | "custom"
    vvYMaxCustom: (savedView && Number.isFinite(Number(savedView.vvYMaxCustom))) ? Number(savedView.vvYMaxCustom) : 3000,  // Meter
    serverAvailable: false,
    refreshing: false,
    mapExpanded: false,
  };

  let _saveViewTimer = null;
  function _flushViewState() {
    if (_saveViewTimer !== null) {
      clearTimeout(_saveViewTimer);
      _saveViewTimer = null;
    }
    try {
      sessionStorage.setItem(SS_VIEW_KEY, JSON.stringify({
        mode: state.mode,
        hourIdx: state.hourIdx,
        extrem: state.extrem,
        states: Array.from(state.states),
        criticalOnly: state.criticalOnly,
        search: state.search,
        selectedId: state.selectedId,
        sortKey: state.sortKey,
        sortAsc: state.sortAsc,
        vvYMaxMode: state.vvYMaxMode,
        vvYMaxCustom: state.vvYMaxCustom,
      }));
    } catch (_e) {}
  }
  function saveViewState() {
    if (_saveViewTimer !== null) return;
    _saveViewTimer = setTimeout(_flushViewState, 250);
  }

  const slider = document.getElementById("timeSlider");
  const btnExtrem = document.getElementById("btnExtrem");
  const btnRefresh = document.getElementById("btnRefresh");
  const btnExpandMap = document.getElementById("btnExpandMap");
  const refreshBanner = document.getElementById("refreshBanner");
  const refreshBannerText = document.getElementById("refreshBannerText");

  function toggleMapExpanded(force) {
    const next = typeof force === "boolean" ? force : !state.mapExpanded;
    if (next === state.mapExpanded) return;
    state.mapExpanded = next;
    document.body.classList.toggle("map-expanded", next);
    if (btnExpandMap) {
      btnExpandMap.textContent = next ? "✕ Normalansicht" : "⛶ Großansicht";
      btnExpandMap.title = next
        ? "Zur Normalansicht zurück (Taste F / Esc)"
        : "Karten-Großansicht umschalten (Taste F / Esc)";
    }
    requestAnimationFrame(() => map.invalidateSize());
    setTimeout(() => map.invalidateSize(), 180);
  }
  if (btnExpandMap) {
    btnExpandMap.addEventListener("click", () => toggleMapExpanded());
  }
  function stepHour(dir) {
    stopPlay();
    state.extrem = false;
    btnExtrem.classList.remove("active");
    const maxIdx = Math.max(0, DATA.meta.hours - 1);
    const nextIdx = Math.max(0, Math.min(maxIdx, state.hourIdx + (dir < 0 ? -1 : 1)));
    if (nextIdx === state.hourIdx) return;
    state.hourIdx = nextIdx;
    slider.value = String(state.hourIdx);
    renderLegend();
    renderMapAndStats();
    renderDetail();
    saveViewState();
  }

  document.addEventListener("keydown", ev => {
    const tag = ev.target && ev.target.tagName ? ev.target.tagName.toUpperCase() : "";
    if (ev.key === "Escape" && state.mapExpanded) {
      toggleMapExpanded(false);
    } else if ((ev.key === "ArrowLeft" || ev.key === "ArrowRight") && !ev.ctrlKey && !ev.metaKey && !ev.altKey && !ev.shiftKey) {
      const psaBd = document.getElementById("psaBackdrop");
      if (psaBd && !psaBd.classList.contains("hidden")) return;
      const isRange = tag === "INPUT" && ev.target.type === "range";
      const isEditable = tag === "TEXTAREA" || tag === "SELECT" || (ev.target && ev.target.isContentEditable)
        || (tag === "INPUT" && !isRange && ev.target.type !== "checkbox" && ev.target.type !== "button");
      if (isEditable) return;
      if (isRange && ev.target !== slider) return;
      ev.preventDefault();
      stepHour(ev.key === "ArrowLeft" ? -1 : 1);
    } else if ((ev.key === "f" || ev.key === "F") && !ev.ctrlKey && !ev.metaKey && !ev.altKey && !["INPUT", "TEXTAREA", "SELECT"].includes(tag)) {
      ev.preventDefault();
      toggleMapExpanded();
    }
  });
  window.addEventListener("pagehide", _flushViewState);
  window.addEventListener("beforeunload", _flushViewState);

  function showBanner(htmlText, kind = "") {
    refreshBannerText.innerHTML = htmlText;
    refreshBanner.className = "refresh-banner show" + (kind ? ` ${kind}` : "");
  }

  function hideBanner() {
    refreshBanner.className = "refresh-banner";
  }

  document.getElementById("refreshBannerClose").addEventListener("click", hideBanner);

  function updateMetaUI() {
    const meta = DATA.meta;
    document.getElementById("metaLine").textContent =
      `MOSMIX_L Lauf: ${meta.issueLocal} (${meta.issueUtc}) · ${meta.stationCount} Stationen · ${meta.hours} Stunden`;
    document.getElementById("footerInfo").textContent =
      `Quelle: Deutscher Wetterdienst (opendata.dwd.de, MOSMIX_L) · Erstellt: ${meta.generatedLocal} · Grenzen: deutschlandGeoJSON`;
    slider.max = String(Math.max(0, meta.hours - 1));
    if (state.hourIdx >= meta.hours) {
      state.hourIdx = Math.max(0, meta.hours - 1);
    }
    slider.value = String(state.hourIdx);
    btnExtrem.textContent = `${meta.hours}h-Extrem`;
  }

  // Prüfe, ob die Seite über den lokalen Python-Server läuft
  async function checkServerAvailability() {
    if (location.protocol !== "http:" && location.protocol !== "https:") {
      state.serverAvailable = false;
      btnRefresh.title = "Für Live-Reload bitte Sichtweiten_Karte_starten.command doppelklicken oder mit --serve starten";
      return;
    }
    try {
      const resp = await fetch("/api/health", { cache: "no-store" });
      if (resp.ok) {
        const info = await resp.json();
        state.serverAvailable = Boolean(info && info.ok);
      }
    } catch (_err) {
      state.serverAvailable = false;
    }
  }

  // Farbskalen
  const VV_LEGEND = [
    { color: "#4a148c", label: "< 200 m", text: "#fff" },
    { color: "#d32f2f", label: "200–499 m", text: "#fff" },
    { color: "#f57c00", label: "500–999 m", text: "#fff" },
    { color: "#fdd835", label: "1–3,9 km", text: "#222" },
    { color: "#8bc34a", label: "4–9,9 km", text: "#1a2a12" },
    { color: "#0097a7", label: "≥ 10 km", text: "#fff" },
    { color: "#9e9e9e", label: "k. A.", text: "#fff" },
  ];
  const VV10_LEGEND = [
    { color: "#b0d4e3", label: "0 %", text: "#1c2733" },
    { color: "#fff59d", label: "1–14 %", text: "#222" },
    { color: "#ffd54f", label: "15–29 %", text: "#222" },
    { color: "#f57c00", label: "30–49 %", text: "#fff" },
    { color: "#d32f2f", label: "50–74 %", text: "#fff" },
    { color: "#4a148c", label: "≥ 75 %", text: "#fff" },
    { color: "#9e9e9e", label: "k. A.", text: "#fff" },
  ];

  function vvColor(v) {
    if (v === null || v === undefined) return { fill: "#9e9e9e", text: "#fff" };
    if (v < 200) return { fill: "#4a148c", text: "#fff" };
    if (v < 500) return { fill: "#d32f2f", text: "#fff" };
    if (v < 1000) return { fill: "#f57c00", text: "#fff" };
    if (v < 4000) return { fill: "#fdd835", text: "#222" };
    if (v < 10000) return { fill: "#8bc34a", text: "#1a2a12" };
    return { fill: "#0097a7", text: "#fff" };
  }

  function vv10Color(v) {
    if (v === null || v === undefined) return { fill: "#9e9e9e", text: "#fff" };
    if (v === 0) return { fill: "#b0d4e3", text: "#1c2733" };
    if (v < 15) return { fill: "#fff59d", text: "#222" };
    if (v < 30) return { fill: "#ffd54f", text: "#222" };
    if (v < 50) return { fill: "#f57c00", text: "#fff" };
    if (v < 75) return { fill: "#d32f2f", text: "#fff" };
    return { fill: "#4a148c", text: "#fff" };
  }

  function fmtVv(v) {
    if (v === null || v === undefined) return "–";
    if (v >= 10000) return `${(v / 1000).toFixed(0)} km`;
    if (v >= 1000) return `${(v / 1000).toFixed(1).replace(".", ",")} km`;
    return `${v} m`;
  }

  function fmtAxisVv(v) {
    if (v === 0) return "0";
    if (v < 1000) return `${Math.round(v)} m`;
    const km = v / 1000;
    return Number.isInteger(km) ? `${km} km` : `${km.toFixed(1).replace(".", ",")} km`;
  }

  function fmtPct(v) {
    if (v === null || v === undefined) return "–";
    return `${v} %`;
  }

  function getStationValues(st) {
    const curVv = state.extrem ? st.minVv : st.vv[state.hourIdx];
    const curVv10 = state.extrem ? st.maxVv10 : st.vv10[state.hourIdx];
    return { curVv, curVv10 };
  }

  function escHtml(s) {
    return String(s).replace(/[&<>"']/g, ch => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
    }[ch]));
  }

  function buildVvTicks(yMax) {
    let step;
    if (yMax <= 1000) step = 250;
    else if (yMax <= 2000) step = 500;
    else if (yMax <= 4000) step = 1000;
    else if (yMax <= 6000) step = 1500;
    else if (yMax <= 10000) step = 2500;
    else if (yMax <= 20000) step = 5000;
    else if (yMax <= 40000) step = 10000;
    else step = Math.ceil(yMax / 4 / 5000) * 5000;

    const ticks = [];
    for (let v = 0; v <= yMax; v += step) {
      ticks.push({ val: v, label: fmtAxisVv(v) });
    }
    if (ticks[ticks.length - 1].val < yMax) {
      if ((yMax - ticks[ticks.length - 1].val) < step * 0.35 && ticks.length > 1) {
        ticks.pop();
      }
      ticks.push({ val: yMax, label: fmtAxisVv(yMax) });
    }
    return ticks;
  }

  function resolveVvYMax(vvVals) {
    const rawMaxVv = vvVals.length ? Math.max(...vvVals) : 20000;
    if (state.vvYMaxMode === "auto") {
      if (rawMaxVv <= 10000) return 10000;
      if (rawMaxVv <= 20000) return 20000;
      if (rawMaxVv <= 35000) return 35000;
      return Math.ceil(rawMaxVv / 10000) * 10000;
    }
    if (state.vvYMaxMode === "custom") {
      const c = Number(state.vvYMaxCustom);
      if (Number.isFinite(c) && c >= 200) return Math.min(60000, Math.round(c));
      return 3000;
    }
    const fixed = Number(state.vvYMaxMode);
    return Number.isFinite(fixed) && fixed >= 200 ? fixed : 5000;
  }

  // Karte initialisieren (Canvas-Renderer für schnelle Updates bei vielen Stationen)
  const map = L.map("map", { preferCanvas: true });
  const osm = L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
    maxZoom: 14,
    attribution: '&copy; OpenStreetMap-Mitwirkende',
  });
  const positron = L.tileLayer("https://{s}.basemaps.cartocdn.com/light_all/{z}/{x}/{y}{r}.png", {
    maxZoom: 14,
    attribution: '&copy; OpenStreetMap &copy; CARTO',
  }).addTo(map);
  L.control.layers({ "Hell (CartoDB Positron)": positron, "OpenStreetMap": osm }, {}, { position: "topright" }).addTo(map);

  const geoLayer = L.geoJSON(DATA.geo, {
    style: {
      color: "#1e3a5f",
      weight: 2,
      fillColor: "#dce8f5",
      fillOpacity: 0.12,
    },
    interactive: false,
  }).addTo(map);
  map.fitBounds(geoLayer.getBounds(), { padding: [18, 18] });

  const markerLayer = L.layerGroup().addTo(map);
  const markerMap = new Map();
  const markerTooltipCache = new Map();

  function renderLegend() {
    const meta = DATA.meta;
    const items = state.mode === "vv" ? VV_LEGEND : VV10_LEGEND;
    const title = state.mode === "vv"
      ? (state.extrem ? `Min. Sichtweite (${meta.hours}h):` : "Sichtweite (VV):")
      : (state.extrem ? `Max. Wahrsch. < 1000 m (${meta.hours}h):` : "Wahrsch. < 1000 m (VV10):");
    document.getElementById("legend").innerHTML =
      `<span class="legend-title">${title}</span>` +
      items.map(it =>
        `<span class="legend-item"><span class="swatch" style="background:${it.color}"></span>${it.label}</span>`
      ).join("");
  }

  function filteredStations() {
    const q = state.search.trim().toLowerCase();
    return DATA.stations.filter(st => {
      if (!state.states.has(st.state)) return false;
      if (q && !st.name.toLowerCase().includes(q) && !st.id.toLowerCase().includes(q)) return false;
      if (state.criticalOnly) {
        const { curVv, curVv10 } = getStationValues(st);
        const isCrit = (curVv !== null && curVv < 1000) || (curVv10 !== null && curVv10 >= 20);
        if (!isCrit) return false;
      }
      return true;
    });
  }

  function renderMapAndStats() {
    const list = filteredStations();
    let lowCount = 0;
    let probCount = 0;

    const enriched = list.map(st => {
      const { curVv, curVv10 } = getStationValues(st);
      if (curVv !== null && curVv < 1000) lowCount++;
      if (curVv10 !== null && curVv10 >= 30) probCount++;
      const isCrit = (curVv !== null && curVv < 1000) || (curVv10 !== null && curVv10 >= 30);
      const isSel = st.id === state.selectedId;
      return { st, curVv, curVv10, isCrit, isSel };
    });

    enriched.sort((a, b) => {
      const pa = (a.isSel ? 2 : 0) + (a.isCrit ? 1 : 0);
      const pb = (b.isSel ? 2 : 0) + (b.isCrit ? 1 : 0);
      if (pa !== pb) return pa - pb;
      if (state.mode === "vv") return (b.curVv ?? 1e9) - (a.curVv ?? 1e9);
      return (a.curVv10 ?? -1) - (b.curVv10 ?? -1);
    });

    const visibleIds = new Set();
    const labelMode = state.extrem ? `${DATA.meta.hours}h-Extrem` : (DATA.timesShort[state.hourIdx] || "");

    for (const item of enriched) {
      const { st, curVv, curVv10, isCrit, isSel } = item;
      visibleIds.add(st.id);
      const col = state.mode === "vv" ? vvColor(curVv) : vv10Color(curVv10);
      const radius = isSel ? 10.5 : (isCrit ? 8 : 5.8);
      const style = {
        radius,
        fillColor: col.fill,
        color: isSel ? "#000000" : (isCrit ? "#111827" : "rgba(15,23,42,0.55)"),
        weight: isSel ? 3 : (isCrit ? 1.8 : 1),
        fillOpacity: 0.92,
      };
      const tipHtml =
        `<div style="font-size:12px;line-height:1.35;">` +
        `<strong>${escHtml(st.name)}</strong> (${escHtml(st.id)})<br/>` +
        `${escHtml(st.state)}${st.elev !== null ? ` · ${Math.round(st.elev)} m` : ""}<br/>` +
        `<span style="color:#475569;">${escHtml(labelMode)}</span><br/>` +
        `VV: <strong>${fmtVv(curVv)}</strong> · VV10: <strong>${fmtPct(curVv10)}</strong>` +
        `</div>`;

      let marker = markerMap.get(st.id);
      if (!marker) {
        marker = L.circleMarker([st.lat, st.lon], style);
        marker.bindTooltip(tipHtml, { direction: "top", offset: [0, -6] });
        marker.on("click", () => selectStation(st.id, false));
        markerMap.set(st.id, marker);
        markerTooltipCache.set(st.id, tipHtml);
        marker.addTo(markerLayer);
      } else {
        marker.setLatLng([st.lat, st.lon]);
        marker.setStyle(style);
        marker.setRadius(radius);
        if (markerTooltipCache.get(st.id) !== tipHtml) {
          marker.setTooltipContent(tipHtml);
          markerTooltipCache.set(st.id, tipHtml);
        }
        if (!markerLayer.hasLayer(marker)) marker.addTo(markerLayer);
        if (isSel || isCrit) marker.bringToFront();
      }
    }
    for (const [id, marker] of markerMap.entries()) {
      if (!visibleIds.has(id) && markerLayer.hasLayer(marker)) {
        markerLayer.removeLayer(marker);
      }
    }

    document.getElementById("statShown").textContent = String(list.length);
    document.getElementById("statLow").textContent = String(lowCount);
    document.getElementById("statProb").textContent = String(probCount);
    document.getElementById("timeLabel").textContent = state.extrem
      ? `${DATA.meta.hours}h-Extrem`
      : (DATA.timesShort[state.hourIdx] || "—");

    renderTable(list);
    saveViewState();
  }

  function renderTable(list) {
    const rows = list.map(st => {
      const { curVv, curVv10 } = getStationValues(st);
      return {
        name: st.name,
        id: st.id,
        state: st.state,
        elev: st.elev,
        curVv,
        curVv10,
        minVv: st.minVv,
        maxVv10: st.maxVv10,
      };
    });

    const key = state.sortKey;
    const asc = state.sortAsc;
    rows.sort((a, b) => {
      const va = a[key], vb = b[key];
      const aNull = va === null || va === undefined;
      const bNull = vb === null || vb === undefined;
      if (aNull && bNull) return a.name.localeCompare(b.name, "de");
      if (aNull) return 1;
      if (bNull) return -1;
      let cmp = typeof va === "string" ? va.localeCompare(vb, "de") : va - vb;
      if (cmp === 0) cmp = a.name.localeCompare(b.name, "de");
      return asc ? cmp : -cmp;
    });

    const tbody = document.getElementById("tableBody");
    tbody.innerHTML = rows.map(r => {
      const cVv = vvColor(r.curVv);
      const cV10 = vv10Color(r.curVv10);
      const selCls = r.id === state.selectedId ? ' class="selected"' : "";
      return `<tr data-id="${escHtml(r.id)}"${selCls}>` +
        `<td><strong>${escHtml(r.name)}</strong></td>` +
        `<td>${escHtml(r.id)}</td>` +
        `<td>${escHtml(r.state)}</td>` +
        `<td class="num">${r.elev !== null ? Math.round(r.elev) : "–"}</td>` +
        `<td class="num"><span class="pill" style="background:${cVv.fill};color:${cVv.text}">${fmtVv(r.curVv)}</span></td>` +
        `<td class="num"><span class="pill" style="background:${cV10.fill};color:${cV10.text}">${fmtPct(r.curVv10)}</span></td>` +
        `<td class="num">${fmtVv(r.minVv)}</td>` +
        `<td class="num">${fmtPct(r.maxVv10)}</td>` +
      `</tr>`;
    }).join("");

    document.getElementById("tableCount").textContent = `(${rows.length} angezeigt)`;
  }

  document.getElementById("tableBody").addEventListener("click", ev => {
    const tr = ev.target && ev.target.closest ? ev.target.closest("tr[data-id]") : null;
    if (tr && tr.dataset.id) selectStation(tr.dataset.id, true);
  });

  function buildSvgLineChart(values, opts) {
    const W = 420, H = 150;
    const padL = 48, padR = 10, padT = 10, padB = 24;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;
    const n = values.length;
    const yMax = opts.yMax;
    const clipId = opts.clipId;

    const xOf = i => padL + (n <= 1 ? 0 : (i / (n - 1)) * plotW);
    // Keine künstliche Kappung – SVG clipPath schneidet sauber an der Plot-Oberkante ab
    const yOf = v => padT + plotH - (Math.max(0, v) / yMax) * plotH;

    const parts = [
      `<defs><clipPath id="${clipId}"><rect x="${padL}" y="${padT}" width="${plotW}" height="${plotH}"/></clipPath></defs>`
    ];

    for (const tick of opts.ticks) {
      const y = yOf(tick.val);
      parts.push(`<line x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}" stroke="#e6ebf1" stroke-width="1"/>`);
      parts.push(`<text x="${padL - 5}" y="${(y + 3.5).toFixed(1)}" text-anchor="end" font-size="10" fill="#64748b">${escHtml(tick.label)}</text>`);
    }

    for (let i = 0; i < n; i += 12) {
      const x = xOf(i);
      parts.push(`<line x1="${x.toFixed(1)}" y1="${padT}" x2="${x.toFixed(1)}" y2="${H - padB}" stroke="#f1f5f9" stroke-width="1"/>`);
      const lbl = (DATA.timesShort[i] || "").replace(", ", " ").slice(0, 8);
      parts.push(`<text x="${x.toFixed(1)}" y="${H - 7}" text-anchor="middle" font-size="9.5" fill="#64748b">${escHtml(lbl)}</text>`);
    }

    // Referenzlinie (nur wenn sie innerhalb der aktuellen Y-Skala liegt)
    if (opts.refVal !== undefined && opts.refVal <= yMax) {
      const ry = yOf(opts.refVal);
      const labelY = ry < padT + 12 ? ry + 11 : ry - 3;
      parts.push(`<line x1="${padL}" y1="${ry.toFixed(1)}" x2="${W - padR}" y2="${ry.toFixed(1)}" stroke="#d32f2f" stroke-width="1.2" stroke-dasharray="4,3"/>`);
      parts.push(`<text x="${W - padR - 3}" y="${labelY.toFixed(1)}" text-anchor="end" font-size="9.5" fill="#d32f2f">${escHtml(opts.refLabel)}</text>`);
    }

    const segments = [];
    let cur = [];
    for (let i = 0; i < n; i++) {
      const v = values[i];
      if (v === null || v === undefined) {
        if (cur.length) { segments.push(cur); cur = []; }
      } else {
        cur.push([xOf(i), yOf(v)]);
      }
    }
    if (cur.length) segments.push(cur);

    parts.push(`<g clip-path="url(#${clipId})">`);
    for (const seg of segments) {
      const linePts = seg.map(p => `${p[0].toFixed(1)},${p[1].toFixed(1)}`).join(" ");
      const areaPts = `${seg[0][0].toFixed(1)},${(padT + plotH).toFixed(1)} ${linePts} ${seg[seg.length - 1][0].toFixed(1)},${(padT + plotH).toFixed(1)}`;
      parts.push(`<polygon points="${areaPts}" fill="${opts.fill}" opacity="0.22"/>`);
      parts.push(`<polyline points="${linePts}" fill="none" stroke="${opts.stroke}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>`);
    }
    parts.push(`</g>`);

    if (!state.extrem && state.hourIdx >= 0 && state.hourIdx < n) {
      const cx = xOf(state.hourIdx);
      parts.push(`<line x1="${cx.toFixed(1)}" y1="${padT}" x2="${cx.toFixed(1)}" y2="${padT + plotH}" stroke="#0f172a" stroke-width="1.3" stroke-dasharray="2,2"/>`);
      const cv = values[state.hourIdx];
      if (cv !== null && cv !== undefined && cv <= yMax) {
        const cy = yOf(cv);
        parts.push(`<circle cx="${cx.toFixed(1)}" cy="${cy.toFixed(1)}" r="4" fill="${opts.stroke}" stroke="#fff" stroke-width="1.5"/>`);
      }
    }

    parts.push(`<rect x="${padL}" y="${padT}" width="${plotW}" height="${plotH}" fill="none" stroke="#cbd5e1" stroke-width="1"/>`);

    return `<svg class="time-chart" data-n="${n}" data-padl="${padL}" data-plotw="${plotW}" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">${parts.join("")}</svg>`;
  }

  function bindChartClick(container) {
    container.querySelectorAll("svg.time-chart").forEach(svg => {
      svg.addEventListener("click", ev => {
        const rect = svg.getBoundingClientRect();
        if (!rect.width) return;
        const padL = Number(svg.dataset.padl);
        const plotW = Number(svg.dataset.plotw);
        const n = Number(svg.dataset.n);
        if (n <= 1) return;
        const svgX = ((ev.clientX - rect.left) / rect.width) * 420;
        const frac = Math.max(0, Math.min(1, (svgX - padL) / plotW));
        const idx = Math.round(frac * (n - 1));
        stopPlay();
        state.extrem = false;
        btnExtrem.classList.remove("active");
        state.hourIdx = idx;
        slider.value = String(idx);
        renderLegend();
        renderMapAndStats();
        renderDetail();
      });
    });
  }

  function renderDetail() {
    const st = DATA.stations.find(s => s.id === state.selectedId);
    const nameEl = document.getElementById("detailName");
    const metaEl = document.getElementById("detailMeta");
    const bodyEl = document.getElementById("detailBody");

    if (!st) {
      nameEl.textContent = "Station auswählen";
      metaEl.textContent = "Klicke auf einen Punkt auf der Karte oder eine Zeile in der Tabelle.";
      bodyEl.innerHTML = `<div class="placeholder">Hier erscheinen die ${DATA.meta.hours}-Stunden-Verläufe für Sichtweite (<strong>VV</strong>) und Wahrscheinlichkeit unter 1000 m (<strong>VV10</strong>).</div>`;
      return;
    }

    nameEl.textContent = `${st.name} (${st.id})`;
    metaEl.textContent = `${st.state} · ${st.lat.toFixed(3)}° N, ${st.lon.toFixed(3)}° E${st.elev !== null ? ` · ${Math.round(st.elev)} m` : ""}`;

    const curVv = state.extrem ? st.minVv : st.vv[state.hourIdx];
    const curVv10 = state.extrem ? st.maxVv10 : st.vv10[state.hourIdx];
    const curLbl = state.extrem ? `${DATA.meta.hours}h-Extrem` : (DATA.timesShort[state.hourIdx] || "");

    const vvVals = st.vv.filter(v => v !== null && v !== undefined);
    const yMaxVv = resolveVvYMax(vvVals);
    const vvTicks = buildVvTicks(yMaxVv);
    const isCapped = state.vvYMaxMode !== "auto" && vvVals.some(v => v > yMaxVv);

    const vvSvg = buildSvgLineChart(st.vv, {
      clipId: "clip-vv",
      yMax: yMaxVv,
      ticks: vvTicks,
      refVal: 1000,
      refLabel: "1000 m",
      stroke: "#0284c7",
      fill: "#38bdf8",
    });

    const vv10Svg = buildSvgLineChart(st.vv10, {
      clipId: "clip-vv10",
      yMax: 100,
      ticks: [
        { val: 0, label: "0 %" },
        { val: 25, label: "25 %" },
        { val: 50, label: "50 %" },
        { val: 75, label: "75 %" },
        { val: 100, label: "100 %" },
      ],
      refVal: 30,
      refLabel: "30 %",
      stroke: "#c2410c",
      fill: "#fb923c",
    });

    const customInputHtml = state.vvYMaxMode === "custom"
      ? `<input id="vvYLimitCustom" type="number" min="200" max="60000" step="200" value="${state.vvYMaxCustom}" title="Eigene Y-Obergrenze in Metern" /><span>m</span>`
      : "";

    const capNoteHtml = isCapped
      ? `<span class="cap-note">↑ Werte &gt; ${fmtAxisVv(yMaxVv)} gekappt</span>`
      : "";

    bodyEl.innerHTML =
      `<div class="kpi-grid">` +
        `<div class="kpi"><div class="lbl">Sichtweite VV (${escHtml(curLbl)})</div><div class="val">${fmtVv(curVv)}</div></div>` +
        `<div class="kpi"><div class="lbl">Wahrsch. &lt; 1000 m (${escHtml(curLbl)})</div><div class="val">${fmtPct(curVv10)}</div></div>` +
        `<div class="kpi"><div class="lbl">Min VV / Std. &lt; 1000 m</div><div class="val">${fmtVv(st.minVv)} <span style="font-size:0.8rem;color:var(--muted);font-weight:500;">(${st.hLow} h)</span></div></div>` +
        `<div class="kpi"><div class="lbl">Max VV10 / Std. ≥ 30 %</div><div class="val">${fmtPct(st.maxVv10)} <span style="font-size:0.8rem;color:var(--muted);font-weight:500;">(${st.hP30} h)</span></div></div>` +
      `</div>` +
      `<div class="chart-box">` +
        `<div class="chart-title">` +
          `<span>Sichtweite VV · Min: ${fmtVv(st.minVv)} ${capNoteHtml}</span>` +
          `<span class="chart-controls">` +
            `<label for="vvYLimitSelect">Y-Grenze:</label>` +
            `<select id="vvYLimitSelect">` +
              `<option value="auto"${state.vvYMaxMode === "auto" ? " selected" : ""}>Auto</option>` +
              `<option value="1000"${state.vvYMaxMode === "1000" ? " selected" : ""}>1 km</option>` +
              `<option value="2000"${state.vvYMaxMode === "2000" ? " selected" : ""}>2 km</option>` +
              `<option value="5000"${state.vvYMaxMode === "5000" ? " selected" : ""}>5 km</option>` +
              `<option value="10000"${state.vvYMaxMode === "10000" ? " selected" : ""}>10 km</option>` +
              `<option value="custom"${state.vvYMaxMode === "custom" ? " selected" : ""}>Eigene (m)…</option>` +
            `</select>` +
            customInputHtml +
          `</span>` +
        `</div>` +
        vvSvg +
      `</div>` +
      `<div class="chart-box">` +
        `<div class="chart-title"><span>Wahrscheinlichkeit VV &lt; 1000 m (VV10 in %)</span><span>Max: ${fmtPct(st.maxVv10)}</span></div>` +
        vv10Svg +
      `</div>`;

    const sel = document.getElementById("vvYLimitSelect");
    if (sel) {
      sel.addEventListener("change", () => {
        state.vvYMaxMode = sel.value;
        renderDetail();
        if (sel.value === "custom") {
          const inp = document.getElementById("vvYLimitCustom");
          if (inp) { inp.focus(); inp.select(); }
        }
      });
    }
    const customInp = document.getElementById("vvYLimitCustom");
    if (customInp) {
      customInp.addEventListener("change", () => {
        const val = Number(customInp.value);
        if (Number.isFinite(val)) {
          state.vvYMaxCustom = Math.max(200, Math.min(60000, Math.round(val)));
        }
        renderDetail();
      });
      customInp.addEventListener("keydown", ev => {
        if (ev.key === "Enter") customInp.blur();
      });
    }
    bindChartClick(bodyEl);
  }

  function selectStation(id, pan) {
    state.selectedId = id;
    const st = DATA.stations.find(s => s.id === id);
    if (st && pan) {
      map.panTo([st.lat, st.lon], { animate: true });
    }
    renderMapAndStats();
    renderDetail();
  }

  function stopPlay() {
    if (state.playTimer) {
      clearInterval(state.playTimer);
      state.playTimer = null;
    }
    state.playing = false;
    document.getElementById("btnPlay").textContent = "▶ Play";
  }

  // Live-Aktualisierung über lokalen Server
  btnRefresh.addEventListener("click", async () => {
    if (state.refreshing) return;

    if (!state.serverAvailable) {
      showBanner(
        `<strong>Direktabruf im Browser blockiert (DWD-CORS):</strong> Beim Öffnen als <code>file://</code> verbietet der Browser direkte Abrufe von <code>opendata.dwd.de</code>. ` +
        `Für den Live-Reload direkt auf der Website bitte <code>Sichtweiten_Karte_starten.command</code> doppelklicken oder im Terminal <code>python3 update_mosmix_visibility.py --serve</code> ausführen.`,
        "warn"
      );
      return;
    }

    stopPlay();
    state.refreshing = true;
    btnRefresh.disabled = true;
    btnRefresh.textContent = `⏳ Lade ${DATA.stations.length} Stationen…`;
    showBanner(`Lade aktuelle MOSMIX_L-Daten für alle ${DATA.stations.length} Stationen vom DWD (ca. 20 Sekunden)…`);

    try {
      const resp = await fetch("/api/refresh", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
      });
      const res = await resp.json();
      if (!resp.ok || !res.ok) {
        throw new Error(res.error || `HTTP ${resp.status}`);
      }
      DATA = res.payload;
      if (!DATA.stations.some(s => s.id === state.selectedId) && DATA.stations.length) {
        state.selectedId = DATA.stations[0].id;
      }
      updateMetaUI();
      renderLegend();
      renderMapAndStats();
      renderDetail();

      const errHint = res.errors && res.errors.length
        ? ` · ${res.errors.length} Fehler`
        : "";
      showBanner(
        `✅ Aktualisiert in <strong>${String(res.elapsed_s).replace(".", ",")} s</strong> · ` +
        `${res.ok_count}/${res.total_count} Stationen${errHint} · MOSMIX_L Lauf: <strong>${escHtml(DATA.meta.issueLocal)}</strong> ` +
        `(CSVs &amp; HTML ebenfalls aktualisiert).`,
        "ok"
      );
    } catch (err) {
      showBanner(`❌ Aktualisierung fehlgeschlagen: ${escHtml(err.message || String(err))}`, "err");
    } finally {
      state.refreshing = false;
      btnRefresh.disabled = false;
      btnRefresh.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12a9 9 0 0 0-9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/><path d="M3 12a9 9 0 0 0 9 9 9.75 9.75 0 0 0 6.74-2.74L21 16"/><path d="M16 16h5v5"/></svg> Neueste Daten laden';
    }
  });

  // Weitere Events
  document.getElementById("modeVV").addEventListener("click", () => {
    state.mode = "vv";
    document.getElementById("modeVV").classList.add("active");
    document.getElementById("modeVV10").classList.remove("active");
    renderLegend();
    renderMapAndStats();
  });
  document.getElementById("modeVV10").addEventListener("click", () => {
    state.mode = "vv10";
    document.getElementById("modeVV10").classList.add("active");
    document.getElementById("modeVV").classList.remove("active");
    renderLegend();
    renderMapAndStats();
  });

  slider.addEventListener("input", () => {
    state.extrem = false;
    btnExtrem.classList.remove("active");
    state.hourIdx = Number(slider.value);
    renderLegend();
    renderMapAndStats();
    renderDetail();
  });

  document.getElementById("btnPrev").addEventListener("click", () => stepHour(-1));
  document.getElementById("btnNext").addEventListener("click", () => stepHour(1));
  document.getElementById("btnPlay").addEventListener("click", () => {
    if (state.playing) {
      stopPlay();
      return;
    }
    state.extrem = false;
    btnExtrem.classList.remove("active");
    state.playing = true;
    document.getElementById("btnPlay").textContent = "⏸ Pause";
    if (!document.hidden) {
      state.playTimer = setInterval(() => {
        state.hourIdx = (state.hourIdx + 1) % DATA.meta.hours;
        slider.value = String(state.hourIdx);
        renderMapAndStats();
        renderDetail();
      }, 450);
    }
  });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      if (state.playTimer) {
        clearInterval(state.playTimer);
        state.playTimer = null;
      }
    } else if (state.playing && !state.playTimer) {
      state.playTimer = setInterval(() => {
        state.hourIdx = (state.hourIdx + 1) % DATA.meta.hours;
        slider.value = String(state.hourIdx);
        renderMapAndStats();
        renderDetail();
      }, 450);
    }
  });

  btnExtrem.addEventListener("click", () => {
    stopPlay();
    state.extrem = !state.extrem;
    btnExtrem.classList.toggle("active", state.extrem);
    renderLegend();
    renderMapAndStats();
    renderDetail();
  });

  document.querySelectorAll(".state-cb").forEach(cb => {
    cb.addEventListener("change", () => {
      if (cb.checked) state.states.add(cb.value);
      else state.states.delete(cb.value);
      renderMapAndStats();
    });
  });

  document.getElementById("cbCritical").addEventListener("change", e => {
    state.criticalOnly = e.target.checked;
    renderMapAndStats();
  });

  document.getElementById("searchInput").addEventListener("input", e => {
    state.search = e.target.value;
    renderMapAndStats();
  });

  document.querySelectorAll("#stationTable thead th").forEach(th => {
    th.addEventListener("click", () => {
      const key = th.dataset.key;
      if (state.sortKey === key) state.sortAsc = !state.sortAsc;
      else {
        state.sortKey = key;
        state.sortAsc = key === "name" || key === "id" || key === "state" || key === "curVv" || key === "minVv";
      }
      renderMapAndStats();
    });
  });

  // Gespeicherte UI-Steuerelemente synchronisieren
  document.getElementById("modeVV").classList.toggle("active", state.mode === "vv");
  document.getElementById("modeVV10").classList.toggle("active", state.mode === "vv10");
  btnExtrem.classList.toggle("active", state.extrem);
  document.querySelectorAll(".state-cb").forEach(cb => { cb.checked = state.states.has(cb.value); });
  document.getElementById("cbCritical").checked = state.criticalOnly;
  document.getElementById("searchInput").value = state.search;

  // Initiale Station: gespeicherte Station behalten, sonst höchste VV10 oder niedrigste VV
  if (DATA.stations.length) {
    if (!state.selectedId || !DATA.stations.some(s => s.id === state.selectedId)) {
      const first = [...DATA.stations].sort((a, b) =>
        ((b.maxVv10 ?? -1) - (a.maxVv10 ?? -1)) || ((a.minVv ?? 1e9) - (b.minVv ?? 1e9))
      )[0];
      state.selectedId = first.id;
    }
  }

  updateMetaUI();
  renderLegend();
  renderMapAndStats();
  renderDetail();
  checkServerAvailability();

  const navLinks = document.querySelector(".nav-links");
  if (navLinks) {
    navLinks.addEventListener("click", ev => {
      const a = ev.target && ev.target.closest ? ev.target.closest("a[href]") : null;
      if (!a) return;
      const href = a.getAttribute("href") || "";
      if (href === "/mosmix" || href.startsWith("#")) return;
      if (!state.serverAvailable && location.protocol === "file:") {
        ev.preventDefault();
        showBanner(
          `<strong>Modellansichten erfordern den lokalen Server:</strong> Bitte <code>Sichtweiten_Karte_starten.command</code> doppelklicken (oder <code>/opt/miniconda3/bin/python3 wetter_portal_server.py</code> starten), um zwischen den Modellen umzuschalten.`,
          "warn"
        );
      }
    });
  }
})();
</script>
</body>
</html>
"""


def main(argv: Optional[Sequence[str]] = None) -> int:
    script_dir = pathlib.Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(
        description="Lädt DWD MOSMIX_L Sichtweiten-Vorhersagen (VV & VV10) für ST, SN und TH."
    )
    parser.add_argument(
        "--hours",
        type=int,
        default=72,
        help="Anzahl stündlicher Vorhersageschritte ab aktueller voller UTC-Stunde (Standard: 72).",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=12,
        help="Anzahl paralleler Download-Threads (Standard: 12).",
    )
    parser.add_argument(
        "--refresh-stations",
        action="store_true",
        help="Lädt Bundesländergrenzen und MOSMIX-Stationskatalog neu herunter.",
    )
    parser.add_argument(
        "--output-dir",
        type=pathlib.Path,
        default=script_dir / "output",
        help="Ausgabeverzeichnis für CSV- und HTML-Dateien (Standard: ./output).",
    )
    parser.add_argument(
        "--serve",
        action="store_true",
        help="Startet einen lokalen Mini-Webserver für Live-Daten-Reload direkt auf der Website.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8765,
        help="Port für --serve (Standard: 8765).",
    )
    parser.add_argument(
        "--no-open",
        action="store_true",
        help="Öffnet den Browser bei --serve nicht automatisch.",
    )
    args = parser.parse_args(argv)
    output_dir = args.output_dir.resolve()

    if args.serve:
        return run_server(
            script_dir=script_dir,
            output_dir=output_dir,
            hours=args.hours,
            workers=args.workers,
            port=args.port,
            no_open=args.no_open,
        )

    try:
        run_update(
            script_dir=script_dir,
            output_dir=output_dir,
            hours=args.hours,
            workers=args.workers,
            refresh_stations=args.refresh_stations,
        )
    except Exception as exc:
        print(f"FEHLER: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
