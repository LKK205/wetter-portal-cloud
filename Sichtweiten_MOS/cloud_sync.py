#!/usr/bin/env python3
"""
Lokaler 1-Wege Cloud-Sync (Google Drive -> Mac cache/) über rclone.

Strikter 1-Wege-Copy: lädt nur neue/fehlende Cache-Dateien aus Google Drive herunter
und löscht NIEMALS etwas auf Google Drive. Unterstützt Live-Fortschritt (MB/s, %),
sofortigen Abbruch, Manifest-Vorschau und optionalen Auto-Sync beim Portal-Start.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import socket
import subprocess
import tarfile
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

ALL_MODELS = ("icon_eu", "aicon", "icon_d2", "aifs")
DEFAULT_CONFIG: Dict[str, Any] = {
    "remote": "gdrive:ForecastCache",
    "auto_sync_on_start": False,
    "max_runs_per_model": 2,
    "models": list(ALL_MODELS),
    "model_order": list(ALL_MODELS),
}


def _normalize_model_order(raw_list: Any) -> List[str]:
    ordered: List[str] = []
    if isinstance(raw_list, list):
        for m in raw_list:
            ms = str(m)
            if ms in ALL_MODELS and ms not in ordered:
                ordered.append(ms)
    for m in ALL_MODELS:
        if m not in ordered:
            ordered.append(m)
    return ordered

MANIFEST_TTL_S = 300.0
MANIFEST_NOT_FOUND_TTL_S = 60.0
REMOTES_TTL_S = 300.0
LAN_IP_TTL_S = 60.0
_LAN_IP_LOCK = threading.Lock()
_LAN_IP_CACHE: Optional[Tuple[float, Optional[str]]] = None

_PCT_RE = re.compile(r"(\d{1,3})%")
_SPEED_RE = re.compile(r"([0-9.,]+\s*[kKMGT]?i?B/s)")
_XFER_RE = re.compile(r"([0-9.,]+\s*[kKMGT]?i?B\s*/\s*[0-9.,]+\s*[kKMGT]?i?B)")


def _safe_extract_tar(tar_path: pathlib.Path, dest_dir: pathlib.Path) -> int:
    """Entpackt reguläre Cache-Dateien sicher (ohne Pfad-Traversal) in dest_dir."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    extracted = 0
    with tarfile.open(tar_path, "r") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            safe_name = pathlib.Path(member.name).name
            if not safe_name or safe_name in (".", "..") or safe_name.startswith("."):
                continue
            src = tf.extractfile(member)
            if src is None:
                continue
            target = dest_dir / safe_name
            tmp = dest_dir / f"{safe_name}.tmp.part"
            try:
                with open(tmp, "wb") as out_f:
                    shutil.copyfileobj(src, out_f, length=1024 * 1024)
                os.replace(tmp, target)
                extracted += 1
            finally:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass
    return extracted


def find_rclone_binary() -> Optional[str]:
    for cand in (
        shutil.which("rclone"),
        "/opt/homebrew/bin/rclone",
        "/usr/local/bin/rclone",
        "/opt/miniconda3/bin/rclone",
        "/usr/bin/rclone",
    ):
        if cand and pathlib.Path(cand).is_file():
            return cand
    return None


def detect_lan_ip() -> Optional[str]:
    """Ermittelt die lokale WLAN-/LAN-IP des Macs (für Tablet/Handy-Zugriff im Heimnetz)."""
    global _LAN_IP_CACHE
    now = time.time()
    with _LAN_IP_LOCK:
        if _LAN_IP_CACHE is not None and (now - _LAN_IP_CACHE[0]) < LAN_IP_TTL_S:
            return _LAN_IP_CACHE[1]

    ip_result: Optional[str] = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("8.8.8.8", 80))
            ip = sock.getsockname()[0]
            if ip and not ip.startswith("127."):
                ip_result = ip
        finally:
            sock.close()
    except Exception:
        pass
    if ip_result is None:
        try:
            host_ip = socket.gethostbyname(socket.gethostname())
            if host_ip and not host_ip.startswith("127."):
                ip_result = host_ip
        except Exception:
            pass

    with _LAN_IP_LOCK:
        _LAN_IP_CACHE = (time.time(), ip_result)
    return ip_result


