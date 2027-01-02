#!/usr/bin/env python3
"""
Lokaler 1-Wege Cloud-Sync (Google Drive -> Mac cache/) über rclone.

Strikter 1-Wege-Copy: lädt nur neue/fehlende Cache-Dateien aus Google Drive herunter
und löscht NIEMALS etwas auf Google Drive. Unterstützt Live-Fortschritt (MB/s, %),
sofortigen Abbruch, Manifest-Vorschau und optionalen Auto-Sync beim Portal-Start.
"""

from __future__ import annotations

import concurrent.futures
import datetime as dt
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

ALL_MODELS = ("icon_eu", "aicon", "icon_d2", "aifs", "ifs")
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
GH_WORKFLOW_FILE = "forecast_cloud_cache.yml"
GH_WORKFLOW_REF = "main"
GH_STATUS_TTL_S = 15.0
_LAN_IP_LOCK = threading.Lock()
_LAN_IP_CACHE: Optional[Tuple[float, Optional[str]]] = None

_PCT_RE = re.compile(r"(\d{1,3})%")
_SPEED_RE = re.compile(r"([0-9.,]+\s*[kKMGT]?i?B/s)")
_XFER_RE = re.compile(r"([0-9.,]+\s*[kKMGT]?i?B\s*/\s*[0-9.,]+\s*[kKMGT]?i?B)")
_GH_RUN_URL_RE = re.compile(r"https://github\.com/[^\s]+/actions/runs/(\d+)")
_SLUG_TAR_RE = re.compile(r"^([a-z0-9_]+)/(\d{8}T\d{4})\.(tar\.zst|tar)$")
_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"


def _slug_to_run_id(slug: str) -> str:
    return f"{slug[:4]}-{slug[4:6]}-{slug[6:8]}T{slug[9:11]}:{slug[11:13]}"


def _iso_utc_diff_s(ts1: str, ts2: str) -> Optional[float]:
    try:
        d1 = dt.datetime.strptime(ts1, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
        d2 = dt.datetime.strptime(ts2, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
        return abs((d1 - d2).total_seconds())
    except Exception:
        return None


def _reconstruct_manifest_via_lsl(rclone_bin: str, remote: str, timeout: int = 45) -> Optional[Dict[str, Any]]:
    try:
        proc = subprocess.run(
            [rclone_bin, "lsl", f"{remote}/cache", "--max-depth", "2"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if proc.returncode != 0:
            return None
        deduped: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for raw_line in proc.stdout.splitlines():
            parts = raw_line.strip().split(None, 3)
            if len(parts) != 4:
                continue
            match = _SLUG_TAR_RE.match(parts[3])
            if not match:
                continue
            model, slug, ext = match.group(1), match.group(2), match.group(3)
            if model not in ALL_MODELS:
                continue
            try:
                size_bytes = int(parts[0])
            except ValueError:
                size_bytes = 0
            entry = {
                "run_id": _slug_to_run_id(slug),
                "slug": slug,
                "format": ext,
                "size_mb": round(size_bytes / (1024 * 1024), 1),
                "updated_utc": f"{parts[1]}T{parts[2][:8]}Z",
                "status": "complete",
            }
            key = (model, slug)
            existing = deduped.get(key)
            if existing is None or (ext == "tar.zst" and existing.get("format") != "tar.zst"):
                deduped[key] = entry
        if not deduped:
            return None
        out_models: Dict[str, List[Dict[str, Any]]] = {m: [] for m in ALL_MODELS}
        for (model, _slug), entry in deduped.items():
            out_models[model].append(entry)
        for m in ALL_MODELS:
            out_models[m].sort(key=lambda e: str(e.get("slug") or ""), reverse=True)
        return {
            "version": 1,
            "updated_utc": "",
            "models": out_models,
        }
    except Exception as exc:
        print(f"[Cloud-Sync] Hinweis: lsl-Fallback fehlgeschlagen ({exc})", flush=True)
        return None


def _extract_tar_members(tf: tarfile.TarFile, dest_dir: pathlib.Path) -> int:
    extracted = 0
    for member in tf:
        if not member.isfile():
            continue
        safe_name = pathlib.Path(member.name).name
        if not safe_name or safe_name in (".", "..") or safe_name.startswith("."):
            continue
        src = tf.extractfile(member)
        if src is None:
            continue
        target = dest_dir / safe_name
        tmp = dest_dir / f"{safe_name}.{os.getpid()}.tmp.part"
        replaced = False
        buf_len = min(max(int(member.size or 0), 8192), 262144)
        try:
            with src:
                with open(tmp, "wb") as out_f:
                    shutil.copyfileobj(src, out_f, length=buf_len)
            os.replace(tmp, target)
            replaced = True
            extracted += 1
        finally:
            if not replaced:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass
    return extracted


def _find_zstd_binary() -> Optional[str]:
    for cand in (
        shutil.which("zstd"),
        "/opt/homebrew/bin/zstd",
        "/usr/local/bin/zstd",
        "/usr/bin/zstd",
    ):
        if cand and pathlib.Path(cand).is_file():
            return cand
    return None


def _is_zstd_archive(tar_path: pathlib.Path) -> bool:
    if tar_path.name.lower().endswith(".zst"):
        return True
    try:
        with open(tar_path, "rb") as fh:
            return fh.read(4) == _ZSTD_MAGIC
    except OSError:
        return False


def _safe_extract_tar(tar_path: pathlib.Path, dest_dir: pathlib.Path) -> int:
    """Entpackt reguläre Cache-Dateien sicher (ohne Pfad-Traversal) aus .tar/.tar.gz/.tar.zst in dest_dir."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    if _is_zstd_archive(tar_path):
        try:
            import zstandard as zstd
        except ImportError:
            zstd = None

        if zstd is not None:
            dctx = zstd.ZstdDecompressor()
            with open(tar_path, "rb") as raw_fh:
                with dctx.stream_reader(raw_fh, closefd=False) as zfh:
                    with tarfile.open(fileobj=zfh, mode="r|") as tf:
                        return _extract_tar_members(tf, dest_dir)

        zstd_bin = _find_zstd_binary()
        if not zstd_bin:
            raise RuntimeError(
                "Zum Entpacken von .tar.zst fehlt das Python-Paket 'zstandard' und das CLI-Tool 'zstd'."
            )
        proc = subprocess.Popen(
            [zstd_bin, "-dc", str(tar_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            assert proc.stdout is not None
            with tarfile.open(fileobj=proc.stdout, mode="r|") as tf:
                extracted = _extract_tar_members(tf, dest_dir)
            stderr_out = proc.stderr.read().decode("utf-8", errors="replace").strip() if proc.stderr is not None else ""
            rc = proc.wait()
            if rc != 0:
                raise RuntimeError(f"zstd-Entpacken fehlgeschlagen (Exit {rc}): {stderr_out}")
            return extracted
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stderr is not None:
                proc.stderr.close()

    with tarfile.open(tar_path, "r") as tf:
        return _extract_tar_members(tf, dest_dir)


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


def find_gh_binary() -> Optional[str]:
    for cand in (
        shutil.which("gh"),
        "/opt/homebrew/bin/gh",
        "/usr/local/bin/gh",
        "/usr/bin/gh",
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
        self._status_lock = threading.Lock()
        self._manifest_lock = threading.Lock()
        self._manifest_cache: Optional[Tuple[float, str, Optional[Dict[str, Any]]]] = None
        self._remotes_cache: Optional[Tuple[float, List[str]]] = None
        self._last_manifest_error: str = ""
        self._cancel_event = threading.Event()
        self._active_proc: Optional[subprocess.Popen[str]] = None
        self._proc_lock = threading.Lock()
        self._gh_lock = threading.Lock()
        self._gh_status_cache: Optional[Tuple[float, Dict[str, Any]]] = None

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
        self._cleanup_stale_dl_tmp()

    def _cleanup_stale_dl_tmp(self) -> None:
        if not self.cache_dir.exists():
            return
        for m in ALL_MODELS:
            md = self.cache_dir / m
            if not md.is_dir():
                continue
            try:
                for fp in md.iterdir():
                    if fp.is_file() and ".dl.tmp." in fp.name:
                        try:
                            fp.unlink()
                        except OSError:
                            pass
            except OSError:
                pass

    def get_status(self) -> Dict[str, Any]:
        with self._status_lock:
            snap = dict(self.status)
            snap["results"] = list(self.status.get("results") or [])
            return snap

    def _update_status(self, **kwargs: Any) -> None:
        with self._status_lock:
            self.status.update(kwargs)

    # ---------------- Konfiguration ----------------

    def _load_config_unlocked(self) -> Dict[str, Any]:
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

    def load_config(self) -> Dict[str, Any]:
        with self._cfg_lock:
            return self._load_config_unlocked()

    def save_config(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        with self._cfg_lock:
            cfg = self._load_config_unlocked()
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

            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.config_path.parent / f"{self.config_path.stem}.{os.getpid()}.{threading.get_ident()}.tmp.json"
            try:
                tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, self.config_path)
            except Exception:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass
                raise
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

    def fetch_remote_manifest(self, force: bool = False, max_age_s: Optional[float] = None) -> Optional[Dict[str, Any]]:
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
                if max_age_s is not None:
                    ttl = min(ttl, float(max_age_s))
                if (time.time() - self._manifest_cache[0]) < ttl:
                    return self._manifest_cache[2]
        attempts = 3 if force else 2
        req_timeout = 30 if force else 25
        last_err = ""
        not_found = False
        for attempt in range(attempts):
            try:
                proc = subprocess.run(
                    [rclone_bin, "cat", f"{remote}/manifest.json"],
                    capture_output=True,
                    text=True,
                    timeout=req_timeout,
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
                    not_found = True
                    with self._manifest_lock:
                        self._manifest_cache = (time.time(), remote, None)
                        self._last_manifest_error = ""
                    return None
                last_err = err_txt.splitlines()[-1] if err_txt else f"Exit {proc.returncode}"
            except subprocess.TimeoutExpired:
                last_err = f"Timeout beim Abruf von Google Drive ({req_timeout} s)"
            except Exception as exc:
                last_err = str(exc)
            if attempt + 1 < attempts:
                time.sleep(1.5 * (attempt + 1))

        if not not_found:
            reconstructed = _reconstruct_manifest_via_lsl(rclone_bin, remote, timeout=45)
            if reconstructed is not None:
                with self._manifest_lock:
                    self._manifest_cache = (time.time(), remote, reconstructed)
                    self._last_manifest_error = ""
                return reconstructed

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
            "gh_installed": bool(find_gh_binary()),
            "remotes": remotes,
            "configured": configured,
            "config": cfg,
            "manifest": manifest,
            "manifest_stale": manifest_stale,
            "manifest_error": self._last_manifest_error if (configured and manifest is None and not manifest_stale) else "",
            "status": self.get_status(),
        }

    # ---------------- GitHub Actions Workflow Trigger ----------------

    def _find_git_repo_dir(self) -> Optional[pathlib.Path]:
        for cand in (self.base_dir.parent, self.base_dir):
            if (cand / ".github" / "workflows" / GH_WORKFLOW_FILE).is_file():
                return cand
        for cand in (self.base_dir.parent, self.base_dir):
            if (cand / ".git").exists():
                return cand
        return None

    def get_github_actions_status(
        self,
        force: bool = False,
        run_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        gh_bin = find_gh_binary()
        if not gh_bin:
            return {
                "gh_installed": False,
                "available": False,
                "running": False,
                "latest_run": None,
                "error": "GitHub CLI (gh) ist auf diesem Mac nicht installiert.",
            }
        repo_dir = self._find_git_repo_dir()
        if not repo_dir:
            return {
                "gh_installed": True,
                "available": False,
                "running": False,
                "latest_run": None,
                "error": "Git-Repository mit Workflow-Datei nicht gefunden.",
            }

        clean_run_id = str(run_id).strip() if run_id else ""
        use_run_view = bool(clean_run_id and clean_run_id.isdigit())

        if not force and not use_run_view:
            with self._gh_lock:
                if (
                    self._gh_status_cache is not None
                    and (time.time() - self._gh_status_cache[0]) < GH_STATUS_TTL_S
                ):
                    return dict(self._gh_status_cache[1])

        if use_run_view:
            cmd = [
                gh_bin,
                "run",
                "view",
                clean_run_id,
                "--json",
                "databaseId,status,conclusion,event,createdAt,updatedAt,url",
            ]
        else:
            cmd = [
                gh_bin,
                "run",
                "list",
                "--workflow",
                GH_WORKFLOW_FILE,
                "--limit",
                "1",
                "--json",
                "databaseId,status,conclusion,event,createdAt,updatedAt,url",
            ]

        try:
            proc = subprocess.run(
                cmd,
                cwd=str(repo_dir),
                capture_output=True,
                text=True,
                timeout=12,
            )
            if proc.returncode != 0:
                err_txt = (proc.stderr or proc.stdout or "").strip()
                err_line = err_txt.splitlines()[-1] if err_txt else f"Exit {proc.returncode}"
                return {
                    "gh_installed": True,
                    "available": False,
                    "running": False,
                    "latest_run": None,
                    "error": err_line,
                }
            data = json.loads(proc.stdout) if proc.stdout.strip() else ([] if not use_run_view else {})
            if use_run_view:
                item = data if isinstance(data, dict) else None
            else:
                item = data[0] if isinstance(data, list) and data and isinstance(data[0], dict) else None

            latest_run: Optional[Dict[str, str]] = None
            if item:
                latest_run = {
                    "id": str(item.get("databaseId") or ""),
                    "status": str(item.get("status") or ""),
                    "conclusion": str(item.get("conclusion") or ""),
                    "event": str(item.get("event") or ""),
                    "created_at": str(item.get("createdAt") or ""),
                    "updated_at": str(item.get("updatedAt") or ""),
                    "url": str(item.get("url") or ""),
                }
            running = bool(
                latest_run
                and latest_run["status"] in ("queued", "in_progress", "waiting", "pending", "requested")
            )
            res: Dict[str, Any] = {
                "gh_installed": True,
                "available": True,
                "running": running,
                "latest_run": latest_run,
                "error": "",
            }
            if not use_run_view:
                with self._gh_lock:
                    self._gh_status_cache = (time.time(), dict(res))
            return res
        except Exception as exc:
            return {
                "gh_installed": True,
                "available": False,
                "running": False,
                "latest_run": None,
                "error": str(exc),
            }

    def trigger_github_workflow(self, force_reload: bool = False) -> Dict[str, Any]:
        gh_bin = find_gh_binary()
        if not gh_bin:
            return {
                "ok": False,
                "error": "GitHub CLI (gh) ist auf diesem Mac nicht installiert.",
            }
        repo_dir = self._find_git_repo_dir()
        if not repo_dir:
            return {
                "ok": False,
                "error": "Git-Repository mit Workflow-Datei nicht gefunden.",
            }

        cur = self.get_github_actions_status(force=True)
        if cur.get("running"):
            return {
                "ok": False,
                "already_running": True,
                "error": "Auf GitHub läuft bereits ein Cloud-Download-Lauf.",
                "gh_status": cur,
            }

        prev_run_id = str((cur.get("latest_run") or {}).get("id") or "")
        triggered_at_utc = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        cmd = [gh_bin, "workflow", "run", GH_WORKFLOW_FILE, "--ref", GH_WORKFLOW_REF]
        if force_reload:
            cmd.extend(["-f", "force=true"])

        try:
            proc = subprocess.run(
                cmd,
                cwd=str(repo_dir),
                capture_output=True,
                text=True,
                timeout=20,
            )
        except Exception as exc:
            return {
                "ok": False,
                "error": f"GitHub-Start fehlgeschlagen: {exc}",
            }

        if proc.returncode != 0:
            err_txt = (proc.stderr or proc.stdout or "").strip()
            err_line = err_txt.splitlines()[-1] if err_txt else f"Exit {proc.returncode}"
            return {
                "ok": False,
                "error": f"GitHub-Start fehlgeschlagen: {err_line}",
            }

        combined = f"{proc.stdout or ''}\n{proc.stderr or ''}"
        m_url = _GH_RUN_URL_RE.search(combined)
        triggered_url = m_url.group(0) if m_url else ""
        triggered_id = m_url.group(1) if m_url else ""

        with self._gh_lock:
            self._gh_status_cache = None

        gh_status = self.get_github_actions_status(force=True, run_id=triggered_id or None)
        latest_id = str((gh_status.get("latest_run") or {}).get("id") or "")
        is_old_run = bool(not triggered_id and prev_run_id and latest_id == prev_run_id)
        if is_old_run or not gh_status.get("latest_run") or (triggered_id and latest_id != triggered_id):
            gh_status = {
                "gh_installed": True,
                "available": True,
                "running": True,
                "latest_run": {
                    "id": triggered_id,
                    "status": "queued",
                    "conclusion": "",
                    "event": "workflow_dispatch",
                    "created_at": triggered_at_utc,
                    "updated_at": triggered_at_utc,
                    "url": triggered_url,
                },
                "error": "",
            }

        return {
            "ok": True,
            "triggered_run_id": triggered_id,
            "prev_run_id": prev_run_id,
            "triggered_at_utc": triggered_at_utc,
            "gh_status": gh_status,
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
                "status": self.get_status(),
            }

        self._cancel_event.clear()
        with self._status_lock:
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

        def _extract_and_mark(
            tar_path: pathlib.Path,
            dest_dir: pathlib.Path,
            m_path: pathlib.Path,
            slug_v: str,
            upd_v: str,
            sz_v: float,
        ) -> None:
            try:
                _safe_extract_tar(tar_path, dest_dir)
                m_path.write_text(
                    json.dumps({"slug": slug_v, "updated_utc": upd_v, "size_mb": sz_v}),
                    encoding="utf-8",
                )
            finally:
                try:
                    if tar_path.exists():
                        tar_path.unlink()
                except OSError:
                    pass

        def _worker() -> None:
            t0 = time.time()
            results: List[str] = []
            extract_pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
            pending_extract: Optional[Tuple[concurrent.futures.Future[None], str, str, int]] = None
            try:
                manifest = self.fetch_remote_manifest(force=False, max_age_s=30.0)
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
                            raw_fmt = str(e.get("format") or "")
                            if raw_fmt == "tar.zst":
                                fmt = "tar.zst"
                            elif raw_fmt == "tar":
                                fmt = "tar"
                            else:
                                fmt = "dir"
                            tasks.append((
                                m,
                                str(e["slug"]),
                                float(e.get("size_mb") or 0.0),
                                fmt,
                                str(e.get("updated_utc") or ""),
                            ))
                else:
                    # Fallback ohne manifest.json: .tar.zst/.tar-Archive oder Verzeichnisse via rclone lsf
                    for m in req_models:
                        try:
                            proc = subprocess.run(
                                [rclone_bin, "lsf", f"{remote}/cache/{m}"],
                                capture_output=True,
                                text=True,
                                timeout=30,
                            )
                        except Exception as exc:
                            print(f"[Cloud-Sync] Hinweis: lsf-Fallback für {m} übersprungen ({exc})", flush=True)
                            continue
                        if proc.returncode == 0:
                            found: Dict[str, str] = {}
                            for raw_entry in proc.stdout.splitlines():
                                item = raw_entry.strip()
                                if item.endswith(".tar.zst"):
                                    found[item[:-8]] = "tar.zst"
                                elif item.endswith(".tar"):
                                    found.setdefault(item[:-4], "tar")
                                elif item.endswith("/"):
                                    slug_d = item.rstrip("/")
                                    found.setdefault(slug_d, "dir")
                            for slug in sorted(found.keys(), reverse=True)[:max_runs]:
                                tasks.append((m, slug, 0.0, found[slug], ""))

                if not tasks:
                    self._update_status(
                        finished_ok=True,
                        stage="Keine Cloud-Läufe gefunden",
                        detail=f"Auf {remote} liegen noch keine fertigen Modellläufe.",
                        pct=100,
                        results=[],
                    )
                    return

                self._update_status(total_runs=len(tasks))
                for idx, (model, slug, size_mb, fmt, updated_utc) in enumerate(tasks, start=1):
                    if self._cancel_event.is_set():
                        break
                    local_target = self.cache_dir / model / slug
                    local_target.mkdir(parents=True, exist_ok=True)
                    size_hint = f" (~{size_mb:.0f} MB)" if size_mb > 0 else ""

                    is_archive = fmt in ("tar", "tar.zst")

                    # Schneller Skip, wenn exakt dieses Archiv bereits lokal entpackt vorliegt
                    marker_path = local_target / ".cloud_synced.json"
                    if is_archive and marker_path.exists():
                        try:
                            mk = json.loads(marker_path.read_text(encoding="utf-8"))
                            if mk.get("slug") == slug:
                                mk_upd = str(mk.get("updated_utc") or "")
                                mk_size = float(mk.get("size_mb") or 0.0)
                                size_changed = bool(size_mb > 0 and mk_size > 0 and abs(size_mb - mk_size) > 5.0)
                                ts_diff = _iso_utc_diff_s(updated_utc, mk_upd) if (updated_utc and mk_upd) else None
                                timestamps_match = (
                                    (updated_utc and mk_upd == updated_utc)
                                    or (ts_diff is not None and ts_diff <= 180.0)
                                    or not updated_utc
                                    or not mk_upd
                                )
                                if not size_changed and timestamps_match:
                                    if updated_utc and mk_upd != updated_utc:
                                        marker_path.write_text(
                                            json.dumps({"slug": slug, "updated_utc": updated_utc, "size_mb": size_mb}),
                                            encoding="utf-8",
                                        )
                                    results.append(f"{model.upper()} {slug} (aktuell)")
                                    self._update_status(done_runs=idx, pct=int((idx / len(tasks)) * 100))
                                    continue
                        except Exception:
                            pass

                    self._update_status(
                        stage=f"Cloud-Sync: {model.upper()} {slug}{size_hint}",
                        detail=f"Lauf {idx}/{len(tasks)} wird geladen…",
                        done_runs=idx - 1,
                        pct=int(((idx - 1) / len(tasks)) * 100),
                        elapsed_s=round(time.time() - t0, 1),
                    )

                    tmp_tar: Optional[pathlib.Path] = None
                    if is_archive:
                        ext = "tar.zst" if fmt == "tar.zst" else "tar"
                        tmp_tar = local_target.parent / f"{slug}.dl.tmp.{ext}"
                        remote_src = f"{remote}/cache/{model}/{slug}.{ext}"
                        cmd = [
                            rclone_bin,
                            "copyto",
                            remote_src,
                            str(tmp_tar),
                            "--timeout", "5m",
                            "--retries", "3",
                            "--low-level-retries", "10",
                            "--multi-thread-cutoff", "16M",
                            "--multi-thread-streams", "8",
                            "--buffer-size", "64M",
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
                            cur_spd = m_spd.group(1) if m_spd else None
                            cur_xfr = m_xfr.group(1) if m_xfr else None
                            with self._status_lock:
                                self.status.update(
                                    {
                                        "pct": overall_pct,
                                        "speed": cur_spd if cur_spd is not None else self.status.get("speed", ""),
                                        "transferred": cur_xfr if cur_xfr is not None else self.status.get("transferred", ""),
                                        "detail": line[-140:],
                                        "elapsed_s": round(time.time() - t0, 1),
                                    }
                                )
                        try:
                            rc = proc.wait(timeout=15)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            rc = proc.wait(timeout=5)
                    finally:
                        if proc.stdout is not None:
                            try:
                                proc.stdout.close()
                            except Exception:
                                pass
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
                        if rc == 3 or "not found" in last_err_line.lower():
                            results.append(f"{model.upper()} {slug} (übersprungen: nicht auf Drive)")
                            self._update_status(done_runs=idx)
                            continue
                        raise RuntimeError(
                            f"rclone fehlgeschlagen ({model}/{slug}, Exit {rc}): {last_err_line}"
                        )

                    if is_archive and tmp_tar is not None:
                        # Vorheriges Entpacken abschließen, bevor das nächste gestartet wird
                        if pending_extract is not None:
                            p_fut, p_model, p_slug, p_idx = pending_extract
                            p_fut.result()
                            results.append(f"{p_model.upper()} {p_slug}")
                            self._update_status(done_runs=p_idx)
                            pending_extract = None
                        fut = extract_pool.submit(
                            _extract_and_mark,
                            tmp_tar,
                            local_target,
                            marker_path,
                            slug,
                            updated_utc,
                            size_mb,
                        )
                        pending_extract = (fut, model, slug, idx)
                    else:
                        results.append(f"{model.upper()} {slug}")
                        self._update_status(done_runs=idx)

                if pending_extract is not None:
                    p_fut, p_model, p_slug, p_idx = pending_extract
                    p_fut.result()
                    results.append(f"{p_model.upper()} {p_slug}")
                    self._update_status(done_runs=p_idx)
                    pending_extract = None

                if self.on_sync_complete is not None:
                    try:
                        self.on_sync_complete()
                    except Exception:
                        pass

                if self._cancel_event.is_set():
                    self._cleanup_stale_dl_tmp()
                    self._update_status(
                        results=list(results),
                        cancelled=True,
                        stage="Abgebrochen",
                        detail="Cloud-Sync wurde abgebrochen.",
                    )
                else:
                    self._update_status(
                        results=list(results),
                        finished_ok=True,
                        pct=100,
                        stage="Cloud-Sync fertig",
                        detail=" · ".join(results) if results else "Alles aktuell.",
                    )
            except Exception as exc:
                self._update_status(
                    error=str(exc),
                    stage="Fehler beim Cloud-Sync",
                    detail=str(exc),
                    results=list(results),
                )
            finally:
                if pending_extract is not None:
                    try:
                        pending_extract[0].result()
                    except Exception:
                        pass
                extract_pool.shutdown(wait=True)
                self._update_status(elapsed_s=round(time.time() - t0, 1), running=False)
                self._sync_lock.release()

        threading.Thread(target=_worker, daemon=True).start()
        return {"ok": True, "status": self.get_status()}

    def cancel_sync(self) -> Dict[str, Any]:
        self._cancel_event.set()
        with self._proc_lock:
            proc = self._active_proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
        return {"ok": True, "status": self.get_status()}