class CloudSyncManager:
    def __init__(
        self,
        base_dir: pathlib.Path,
        on_sync_complete: Optional[Callable[[], None]] = None,
    ) -> None:
        self.base_dir = base_dir.resolve()
        self.cache_dir = self.base_dir / "cache"
        self.config_path = self.base_dir / "data" / "cloud_sync_config.json"
        self.on_sync_complete = on_sync_complete

        self._cfg_lock = threading.Lock()
        self._sync_lock = threading.Lock()
        self._manifest_lock = threading.Lock()
        self._manifest_cache: Optional[Tuple[float, str, Optional[Dict[str, Any]]]] = None
        self._remotes_cache: Optional[Tuple[float, List[str]]] = None
        self._last_manifest_error: str = ""
        self._cancel_event = threading.Event()
        self._active_proc: Optional[subprocess.Popen[str]] = None
        self._proc_lock = threading.Lock()

        self.status: Dict[str, Any] = {
            "running": False,
            "cancelled": False,
            "finished_ok": False,
            "stage": "",
            "detail": "",
            "pct": 0,
            "done_runs": 0,
            "total_runs": 0,
            "speed": "",
            "transferred": "",
            "elapsed_s": 0.0,
            "results": [],
            "error": "",
        }

    # ---------------- Konfiguration ----------------

    def load_config(self) -> Dict[str, Any]:
        with self._cfg_lock:
            cfg = dict(DEFAULT_CONFIG)
            cfg["models"] = list(ALL_MODELS)
            cfg["model_order"] = list(ALL_MODELS)
            if self.config_path.exists():
                try:
                    raw = json.loads(self.config_path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        if isinstance(raw.get("remote"), str) and raw["remote"].strip():
                            cfg["remote"] = raw["remote"].strip()
                        cfg["auto_sync_on_start"] = bool(raw.get("auto_sync_on_start", False))
                        try:
                            cfg["max_runs_per_model"] = max(1, min(6, int(raw.get("max_runs_per_model", 2))))
                        except Exception:
                            cfg["max_runs_per_model"] = 2
                        if isinstance(raw.get("model_order"), list):
                            model_order = _normalize_model_order(raw["model_order"])
                        elif isinstance(raw.get("models"), list):
                            model_order = _normalize_model_order(raw["models"])
                        else:
                            model_order = list(ALL_MODELS)
                        cfg["model_order"] = model_order
                        if isinstance(raw.get("models"), list):
                            valid_m = set(str(m) for m in raw["models"] if str(m) in ALL_MODELS)
                            ordered_m = [m for m in model_order if m in valid_m]
                            cfg["models"] = ordered_m if ordered_m else list(model_order)
                        else:
                            cfg["models"] = list(model_order)
                except Exception:
                    pass
            return cfg

    def save_config(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        cfg = self.load_config()
        prev_remote = cfg["remote"]
        if isinstance(updates.get("remote"), str):
            val = updates["remote"].strip()
            if val and ":" in val and ".." not in val:
                cfg["remote"] = val
        if "auto_sync_on_start" in updates:
            cfg["auto_sync_on_start"] = bool(updates["auto_sync_on_start"])
        if "max_runs_per_model" in updates:
            try:
                cfg["max_runs_per_model"] = max(1, min(6, int(updates["max_runs_per_model"])))
            except Exception:
                pass
        has_order = isinstance(updates.get("model_order"), list)
        has_models = isinstance(updates.get("models"), list)
        if has_order:
            cfg["model_order"] = _normalize_model_order(updates["model_order"])
        if has_models:
            valid_m = list(dict.fromkeys(str(m) for m in updates["models"] if str(m) in ALL_MODELS))
            if valid_m:
                if not has_order:
                    cfg["model_order"] = _normalize_model_order(valid_m)
                cfg["models"] = [m for m in cfg["model_order"] if m in valid_m]
        elif has_order:
            existing_set = set(cfg["models"])
            ordered_m = [m for m in cfg["model_order"] if m in existing_set]
            cfg["models"] = ordered_m if ordered_m else list(cfg["model_order"])

        with self._cfg_lock:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.config_path.with_suffix(".tmp.json")
            tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.config_path)
        if cfg["remote"] != prev_remote:
            with self._manifest_lock:
                self._manifest_cache = None
                self._remotes_cache = None
        return cfg

    # ---------------- Umgebung & Remote-Manifest ----------------

    def _remote_name(self, remote_path: str) -> str:
        return remote_path.split(":", 1)[0].strip() if ":" in remote_path else ""

    def list_rclone_remotes(self, force: bool = False) -> List[str]:
        rclone_bin = find_rclone_binary()
        if not rclone_bin:
            return []
        with self._manifest_lock:
            if (
                not force
                and self._remotes_cache is not None
                and (time.time() - self._remotes_cache[0]) < REMOTES_TTL_S
            ):
                return list(self._remotes_cache[1])
        try:
            proc = subprocess.run(
                [rclone_bin, "listremotes"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if proc.returncode != 0:
                return []
            remotes = [line.strip().rstrip(":") for line in proc.stdout.splitlines() if line.strip()]
            with self._manifest_lock:
                self._remotes_cache = (time.time(), remotes)
            return remotes
        except Exception:
            return []

    def fetch_remote_manifest(self, force: bool = False) -> Optional[Dict[str, Any]]:
        cfg = self.load_config()
        remote = cfg["remote"].rstrip("/")
        rclone_bin = find_rclone_binary()
        if not rclone_bin:
            return None
        with self._manifest_lock:
            if (
                not force
                and self._manifest_cache is not None
                and self._manifest_cache[1] == remote
            ):
                ttl = MANIFEST_TTL_S if self._manifest_cache[2] is not None else MANIFEST_NOT_FOUND_TTL_S
                if (time.time() - self._manifest_cache[0]) < ttl:
                    return self._manifest_cache[2]
        attempts = 2 if force else 1
        last_err = ""
        for attempt in range(attempts):
            try:
                proc = subprocess.run(
                    [rclone_bin, "cat", f"{remote}/manifest.json"],
                    capture_output=True,
                    text=True,
                    timeout=12,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    data = json.loads(proc.stdout)
                    if isinstance(data, dict):
                        with self._manifest_lock:
                            self._manifest_cache = (time.time(), remote, data)
                            self._last_manifest_error = ""
                        return data
                err_txt = (proc.stderr or "").strip()
                if proc.returncode == 3 or "object not found" in err_txt.lower() or "directory not found" in err_txt.lower():
                    with self._manifest_lock:
                        self._manifest_cache = (time.time(), remote, None)
                        self._last_manifest_error = ""
                    return None
                last_err = err_txt.splitlines()[-1] if err_txt else f"Exit {proc.returncode}"
            except subprocess.TimeoutExpired:
                last_err = "Timeout beim Abruf von Google Drive (12 s)"
            except Exception as exc:
                last_err = str(exc)
            if attempt + 1 < attempts:
                time.sleep(0.8)

        with self._manifest_lock:
            self._last_manifest_error = last_err
        if last_err:
            print(f"[Cloud-Sync] Manifest-Abruf fehlgeschlagen: {last_err}", flush=True)
        return None

    def get_info(
        self,
        include_manifest: bool = True,
        force_manifest: bool = False,
        cached_only: bool = False,
    ) -> Dict[str, Any]:
        cfg = self.load_config()
        remote = cfg["remote"].rstrip("/")
        rclone_bin = find_rclone_binary()
        remotes = self.list_rclone_remotes(force=force_manifest) if rclone_bin else []
        rname = self._remote_name(cfg["remote"])
        configured = bool(rclone_bin and rname and rname in remotes)
        manifest: Optional[Dict[str, Any]] = None
        manifest_stale = False
        if configured and include_manifest:
            if cached_only and not force_manifest:
                with self._manifest_lock:
                    if self._manifest_cache is not None and self._manifest_cache[1] == remote:
                        manifest = self._manifest_cache[2]
                        ttl = MANIFEST_TTL_S if manifest is not None else MANIFEST_NOT_FOUND_TTL_S
                        manifest_stale = (time.time() - self._manifest_cache[0]) >= ttl
                    else:
                        manifest = None
                        manifest_stale = True
            else:
                manifest = self.fetch_remote_manifest(force=force_manifest)
                manifest_stale = False
        return {
            "rclone_installed": bool(rclone_bin),
            "rclone_path": rclone_bin or "",
            "remotes": remotes,
            "configured": configured,
            "config": cfg,
            "manifest": manifest,
            "manifest_stale": manifest_stale,
            "manifest_error": self._last_manifest_error if (configured and manifest is None and not manifest_stale) else "",
            "status": dict(self.status),
        }

    # ---------------- 1-Wege Cloud -> Mac Sync ----------------

    def start_sync(
        self,
        models: Optional[Sequence[str]] = None,
        max_runs_per_model: Optional[int] = None,
        remote_override: Optional[str] = None,
    ) -> Dict[str, Any]:
        cfg = self.load_config()
        remote = (remote_override or cfg["remote"]).strip().rstrip("/")
        rclone_bin = find_rclone_binary()
        if not rclone_bin:
            return {
                "ok": False,
                "error": "rclone ist auf diesem Mac noch nicht installiert (siehe Sichtweiten_MOS/CLOUD_SETUP.md).",
            }
        rname = self._remote_name(remote)
        remotes = self.list_rclone_remotes()
        if not rname or rname not in remotes:
            return {
                "ok": False,
                "error": f"rclone-Remote '{rname or remote}' ist noch nicht eingerichtet (rclone config).",
            }

        req_models = list(dict.fromkeys(str(m) for m in (models or cfg["models"]) if str(m) in ALL_MODELS))
        if not req_models:
            req_models = list(cfg["model_order"])
        max_runs = max(1, min(6, int(max_runs_per_model if max_runs_per_model is not None else cfg["max_runs_per_model"])))

        if not self._sync_lock.acquire(blocking=False):
            return {
                "ok": False,
                "error": "Es läuft bereits ein Cloud-Sync.",
                "status": dict(self.status),
            }

        self._cancel_event.clear()
        self.status = {
            "running": True,
            "cancelled": False,
            "finished_ok": False,
            "stage": "Lese Cloud-Manifest…",
            "detail": f"Prüfe verfügbare Läufe auf {remote}…",
            "pct": 0,
            "done_runs": 0,
            "total_runs": 0,
            "speed": "",
            "transferred": "",
            "elapsed_s": 0.0,
            "results": [],
            "error": "",
        }

        def _worker() -> None:
            t0 = time.time()
            results: List[str] = []
            try:
                manifest = self.fetch_remote_manifest(force=True)
                # (model, slug, size_mb, fmt, updated_utc)
                tasks: List[Tuple[str, str, float, str, str]] = []
                if manifest and isinstance(manifest.get("models"), dict):
                    for m in req_models:
                        entries = manifest["models"].get(m) or []
                        entries = sorted(
                            [e for e in entries if isinstance(e, dict) and e.get("slug")],
                            key=lambda e: str(e.get("slug") or ""),
                            reverse=True,
                        )
                        for e in entries[:max_runs]:
                            fmt = "tar" if e.get("format") == "tar" else "dir"
                            tasks.append((
                                m,
                                str(e["slug"]),
                                float(e.get("size_mb") or 0.0),
                                fmt,
                                str(e.get("updated_utc") or ""),
                            ))
                else:
                    # Fallback ohne manifest.json: .tar-Archive oder Verzeichnisse via rclone lsf
                    for m in req_models:
                        proc = subprocess.run(
                            [rclone_bin, "lsf", f"{remote}/cache/{m}"],
                            capture_output=True,
                            text=True,
                            timeout=20,
                        )
                        if proc.returncode == 0:
                            found: Dict[str, str] = {}
                            for raw_entry in proc.stdout.splitlines():
                                item = raw_entry.strip()
                                if item.endswith(".tar"):
                                    found[item[:-4]] = "tar"
                                elif item.endswith("/"):
                                    slug_d = item.rstrip("/")
                                    found.setdefault(slug_d, "dir")
                            for slug in sorted(found.keys(), reverse=True)[:max_runs]:
                                tasks.append((m, slug, 0.0, found[slug], ""))

                if not tasks:
                    self.status.update(
                        {
                            "finished_ok": True,
                            "stage": "Keine Cloud-Läufe gefunden",
                            "detail": f"Auf {remote} liegen noch keine fertigen Modellläufe.",
                            "pct": 100,
                            "results": [],
                        }
                    )
                    return

                self.status["total_runs"] = len(tasks)
                for idx, (model, slug, size_mb, fmt, updated_utc) in enumerate(tasks, start=1):
                    if self._cancel_event.is_set():
                        break
                    local_target = self.cache_dir / model / slug
                    local_target.mkdir(parents=True, exist_ok=True)
                    size_hint = f" (~{size_mb:.0f} MB)" if size_mb > 0 else ""

                    # Schneller Skip, wenn exakt dieses .tar-Archiv bereits lokal entpackt vorliegt
                    marker_path = local_target / ".cloud_synced.json"
                    if fmt == "tar" and marker_path.exists():
                        try:
                            mk = json.loads(marker_path.read_text(encoding="utf-8"))
                            if mk.get("slug") == slug:
                                mk_upd = str(mk.get("updated_utc") or "")
                                mk_size = float(mk.get("size_mb") or 0.0)
                                size_changed = bool(size_mb > 0 and mk_size > 0 and abs(size_mb - mk_size) > 5.0)
                                # Skip bei identischem Zeitstempel ODER wenn einer von beiden leer war (lsf-Fallback) und Größe passt
                                if not size_changed and (
                                    (updated_utc and mk_upd == updated_utc)
                                    or not updated_utc
                                    or not mk_upd
                                ):
                                    if updated_utc and not mk_upd:
                                        marker_path.write_text(
                                            json.dumps({"slug": slug, "updated_utc": updated_utc, "size_mb": size_mb}),
                                            encoding="utf-8",
                                        )
                                    results.append(f"{model.upper()} {slug} (aktuell)")
                                    self.status["done_runs"] = idx
                                    self.status["pct"] = int((idx / len(tasks)) * 100)
                                    continue
                        except Exception:
                            pass

                    self.status.update(
                        {
                            "stage": f"Cloud-Sync: {model.upper()} {slug}{size_hint}",
                            "detail": f"Lauf {idx}/{len(tasks)} wird geladen…",
                            "done_runs": idx - 1,
                            "pct": int(((idx - 1) / len(tasks)) * 100),
                            "elapsed_s": round(time.time() - t0, 1),
                        }
                    )

                    tmp_tar: Optional[pathlib.Path] = None
                    if fmt == "tar":
                        tmp_tar = local_target.parent / f"{slug}.dl.tmp.tar"
                        remote_src = f"{remote}/cache/{model}/{slug}.tar"
                        cmd = [
                            rclone_bin,
                            "copyto",
                            remote_src,
                            str(tmp_tar),
                            "--stats", "1s",
                            "--stats-one-line",
                            "--stats-log-level", "NOTICE",
                        ]
                    else:
                        remote_src = f"{remote}/cache/{model}/{slug}"
                        cmd = [
                            rclone_bin,
                            "copy",
                            remote_src,
                            str(local_target),
                            "--transfers", "16",
                            "--checkers", "16",
                            "--fast-list",
                            "--stats", "1s",
                            "--stats-one-line",
                            "--stats-log-level", "NOTICE",
                            "--exclude", "*.tmp.*",
                        ]
                    proc = subprocess.Popen(
                        cmd,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        bufsize=1,
                    )
                    with self._proc_lock:
                        self._active_proc = proc

                    last_err_line = ""
                    try:
                        assert proc.stdout is not None
                        for raw_line in proc.stdout:
                            line = raw_line.strip()
                            if self._cancel_event.is_set():
                                proc.terminate()
                                break
                            if not line:
                                continue
                            if "ERROR" in line or "Failed" in line:
                                last_err_line = line
                            m_pct = _PCT_RE.search(line)
                            m_spd = _SPEED_RE.search(line)
                            m_xfr = _XFER_RE.search(line)
                            sub_pct = int(m_pct.group(1)) if m_pct else 0
                            overall_pct = min(
                                99,
                                int(((idx - 1) + (sub_pct / 100.0)) / len(tasks) * 100),
                            )
                            self.status.update(
                                {
                                    "pct": overall_pct,
                                    "speed": m_spd.group(1) if m_spd else self.status.get("speed", ""),
                                    "transferred": m_xfr.group(1) if m_xfr else self.status.get("transferred", ""),
                                    "detail": line[-140:],
                                    "elapsed_s": round(time.time() - t0, 1),
                                }
                            )
                        rc = proc.wait(timeout=30)
                    finally:
                        with self._proc_lock:
                            self._active_proc = None

                    if self._cancel_event.is_set():
                        if tmp_tar is not None and tmp_tar.exists():
                            try:
                                tmp_tar.unlink()
                            except OSError:
                                pass
                        break
                    if rc != 0:
                        if tmp_tar is not None and tmp_tar.exists():
                            try:
                                tmp_tar.unlink()
                            except OSError:
                                pass
                        # Exit 3 = Quelle auf Drive nicht (mehr) vorhanden (z. B. veralteter Manifest-Eintrag) -> sauber überspringen
                        if rc == 3 or "not found" in last_err_line.lower():
                            results.append(f"{model.upper()} {slug} (übersprungen: nicht auf Drive)")
                            self.status["done_runs"] = idx
                            continue
                        raise RuntimeError(
                            f"rclone fehlgeschlagen ({model}/{slug}, Exit {rc}): {last_err_line}"
                        )

                    if fmt == "tar" and tmp_tar is not None:
                        try:
                            self.status["detail"] = f"Entpacke {model.upper()} {slug}…"
                            _safe_extract_tar(tmp_tar, local_target)
                            marker_path.write_text(
                                json.dumps({"slug": slug, "updated_utc": updated_utc, "size_mb": size_mb}),
                                encoding="utf-8",
                            )
                        finally:
                            try:
                                if tmp_tar.exists():
                                    tmp_tar.unlink()
                            except OSError:
                                pass

                    results.append(f"{model.upper()} {slug}")
                    self.status["done_runs"] = idx

                if self.on_sync_complete is not None:
                    try:
                        self.on_sync_complete()
                    except Exception:
                        pass

                self.status["results"] = results
                if self._cancel_event.is_set():
                    self.status["cancelled"] = True
                    self.status["stage"] = "Abgebrochen"
                    self.status["detail"] = "Cloud-Sync wurde abgebrochen."
                else:
                    self.status["finished_ok"] = True
                    self.status["pct"] = 100
                    self.status["stage"] = "Cloud-Sync fertig"
                    self.status["detail"] = " · ".join(results) if results else "Alles aktuell."
            except Exception as exc:
                self.status["error"] = str(exc)
                self.status["stage"] = "Fehler beim Cloud-Sync"
                self.status["detail"] = str(exc)
                self.status["results"] = results
            finally:
                self.status["elapsed_s"] = round(time.time() - t0, 1)
                self.status["running"] = False
                self._sync_lock.release()

        threading.Thread(target=_worker, daemon=True).start()
        return {"ok": True, "status": dict(self.status)}

    def cancel_sync(self) -> Dict[str, Any]:
        self._cancel_event.set()
        with self._proc_lock:
            proc = self._active_proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
        return {"ok": True, "status": dict(self.status)}
