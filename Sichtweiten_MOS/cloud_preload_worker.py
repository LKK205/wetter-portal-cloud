#!/usr/bin/env python3
"""
Vollautomatischer Cloud-Preload-Worker für GitHub Actions (Google Drive via rclone).

Lädt die jeweils neuesten vollständigen 00Z / 06Z / 12Z / 18Z Läufe aller vier
Wettermodelle (ICON-D2, ICON-EU, ECMWF AIFS, DWD AICON) inkl. aller Parameter
(Böen im 2h-Schnellmodus, vorberechnete EPS-Statistiken) parallel (DWD || ECMWF),
überspringt bereits auf Google Drive vorhandene Läufe und räumt ältere Läufe
automatisch unterhalb des Speicherlimits (Standard: 24 GB) auf.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import json
import os
import pathlib
import queue
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Sequence, Tuple

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

os.environ.setdefault("MPLBACKEND", "Agg")
os.environ.setdefault("MPLCONFIGDIR", "/tmp/mpl_cloud_cache")

# Schwere Engine-Imports erst nach --check-only laden (stdlib-Precheck bleibt blitzschnell!)
_zstd: Any = None
aicon_engine: Any = None
aifs_engine: Any = None
icon_d2_engine: Any = None
icon_eu_engine: Any = None
ifs_engine: Any = None
_ENGINES_LOADED = False
_TEMP_CACHE_SUFFIXES = (".tmp.npy", ".tmp.npz", ".tmp.f16.zst", ".tmp.png", ".tmp.part", ".tmp.h5", ".tmp.json")


def _load_engines() -> None:
    global _zstd, aicon_engine, aifs_engine, icon_d2_engine, icon_eu_engine, ifs_engine
    global _ENGINES_LOADED, _TEMP_CACHE_SUFFIXES
    if _ENGINES_LOADED:
        return
    try:
        import zstandard as zstd_mod
        _zstd = zstd_mod
    except ImportError:
        _zstd = None
    import aicon_engine as _aicon_m
    import aifs_engine as _aifs_m
    import icon_d2_engine as _d2_m
    import icon_eu_engine as _eu_m
    import ifs_engine as _ifs_m

    aicon_engine = _aicon_m
    aifs_engine = _aifs_m
    icon_d2_engine = _d2_m
    icon_eu_engine = _eu_m
    ifs_engine = _ifs_m
    _TEMP_CACHE_SUFFIXES = getattr(_d2_m, "_TEMP_CACHE_SUFFIXES", _TEMP_CACHE_SUFFIXES)

    # Im Cloud-Runner lokales Limit hochsetzen (Aufräumen erfolgt direkt nach Upload pro Modell)
    for _m in (icon_d2_engine, icon_eu_engine, aifs_engine, aicon_engine, ifs_engine):
        if hasattr(_m, "MAX_CACHE_BYTES"):
            setattr(_m, "MAX_CACHE_BYTES", 24 * 1024 * 1024 * 1024)
        if hasattr(_m, "SOFT_CACHE_BYTES"):
            setattr(_m, "SOFT_CACHE_BYTES", 23 * 1024 * 1024 * 1024)
        if hasattr(_m, "MAX_CACHE_MB"):
            setattr(_m, "MAX_CACHE_MB", 24576)
    _ENGINES_LOADED = True


def _parse_run_dt_stdlib(run_id: str) -> dt.datetime:
    s = run_id.strip().replace("Z", "")
    if "T" in s and ":" in s:
        return dt.datetime.strptime(s[:16], "%Y-%m-%dT%H:%M").replace(tzinfo=dt.timezone.utc)
    return dt.datetime.strptime(s[:13], "%Y%m%dT%H%M").replace(tzinfo=dt.timezone.utc)


def _run_to_slug_stdlib(run_id: str) -> str:
    return run_id.replace(":", "").replace("-", "").replace("%3A", "")

ALL_MODELS = ("icon_eu", "aicon", "icon_d2", "aifs", "ifs")
MANIFEST_VERSION = 1
_SLUG_TAR_RE = re.compile(r"^([a-z0-9_]+)/(\d{8}T\d{4})\.(tar\.zst|tar)$")


def _is_archive_format(fmt: Any) -> bool:
    return fmt in ("tar", "tar.zst")


def _archive_filename(slug: str, fmt: str) -> str:
    if fmt == "tar.zst":
        return f"{slug}.tar.zst"
    if fmt == "tar":
        return f"{slug}.tar"
    return slug


def find_rclone_binary() -> Optional[str]:
    for cand in (
        shutil.which("rclone"),
        "/opt/homebrew/bin/rclone",
        "/usr/local/bin/rclone",
        "/usr/bin/rclone",
    ):
        if cand and pathlib.Path(cand).is_file():
            return cand
    return None


def _run_rclone(args: Sequence[str], check: bool = True, timeout: int = 1800) -> subprocess.CompletedProcess[str]:
    rclone_bin = find_rclone_binary()
    if not rclone_bin:
        raise RuntimeError("rclone wurde nicht gefunden.")
    cmd = [rclone_bin, *args]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if check and proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"rclone fehlgeschlagen ({proc.returncode}): {err[-600:]}")
    return proc


def _run_rclone_stream(args: Sequence[str], label: str, timeout: int = 900) -> None:
    rclone_bin = find_rclone_binary()
    if not rclone_bin:
        raise RuntimeError("rclone wurde nicht gefunden.")
    cmd = [rclone_bin, *args]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    timed_out = threading.Event()

    def _on_timeout() -> None:
        timed_out.set()
        try:
            proc.kill()
        except Exception:
            pass

    timer = threading.Timer(timeout, _on_timeout)
    timer.daemon = True
    timer.start()
    tail: List[str] = []
    key_err: Optional[str] = None
    _err_markers = ("failed", "error", "error 403", "error 429", "ratelimitexceeded", "quota exceeded")
    try:
        if proc.stdout is not None:
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                print(f"  [{label}] {line[:200]}", flush=True)
                if key_err is None:
                    low = line.lower()
                    if any(mk in low for mk in _err_markers):
                        key_err = line
                tail.append(line)
                if len(tail) > 10:
                    del tail[0]
        rc = proc.wait()
    finally:
        timer.cancel()

    if timed_out.is_set():
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout)
    if rc != 0:
        tail_str = " | ".join(tail[-5:])
        if key_err and key_err not in tail_str:
            msg = f"{key_err[:380]} || {tail_str[-200:]}"
        else:
            msg = tail_str[:600]
        raise RuntimeError(f"rclone fehlgeschlagen ({rc}): {msg}")


def _is_rate_limit_error(text: str) -> bool:
    low = (text or "").lower()
    return any(
        tok in low
        for tok in (
            "ratelimitexceeded",
            "rate_limit_exceeded",
            "quota exceeded",
            "userratelimitexceeded",
            "too many requests",
            "429",
        )
    )


def _upload_tar_with_retry(
    tar_tmp: pathlib.Path,
    remote_tar: str,
    model_label: str,
    max_attempts: int = 3,
) -> None:
    cmd_args = [
        "copyto",
        str(tar_tmp),
        remote_tar,
        "--drive-chunk-size", "128M",
        "--timeout", "5m",
        "--contimeout", "30s",
        "--retries", "2",
        "--low-level-retries", "8",
        "--retries-sleep", "10s",
        "--stats", "15s",
        "--stats-one-line",
        "--stats-log-level", "NOTICE",
    ]
    for attempt in range(1, max_attempts + 1):
        try:
            _run_rclone_stream(cmd_args, label=f"{model_label}-Upload", timeout=900)
            return
        except Exception as exc:
            if attempt >= max_attempts:
                raise
            if _is_rate_limit_error(str(exc)):
                wait_s = min(65, 20 * attempt)
                print(
                    f"[{model_label}] Google-Drive Rate-Limit erreicht (Versuch {attempt}/{max_attempts}) "
                    f"– warte {wait_s} s vor erneutem Upload…",
                    flush=True,
                )
            else:
                wait_s = 10 * attempt
                print(
                    f"[{model_label}] Upload fehlgeschlagen (Versuch {attempt}/{max_attempts}: {exc}) "
                    f"– warte {wait_s} s…",
                    flush=True,
                )
            time.sleep(wait_s)


def _slug_to_run_id(slug: str) -> str:
    return f"{slug[:4]}-{slug[4:6]}-{slug[6:8]}T{slug[9:11]}:{slug[11:13]}"


def _reconstruct_manifest_from_remote(remote: str) -> Optional[Dict[str, Any]]:
    remote_clean = remote.rstrip("/")
    empty: Dict[str, Any] = {
        "version": MANIFEST_VERSION,
        "updated_utc": "",
        "models": {m: [] for m in ALL_MODELS},
    }
    for attempt in range(1, 3):
        try:
            proc = _run_rclone(
                ["lsl", f"{remote_clean}/cache", "--max-depth", "2"],
                check=False,
                timeout=90,
            )
            if proc.returncode == 3 or "not found" in (proc.stderr or "").lower():
                return empty
            if proc.returncode == 0:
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
                    updated_utc = f"{parts[1]}T{parts[2][:8]}Z"
                    entry = {
                        "run_id": _slug_to_run_id(slug),
                        "slug": slug,
                        "format": ext,
                        "size_mb": round(size_bytes / (1024 * 1024), 1),
                        "updated_utc": updated_utc,
                        "status": "complete",
                    }
                    key = (model, slug)
                    existing = deduped.get(key)
                    if existing is None or (ext == "tar.zst" and existing.get("format") != "tar.zst"):
                        deduped[key] = entry
                out_models: Dict[str, List[Dict[str, Any]]] = {m: [] for m in ALL_MODELS}
                for (model, _slug), entry in deduped.items():
                    out_models[model].append(entry)
                for m in ALL_MODELS:
                    out_models[m].sort(key=lambda e: str(e.get("slug") or ""), reverse=True)
                return {
                    "version": MANIFEST_VERSION,
                    "updated_utc": "",
                    "models": out_models,
                }
            print(
                f"[Cloud] Hinweis: rclone lsl Versuch {attempt}/2 fehlgeschlagen ({proc.returncode}): "
                f"{(proc.stderr or proc.stdout or '').strip()[-240:]}",
                flush=True,
            )
        except Exception as exc:
            print(f"[Cloud] Hinweis: rclone lsl Versuch {attempt}/2 fehlgeschlagen ({exc})", flush=True)
        if attempt < 2:
            time.sleep(3)
    return None


def _remote_tar_exists(remote: str, model: str, slug: str) -> bool:
    expected = {f"{slug}.tar.zst", f"{slug}.tar"}
    try:
        proc = _run_rclone(
            ["lsf", "--files-only", f"{remote.rstrip('/')}/cache/{model}"],
            check=False,
            timeout=45,
        )
        if proc.returncode == 0:
            lines = {line.strip() for line in proc.stdout.splitlines() if line.strip()}
            return bool(expected & lines)
    except Exception as exc:
        print(f"[Cloud] Hinweis: Existenzprüfung für {model}/{slug} fehlgeschlagen ({exc})", flush=True)
    return False


def load_remote_manifest(remote: str) -> Dict[str, Any]:
    empty: Dict[str, Any] = {
        "version": MANIFEST_VERSION,
        "updated_utc": "",
        "models": {m: [] for m in ALL_MODELS},
    }
    manifest_missing = False
    last_err: Optional[str] = None
    for attempt in range(1, 4):
        try:
            proc = _run_rclone(["cat", f"{remote.rstrip('/')}/manifest.json"], check=False, timeout=60)
            if proc.returncode == 0 and proc.stdout.strip():
                data = json.loads(proc.stdout)
                if not isinstance(data, dict):
                    raise ValueError("manifest.json ist kein JSON-Objekt")
                models = data.get("models")
                if not isinstance(models, dict):
                    models = {}
                out_models: Dict[str, List[Dict[str, Any]]] = {}
                for m in ALL_MODELS:
                    raw_list = models.get(m, [])
                    out_models[m] = (
                        [x for x in raw_list if isinstance(x, dict) and x.get("slug")]
                        if isinstance(raw_list, list)
                        else []
                    )
                return {
                    "version": MANIFEST_VERSION,
                    "updated_utc": str(data.get("updated_utc") or ""),
                    "models": out_models,
                }
            stderr_low = (proc.stderr or "").lower()
            if proc.returncode == 3 or "not found" in stderr_low:
                manifest_missing = True
                break
            last_err = (proc.stderr or proc.stdout or f"Exit {proc.returncode}").strip()[-240:]
            print(f"[Cloud] Hinweis: manifest.json Versuch {attempt}/3 fehlgeschlagen ({last_err})", flush=True)
        except Exception as exc:
            last_err = str(exc)
            print(f"[Cloud] Hinweis: manifest.json Versuch {attempt}/3 fehlgeschlagen ({exc})", flush=True)
        if attempt < 3:
            time.sleep(15 * attempt if _is_rate_limit_error(last_err or "") else 3 * attempt)

    if manifest_missing:
        print("[Cloud] Hinweis: Kein manifest.json auf Google Drive gefunden – prüfe vorhandene .tar-Pakete.", flush=True)
    else:
        print(
            f"[Cloud] Hinweis: Remote-Manifest nicht lesbar ({last_err}) – rekonstruiere aus Google-Drive-Dateiliste.",
            flush=True,
        )

    reconstructed = _reconstruct_manifest_from_remote(remote)
    if reconstructed is not None:
        total = sum(len(reconstructed["models"].get(m, [])) for m in ALL_MODELS)
        if total > 0:
            print(f"[Cloud] Manifest aus Google-Drive-Dateiliste wiederhergestellt ({total} Läufe erkannt).", flush=True)
        return reconstructed

    print(
        "[Cloud] Warnung: Weder manifest.json noch Dateiliste auf Google Drive erreichbar – "
        "markiere Manifest als unverified (kein Überschreiben/Cleanup).",
        flush=True,
    )
    empty["_unverified"] = True
    return empty


def save_remote_manifest(remote: str, manifest: Dict[str, Any]) -> None:
    if manifest.get("_unverified"):
        fresh = load_remote_manifest(remote)
        if fresh.get("_unverified"):
            print(
                "[Cloud] Warnung: Manifest-Upload übersprungen, um bestehendes Drive-Manifest nicht zu überschreiben.",
                flush=True,
            )
            return
        local_models = manifest.get("models", {})
        for m in ALL_MODELS:
            for entry in local_models.get(m, []):
                if isinstance(entry, dict) and entry.get("slug"):
                    _upsert_manifest_run(fresh, m, entry)
        manifest["models"] = fresh["models"]
        manifest.pop("_unverified", None)

    manifest["version"] = MANIFEST_VERSION
    manifest["updated_utc"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    clean_manifest = {k: v for k, v in manifest.items() if not str(k).startswith("_")}
    payload = json.dumps(clean_manifest, indent=2, ensure_ascii=False)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".json", delete=False) as tf:
        tf.write(payload)
        tmp_path = tf.name
    try:
        last_exc: Optional[Exception] = None
        for attempt in range(1, 4):
            try:
                _run_rclone(
                    ["copyto", tmp_path, f"{remote.rstrip('/')}/manifest.json"],
                    check=True,
                    timeout=90,
                )
                return
            except Exception as exc:
                last_exc = exc
                print(
                    f"[Cloud] Hinweis: manifest.json Upload Versuch {attempt}/3 fehlgeschlagen ({exc})",
                    flush=True,
                )
                if attempt < 3:
                    time.sleep(15 * attempt if _is_rate_limit_error(str(exc)) else 3 * attempt)
        if last_exc is not None:
            raise last_exc
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def _pack_run_tar(local_dir: pathlib.Path, tar_path: pathlib.Path) -> Tuple[float, int]:
    """Packt alle Cache-Dateien eines Modelllaufs unkomprimiert in 1 .tar-Archiv (<1s).
    Vermeidet hunderte langsame Einzel-API-Uploads bei Google Drive."""
    n_files = 0
    with tarfile.open(tar_path, "w") as tf:
        for fp in sorted(local_dir.iterdir()):
            if fp.is_file() and not fp.name.startswith(".") and not fp.name.endswith(_TEMP_CACHE_SUFFIXES):
                tf.add(fp, arcname=fp.name)
                n_files += 1
    size_mb = round(tar_path.stat().st_size / (1024 * 1024), 1) if tar_path.exists() else 0.0
    return size_mb, n_files


def _pack_run_archive(
    local_dir: pathlib.Path,
    out_dir: pathlib.Path,
    slug: str,
) -> Tuple[pathlib.Path, str, float, int]:
    """Packt einen Modelllauf als .tar.zst (Zstd level=1, multi-threaded), wenn zstandard
    verfügbar ist; fällt sonst sauber auf unkomprimiertes .tar zurück."""
    if _zstd is None:
        out_path = out_dir / f"{slug}.tmp.tar"
        try:
            size_mb, n_files = _pack_run_tar(local_dir, out_path)
            return out_path, "tar", size_mb, n_files
        except Exception:
            try:
                if out_path.exists():
                    out_path.unlink()
            except OSError:
                pass
            raise

    out_path = out_dir / f"{slug}.tmp.tar.zst"
    n_files = 0
    try:
        cctx = _zstd.ZstdCompressor(level=1, threads=-1)
        with open(out_path, "wb") as raw_fh:
            with cctx.stream_writer(raw_fh, closefd=False) as zfh:
                with tarfile.open(fileobj=zfh, mode="w|") as tf:
                    for fp in sorted(local_dir.iterdir()):
                        if fp.is_file() and not fp.name.startswith(".") and not fp.name.endswith(_TEMP_CACHE_SUFFIXES):
                            tf.add(fp, arcname=fp.name)
                            n_files += 1
        size_mb = round(out_path.stat().st_size / (1024 * 1024), 1) if out_path.exists() else 0.0
        return out_path, "tar.zst", size_mb, n_files
    except Exception:
        try:
            if out_path.exists():
                out_path.unlink()
        except OSError:
            pass
        raise


def _dir_stats(path: pathlib.Path) -> Tuple[float, int]:
    total = 0
    files = 0
    if path.exists():
        for fp in path.rglob("*"):
            if fp.is_file() and not fp.name.startswith(".") and not fp.name.endswith(_TEMP_CACHE_SUFFIXES):
                try:
                    total += fp.stat().st_size
                    files += 1
                except OSError:
                    pass
    return round(total / (1024 * 1024), 1), files


def select_latest_cycle_run(avail_runs: Sequence[str], allowed_cycles: Sequence[int]) -> Optional[str]:
    """Wählt den neuesten vollständigen Lauf aus, dessen UTC-Stunde in allowed_cycles liegt."""
    allowed_set = {int(c) % 24 for c in allowed_cycles}
    for rid in avail_runs:
        try:
            rdt = _parse_run_dt_stdlib(rid)
            if rdt.hour in allowed_set:
                return rid
        except Exception:
            continue
    return avail_runs[0] if avail_runs else None


def select_target_cycle_runs(
    avail_runs: Sequence[str],
    allowed_cycles: Sequence[int],
    max_runs: int = 1,
) -> List[str]:
    """Wählt bis zu max_runs neueste vollständige Läufe aus allowed_cycles (neueste zuerst)."""
    allowed_set = {int(c) % 24 for c in allowed_cycles}
    limit = max(1, int(max_runs))
    picked: List[str] = []
    for rid in avail_runs:
        try:
            rdt = _parse_run_dt_stdlib(rid)
            if rdt.hour in allowed_set:
                picked.append(rid)
                if len(picked) >= limit:
                    break
        except Exception:
            continue
    if not picked and avail_runs:
        return [avail_runs[0]]
    return picked


def _wait_engine_preload(label: str, engine: Any, poll_s: float = 4.0) -> Dict[str, Any]:
    last_log = 0.0
    while True:
        st = dict(engine.preload_status)
        now = time.time()
        if now - last_log >= 15.0 or not st.get("running"):
            print(
                f"  [{label}] {st.get('done', 0)}/{st.get('total', 0)} · {st.get('current_item', '')} ({st.get('elapsed_s', 0)} s)",
                flush=True,
            )
            last_log = now
        if not st.get("running"):
            if st.get("error"):
                raise RuntimeError(f"{label}: {st['error']}")
            return st
        time.sleep(poll_s)


def _manifest_has_run(manifest: Dict[str, Any], model: str, slug: str) -> bool:
    for entry in manifest.get("models", {}).get(model, []):
        if entry.get("slug") == slug and entry.get("status") == "complete":
            return True
    return False


def _upsert_manifest_run(manifest: Dict[str, Any], model: str, entry: Dict[str, Any]) -> None:
    entries = [
        e for e in manifest.setdefault("models", {}).setdefault(model, [])
        if e.get("slug") != entry.get("slug")
    ]
    entries.append(entry)
    entries.sort(key=lambda e: str(e.get("slug") or ""), reverse=True)
    manifest["models"][model] = entries


def prune_remote_runs(
    remote: str,
    manifest: Dict[str, Any],
    keep_runs_per_model: int,
    max_drive_gb: float,
    dry_run: bool = False,
) -> List[str]:
    """Entfernt ältere Läufe auf Google Drive, zuerst nach keep_runs_per_model,
    danach nach Gesamtgröße (max_drive_gb), behält aber immer mind. 1 Lauf je Modell."""
    removed: List[str] = []
    remote_clean = remote.rstrip("/")

    # 0) Selbstheilung: verwaiste Manifest-Einträge mit EINEM rclone-lsf-Aufruf erkennen
    if not dry_run:
        existing_by_model: Optional[Dict[str, set]] = None
        try:
            proc = _run_rclone(
                ["lsf", "--recursive", "--max-depth", "2", f"{remote_clean}/cache"],
                check=False,
                timeout=90,
            )
            if proc.returncode == 0:
                existing_by_model = {m: set() for m in ALL_MODELS}
                for raw_line in proc.stdout.splitlines():
                    line = raw_line.strip().rstrip("/")
                    if "/" not in line:
                        continue
                    m_part, name_part = line.split("/", 1)
                    if m_part in existing_by_model and "/" not in name_part:
                        existing_by_model[m_part].add(name_part)
        except Exception as exc:
            print(f"[Cloud-Cleanup] Hinweis: lsf übersprungen ({exc})", flush=True)

        if existing_by_model is not None:
            for model in ALL_MODELS:
                entries = manifest.get("models", {}).get(model, [])
                if not entries:
                    continue
                existing = existing_by_model.get(model, set())
                kept_existing = []
                for e in entries:
                    slug = str(e.get("slug") or "")
                    expected_name = _archive_filename(slug, str(e.get("format") or ""))
                    if expected_name in existing:
                        kept_existing.append(e)
                    else:
                        print(f"[Cloud-Cleanup] Entferne verwaisten Manifest-Eintrag: {model}/{slug}", flush=True)
                        removed.append(f"{model}/{slug} (verwaist)")
                manifest["models"][model] = kept_existing

    # 1) Pro Modell auf keep_runs_per_model begrenzen
    for model in ALL_MODELS:
        entries = sorted(
            manifest.get("models", {}).get(model, []),
            key=lambda e: str(e.get("slug") or ""),
            reverse=True,
        )
        keep = entries[: max(1, keep_runs_per_model)]
        drop = entries[max(1, keep_runs_per_model) :]
        for item in drop:
            slug = str(item["slug"])
            fmt = str(item.get("format") or "")
            is_arch = _is_archive_format(fmt)
            target = f"{remote_clean}/cache/{model}/{_archive_filename(slug, fmt)}"
            print(f"[Cloud-Cleanup] Lösche alten Lauf ({model}): {slug} ({item.get('size_mb', '?')} MB)", flush=True)
            if not dry_run:
                _run_rclone(["deletefile" if is_arch else "purge", target], check=False, timeout=180)
            removed.append(f"{model}/{slug}")
        manifest["models"][model] = keep

    # 2) Globales Speicherlimit (z. B. 24 GB auf Google Drive) einhalten
    max_mb = float(max_drive_gb) * 1024.0
    while True:
        all_items: List[Tuple[str, Dict[str, Any]]] = []
        total_mb = 0.0
        for model in ALL_MODELS:
            entries = manifest.get("models", {}).get(model, [])
            for e in entries:
                total_mb += float(e.get("size_mb") or 0.0)
            # Nur löschen, wenn noch mindestens 1 neuerer Lauf dieses Modells verbleibt
            if len(entries) > 1:
                for e in entries[1:]:
                    all_items.append((model, e))
        if total_mb <= max_mb or not all_items:
            break
        all_items.sort(key=lambda pair: str(pair[1].get("slug") or ""))
        old_model, old_entry = all_items[0]
        slug = str(old_entry["slug"])
        fmt = str(old_entry.get("format") or "")
        is_arch = _is_archive_format(fmt)
        target = f"{remote_clean}/cache/{old_model}/{_archive_filename(slug, fmt)}"
        print(
            f"[Cloud-Cleanup] Limit {total_mb:.0f}/{max_mb:.0f} MB -> lösche {old_model}/{slug}",
            flush=True,
        )
        if not dry_run:
            _run_rclone(["deletefile" if is_arch else "purge", target], check=False, timeout=180)
        manifest["models"][old_model] = [
            e for e in manifest["models"][old_model] if e.get("slug") != slug
        ]
        removed.append(f"{old_model}/{slug}")

    return removed


_DWD_BASE_STDLIB = "https://opendata.dwd.de/weather/nwp/v1/m"
_ECMWF_MIRRORS_STDLIB = (
    "https://storage.googleapis.com/ecmwf-open-data/",
    "https://ecmwf-forecasts.s3.eu-central-1.amazonaws.com/",
)


def _stdlib_head_ok(url: str, timeout: int = 6) -> bool:
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "WetterPortal-Precheck/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(getattr(resp, "status", 200)) in (200, 206)
    except Exception:
        return False


def _stdlib_list_dwd_runs(slug: str, timeout: int = 12) -> List[str]:
    url = f"{_DWD_BASE_STDLIB}/{slug}/p/T_2M/r/"
    req = urllib.request.Request(url, headers={"User-Agent": "WetterPortal-Precheck/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        html = resp.read().decode("utf-8", "replace")
    links = [
        urllib.parse.unquote(x).strip("/")
        for x in re.findall(r'href="([^"]+/)"', html)
        if not x.startswith((".", "?")) and "T" in x
    ]
    links.sort(reverse=True)
    return links


def _stdlib_probe_complete_runs(model: str, limit: int = 6) -> List[str]:
    if model == "icon_d2":
        runs = _stdlib_list_dwd_runs("icon-d2")[:10]
        def _ok(r: str) -> bool:
            re_ = urllib.parse.quote(r, safe="")
            return (
                _stdlib_head_ok(f"{_DWD_BASE_STDLIB}/icon-d2/p/T_2M/r/{re_}/s/PT048H00M.grib2")
                and _stdlib_head_ok(f"{_DWD_BASE_STDLIB}/icon-d2-eps/p/T_2M/r/{re_}/e/20/s/PT048H00M.grib2")
            )
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            return [r for r, ok in zip(runs, pool.map(_ok, runs)) if ok][:limit]

    if model == "icon_eu":
        runs = [r for r in _stdlib_list_dwd_runs("icon-eu") if _parse_run_dt_stdlib(r).hour % 6 == 0][:10]
        def _ok(r: str) -> bool:
            re_ = urllib.parse.quote(r, safe="")
            return (
                _stdlib_head_ok(f"{_DWD_BASE_STDLIB}/icon-eu/p/T_2M/r/{re_}/s/PT120H00M.grib2")
                and _stdlib_head_ok(f"{_DWD_BASE_STDLIB}/icon-eu-eps/p/T_2M/r/{re_}/e/40/s/PT120H00M.grib2")
            )
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            return [r for r, ok in zip(runs, pool.map(_ok, runs)) if ok][:limit]

    if model == "aicon":
        runs = _stdlib_list_dwd_runs("aicon")[:10]
        def _ok(r: str) -> bool:
            re_ = urllib.parse.quote(r, safe="")
            hr = _parse_run_dt_stdlib(r).hour
            if hr in (0, 12) and _stdlib_head_ok(f"{_DWD_BASE_STDLIB}/aicon/p/T_2M/r/{re_}/s/PT180H00M.grib2"):
                return True
            return _stdlib_head_ok(f"{_DWD_BASE_STDLIB}/aicon/p/T_2M/r/{re_}/s/PT120H00M.grib2")
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            return [r for r, ok in zip(runs, pool.map(_ok, runs)) if ok][:limit]

    now_utc = dt.datetime.now(dt.timezone.utc)
    cursor = now_utc.replace(hour=(now_utc.hour // 6) * 6, minute=0, second=0, microsecond=0)
    cands = [(cursor - dt.timedelta(hours=6 * i)).strftime("%Y-%m-%dT%H:00") for i in range(10)]

    def _ecmwf_ok(rel1: str, rel2: str) -> bool:
        for base in _ECMWF_MIRRORS_STDLIB:
            if _stdlib_head_ok(base + rel1) and _stdlib_head_ok(base + rel2):
                return True
        return False

    if model == "aifs":
        def _ok(rid: str) -> bool:
            rdt = _parse_run_dt_stdlib(rid)
            ymd, hh = rdt.strftime("%Y%m%d"), rdt.strftime("%H")
            return _ecmwf_ok(
                f"{ymd}/{hh}z/aifs-single/0p25/oper/{ymd}{hh}0000-180h-oper-fc.index",
                f"{ymd}/{hh}z/aifs-ens/0p25/enfo/{ymd}{hh}0000-180h-enfo-pf.index",
            )
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            return [r for r, ok in zip(cands, pool.map(_ok, cands)) if ok][:limit]

    if model == "ifs":
        def _ok(rid: str) -> bool:
            rdt = _parse_run_dt_stdlib(rid)
            ymd, hh = rdt.strftime("%Y%m%d"), rdt.strftime("%H")
            exp_h = 240 if rdt.hour in (0, 12) else 144
            return _ecmwf_ok(
                f"{ymd}/{hh}z/ifs/0p1/oper/{ymd}{hh}0000-{exp_h}h-oper-fc-sfc.index",
                f"{ymd}/{hh}z/ifs/0p25/enfo/{ymd}{hh}0000-{exp_h}h-enfo-ef.index",
            )
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            return [r for r, ok in zip(cands, pool.map(_ok, cands)) if ok][:limit]

    return []


def run_check_only(
    rclone_remote: str,
    models: Sequence[str],
    cycles: Sequence[int],
    d2_cycles: Sequence[int],
    keep_runs_per_model: int = 6,
    backfill_depth: int = 1,
    d2_backfill_depth: int = 2,
    force: bool = False,
) -> int:
    """Prüft rein mit Python-Stdlib, ob mindestens ein Ziel-/Backfill-Lauf fehlt.
    Rückgabe: 10 = alles bereits im Cloud-Cache (Preload überspringen), 0 = Arbeit nötig."""
    if force:
        return 0
    try:
        manifest = load_remote_manifest(rclone_remote)
        if manifest.get("_unverified"):
            return 0
        # Wenn manifest komplett leer ist, laden
        if sum(len(manifest.get("models", {}).get(m, [])) for m in ALL_MODELS) == 0:
            return 0

        missing: List[str] = []

        def _check_model(m: str) -> List[str]:
            depth = d2_backfill_depth if m == "icon_d2" else backfill_depth
            allowed = d2_cycles if (m == "icon_d2" and d2_cycles) else cycles
            window = min(1 + max(0, depth), max(1, keep_runs_per_model))
            avail = _stdlib_probe_complete_runs(m, limit=max(6, window + 2))
            if not avail:
                # Sicherheitshalber vollen Lauf starten, falls Probe fehlschlug
                return [f"{m}/unknown"]
            cands = select_target_cycle_runs(avail, allowed, max_runs=window)
            out: List[str] = []
            for rid in cands:
                slug = _run_to_slug_stdlib(rid)
                if not _manifest_has_run(manifest, m, slug):
                    out.append(f"{m}/{slug}")
            return out

        with concurrent.futures.ThreadPoolExecutor(max_workers=len(models) or 1) as pool:
            for part in pool.map(_check_model, models):
                missing.extend(part)

        if not missing:
            print("[Cloud-Preload] Alle Läufe bereits aktuell – überspringe Setup & Preload.", flush=True)
            return 10
        print(f"[Cloud-Preload] Neue/fehlende Läufe erkannt: {', '.join(missing)}", flush=True)
        return 0
    except Exception as exc:
        print(f"[Cloud-Preload] Pre-Check-Hinweis (starte regulär): {exc}", flush=True)
        return 0


def run_cloud_preload(
    base_dir: pathlib.Path,
    rclone_remote: str,
    models: Sequence[str],
    cycles: Sequence[int],
    d2_cycles: Optional[Sequence[int]] = None,
    det_step_h: int = 3,
    eps_step_h: int = 6,
    d2_det_step_h: int = 1,
    d2_eps_step_h: int = 3,
    eu_horizon: str = "120h",
    aifs_horizon: str = "180h",
    ifs_horizon: str = "240h",
    ifs_gust_horizon: str = "180h",
    gust_fast: bool = True,
    keep_runs_per_model: int = 6,
    max_drive_gb: float = 24.0,
    backfill_depth: int = 1,
    d2_backfill_depth: int = 2,
    backfill_time_budget_s: float = 1500.0,
    force: bool = False,
    dry_run: bool = False,
    cleanup_local_after_upload: bool = True,
) -> Dict[str, Any]:
    _load_engines()
    t_start = time.time()
    models_set = set(models)
    d2_eng = icon_d2_engine.IconD2Engine(base_dir) if "icon_d2" in models_set else None
    need_eu = bool(models_set & {"icon_eu", "aifs", "aicon", "ifs"})
    eu_eng = icon_eu_engine.IconEuEngine(base_dir) if need_eu else None
    aifs_eng = aifs_engine.AifsEngine(base_dir, eu_engine=eu_eng) if "aifs" in models_set else None
    aicon_eng = aicon_engine.AiconEngine(base_dir, eu_engine=eu_eng) if "aicon" in models_set else None
    ifs_eng = ifs_engine.IfsEngine(base_dir, eu_engine=eu_eng) if "ifs" in models_set else None

    manifest = load_remote_manifest(rclone_remote) if not dry_run else {
        "version": MANIFEST_VERSION,
        "updated_utc": "",
        "models": {m: [] for m in ALL_MODELS},
    }
    manifest_lock = threading.Lock()
    manifest_upload_lock = threading.Lock()
    upload_queue: "queue.Queue[Optional[Dict[str, Any]]]" = queue.Queue(maxsize=4)
    summary: Dict[str, Any] = {"uploaded": [], "skipped": [], "errors": [], "backfill_errors": []}

    def _upload_worker() -> None:
        while True:
            job = upload_queue.get()
            try:
                if job is None:
                    return
                tar_tmp: pathlib.Path = job["tar_tmp"]
                remote_tar: str = job["remote_tar"]
                model: str = job["model"]
                slug: str = job["slug"]
                archive_fmt: str = job["archive_fmt"]
                size_mb: float = job["size_mb"]
                entry: Dict[str, Any] = job["entry"]
                tags: List[str] = job["tags"]
                is_backfill: bool = job["is_backfill"]
                t_up = time.time()
                try:
                    print(
                        f"[{model.upper()}] Starte Upload als 1 .{archive_fmt}-Paket ({size_mb} MB) nach Google Drive…",
                        flush=True,
                    )
                    _upload_tar_with_retry(tar_tmp, remote_tar, model.upper())
                    print(
                        f"[{model.upper()}] Upload als 1 .{archive_fmt}-Paket ({size_mb} MB) nach Google Drive fertig in {time.time() - t_up:.1f} s.",
                        flush=True,
                    )
                    prev_fmt: Optional[str] = None
                    with manifest_lock:
                        for old_e in manifest.get("models", {}).get(model, []):
                            if old_e.get("slug") == slug and _is_archive_format(old_e.get("format")):
                                if old_e.get("format") != archive_fmt:
                                    prev_fmt = str(old_e.get("format"))
                                break
                        _upsert_manifest_run(manifest, model, entry)
                        manifest_snap = json.loads(json.dumps(manifest))
                        summary["uploaded"].append(f"{model}/{slug} ({', '.join(tags)})")

                    # Netzwerk-Upload des Manifests außerhalb von manifest_lock!
                    with manifest_upload_lock:
                        save_remote_manifest(rclone_remote, manifest_snap)
                        if not manifest_snap.get("_unverified"):
                            with manifest_lock:
                                manifest["updated_utc"] = manifest_snap.get("updated_utc", manifest.get("updated_utc", ""))

                    if prev_fmt:
                        old_remote = f"{rclone_remote.rstrip('/')}/cache/{model}/{_archive_filename(slug, prev_fmt)}"
                        print(f"[{model.upper()}] Entferne abgelöstes Archiv {old_remote}…", flush=True)
                        try:
                            _run_rclone(["deletefile", old_remote], check=False, timeout=90)
                        except Exception as exc:
                            print(
                                f"[{model.upper()}] Hinweis: Altes Archiv konnte nicht gelöscht werden ({exc})",
                                flush=True,
                            )
                except Exception as exc:
                    print(f"[{model.upper()}] Upload-FEHLER ({slug}): {exc}", file=sys.stderr, flush=True)
                    with manifest_lock:
                        if is_backfill:
                            summary["backfill_errors"].append(f"{model}/{slug}: {exc}")
                        else:
                            summary["errors"].append(f"{model}/{slug}: {exc}")
                finally:
                    try:
                        if tar_tmp.exists():
                            tar_tmp.unlink()
                    except OSError:
                        pass
            finally:
                upload_queue.task_done()

    uploader_thread: Optional[threading.Thread] = None
    if not dry_run:
        uploader_thread = threading.Thread(target=_upload_worker, daemon=False)
        uploader_thread.start()

    def _is_already_uploaded(model: str, slug: str) -> bool:
        with manifest_lock:
            already = _manifest_has_run(manifest, model, slug)
            unverified = bool(manifest.get("_unverified"))
        if not already and unverified and not dry_run:
            return _remote_tar_exists(rclone_remote, model, slug)
        return already

    def _download_and_upload_run(model: str, run_id: str, is_backfill: bool) -> None:
        t0 = time.time()
        slug = icon_d2_engine.run_to_slug(run_id)
        if model == "icon_d2":
            assert d2_eng is not None
            det_params = [k for k, v in icon_d2_engine.PARAM_CONFIG.items() if not v.get("derived_from")]
            eps_params = [
                k for k, v in icon_d2_engine.PARAM_CONFIG.items()
                if not v.get("derived_from") and v.get("eps_supported", True)
            ]
            print(f"[ICON-D2] Lade Lauf {run_id}Z (Det {d2_det_step_h}h, EPS {d2_eps_step_h}h, gust_fast={gust_fast})…", flush=True)
            res = d2_eng.start_preload_job(
                run_id=run_id,
                scope="custom",
                custom_det=det_params,
                custom_eps=eps_params,
                det_step_h=d2_det_step_h,
                eps_step_h=d2_eps_step_h,
                gust_fast=gust_fast,
            )
            if not res.get("ok"):
                raise RuntimeError(res.get("error", "Start fehlgeschlagen"))
            _wait_engine_preload("ICON-D2", d2_eng)
            local_dir = d2_eng._run_dir(run_id)

        elif model == "icon_eu":
            assert eu_eng is not None
            det_params = [k for k, v in icon_eu_engine.EU_PARAM_CONFIG.items() if not v.get("derived_from")]
            eps_params = [
                k for k, v in icon_eu_engine.EU_PARAM_CONFIG.items()
                if not v.get("derived_from") and v.get("eps_supported", True)
            ]
            print(f"[ICON-EU] Lade Lauf {run_id}Z (Det {det_step_h}h, EPS {eps_step_h}h/{eu_horizon}, gust_fast={gust_fast})…", flush=True)
            res = eu_eng.start_preload_job(
                run_id=run_id,
                scope="custom",
                custom_det=det_params,
                custom_eps=eps_params,
                det_step_h=det_step_h,
                eps_step_h=eps_step_h,
                eps_horizon=eu_horizon,
                gust_fast=gust_fast,
            )
            if not res.get("ok"):
                raise RuntimeError(res.get("error", "Start fehlgeschlagen"))
            _wait_engine_preload("ICON-EU", eu_eng)
            local_dir = eu_eng._run_dir(run_id)

        elif model == "aifs":
            assert aifs_eng is not None
            det_params = [k for k, v in aifs_engine.AIFS_PARAM_CONFIG.items() if not v.get("derived_from")]
            eps_params = [
                k for k, v in aifs_engine.AIFS_PARAM_CONFIG.items()
                if not v.get("derived_from") and v.get("eps_supported", True)
            ]
            print(f"[AIFS] Lade Lauf {run_id}Z (Det 6h, EPS {eps_step_h}h/{aifs_horizon})…", flush=True)
            res = aifs_eng.start_preload_job(
                run_id=run_id,
                scope="custom",
                custom_det=det_params,
                custom_eps=eps_params,
                det_step_h=6,
                eps_step_h=eps_step_h,
                eps_horizon=aifs_horizon,
            )
            if not res.get("ok"):
                raise RuntimeError(res.get("error", "Start fehlgeschlagen"))
            _wait_engine_preload("AIFS", aifs_eng)
            local_dir = aifs_eng._run_dir(run_id)

        elif model == "aicon":
            assert aicon_eng is not None
            det_params = [k for k, v in aicon_engine.AICON_PARAM_CONFIG.items() if not v.get("derived_from")]
            print(f"[AICON] Lade Lauf {run_id}Z (Det {det_step_h}h, alle Parameter)…", flush=True)
            res = aicon_eng.start_preload_job(
                run_id=run_id,
                scope="custom",
                custom_det=det_params,
                det_step_h=det_step_h,
            )
            if not res.get("ok"):
                raise RuntimeError(res.get("error", "Start fehlgeschlagen"))
            _wait_engine_preload("AICON", aicon_eng)
            local_dir = aicon_eng._run_dir(run_id)
        elif model == "ifs":
            assert ifs_eng is not None
            det_params = [k for k, v in ifs_engine.IFS_PARAM_CONFIG.items() if not v.get("derived_from")]
            eps_params = [
                k for k, v in ifs_engine.IFS_PARAM_CONFIG.items()
                if not v.get("derived_from") and v.get("eps_supported", True)
            ]
            print(
                f"[IFS] Lade Lauf {run_id}Z (Det {det_step_h}h, EPS {eps_step_h}h/{ifs_horizon}, Böen ≤{ifs_gust_horizon}, gust_fast={gust_fast})…",
                flush=True,
            )
            res = ifs_eng.start_preload_job(
                run_id=run_id,
                scope="custom",
                custom_det=det_params,
                custom_eps=eps_params,
                det_step_h=det_step_h,
                eps_step_h=eps_step_h,
                eps_horizon=ifs_horizon,
                gust_horizon=ifs_gust_horizon,
                gust_fast=gust_fast,
            )
            if not res.get("ok"):
                raise RuntimeError(res.get("error", "Start fehlgeschlagen"))
            _wait_engine_preload("IFS", ifs_eng)
            local_dir = ifs_eng._run_dir(run_id)
        else:
            raise ValueError(f"Unbekanntes Modell: {model}")

        size_mb, n_files = _dir_stats(local_dir)
        dl_s = round(time.time() - t0, 1)
        print(f"[{model.upper()}] Fertig geladen: {n_files} Dateien ({size_mb} MB) in {dl_s} s.", flush=True)

        tags: List[str] = [f"{size_mb} MB"]
        if is_backfill:
            tags.append("backfill")

        if not dry_run:
            raw_size_mb = size_mb
            t_pack = time.time()
            tar_tmp, archive_fmt, tar_mb, tar_files = _pack_run_archive(local_dir, local_dir.parent, slug)
            pack_s = time.time() - t_pack
            size_mb = tar_mb
            n_files = tar_files
            tags[0] = f"{size_mb} MB"
            remote_name = _archive_filename(slug, archive_fmt)
            remote_tar = f"{rclone_remote.rstrip('/')}/cache/{model}/{remote_name}"
            print(
                f"[{model.upper()}] Gepackt als .{archive_fmt} ({size_mb} MB statt {raw_size_mb} MB) in {pack_s:.1f} s.",
                flush=True,
            )
            # Lokales Verzeichnis sofort freigeben, sobald Archiv fertig ist (Upload läuft gepipelined im Hintergrund)
            if cleanup_local_after_upload and local_dir.exists():
                shutil.rmtree(local_dir, ignore_errors=True)

            entry = {
                "run_id": run_id,
                "slug": slug,
                "format": archive_fmt,
                "size_mb": size_mb,
                "files": n_files,
                "det_step_h": 6 if model == "aifs" else (d2_det_step_h if model == "icon_d2" else det_step_h),
                "eps_step_h": 0 if model == "aicon" else (d2_eps_step_h if model == "icon_d2" else eps_step_h),
                "gust_fast": bool(gust_fast) if model in ("icon_d2", "icon_eu", "ifs") else False,
                "updated_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "status": "complete",
            }
            upload_queue.put(
                {
                    "tar_tmp": tar_tmp,
                    "remote_tar": remote_tar,
                    "model": model,
                    "slug": slug,
                    "archive_fmt": archive_fmt,
                    "size_mb": size_mb,
                    "entry": entry,
                    "tags": tags,
                    "is_backfill": is_backfill,
                }
            )
        else:
            tags.append("dry-run")
            with manifest_lock:
                summary["uploaded"].append(f"{model}/{slug} ({', '.join(tags)})")

    def _process_model(model: str) -> None:
        try:
            if model == "icon_d2":
                assert d2_eng is not None
                avail = d2_eng.list_complete_runs(force=True, limit=8)
                allowed_cycles = d2_cycles if d2_cycles else cycles
                depth = d2_backfill_depth
                label = "ICON-D2"
                empty_msg = "Kein vollständiger ICON-D2-Lauf gefunden."
            elif model == "icon_eu":
                assert eu_eng is not None
                avail = eu_eng.list_complete_runs(force=True, limit=8)
                allowed_cycles = cycles
                depth = backfill_depth
                label = "ICON-EU"
                empty_msg = "Kein vollständiger ICON-EU-Lauf gefunden."
            elif model == "aifs":
                assert aifs_eng is not None
                avail = aifs_eng.list_complete_runs(force=True, limit=6)
                allowed_cycles = cycles
                depth = backfill_depth
                label = "AIFS"
                empty_msg = "Kein vollständiger ECMWF-AIFS-Lauf gefunden."
            elif model == "aicon":
                assert aicon_eng is not None
                avail = aicon_eng.list_complete_runs(force=True, limit=6)
                allowed_cycles = cycles
                depth = backfill_depth
                label = "AICON"
                empty_msg = "Kein vollständiger DWD-AICON-Lauf gefunden."
            elif model == "ifs":
                assert ifs_eng is not None
                avail = ifs_eng.list_complete_runs(force=True, limit=6)
                allowed_cycles = cycles
                depth = backfill_depth
                label = "IFS"
                empty_msg = "Kein vollständiger ECMWF-IFS-Lauf gefunden."
            else:
                raise ValueError(f"Unbekanntes Modell: {model}")

            window = 1 if force else min(1 + max(0, depth), max(1, keep_runs_per_model))
            candidates = select_target_cycle_runs(avail, allowed_cycles, max_runs=window)
            if not candidates:
                raise RuntimeError(empty_msg)

            uploads_done = 0
            max_uploads_per_model = 2
            for idx, run_id in enumerate(candidates):
                is_backfill = idx > 0
                slug = icon_d2_engine.run_to_slug(run_id)
                if _is_already_uploaded(model, slug) and not (force and idx == 0):
                    if not is_backfill:
                        print(f"[{label}] Lauf {run_id}Z bereits im Cloud-Cache -> übersprungen.", flush=True)
                        with manifest_lock:
                            summary["skipped"].append(f"{model}/{slug}")
                    continue

                if is_backfill:
                    if uploads_done >= max_uploads_per_model:
                        break
                    if (time.time() - t_start) >= backfill_time_budget_s:
                        print(
                            f"[{label}] Backfill {run_id}Z auf nächsten Lauf verschoben (Zeitbudget).",
                            flush=True,
                        )
                        break
                    print(
                        f"[{label}] Lücken-Füller (Backfill): fehlenden Vorgänger-Lauf {run_id}Z nachladen…",
                        flush=True,
                    )

                try:
                    _download_and_upload_run(model, run_id, is_backfill=is_backfill)
                    uploads_done += 1
                except Exception as exc:
                    if is_backfill:
                        print(
                            f"[{label}] Hinweis: Backfill {run_id}Z übersprungen ({exc})",
                            flush=True,
                        )
                        with manifest_lock:
                            summary["backfill_errors"].append(f"{model}/{slug}: {exc}")
                    else:
                        raise
        except Exception as exc:
            print(f"[{model.upper()}] FEHLER: {exc}", file=sys.stderr, flush=True)
            with manifest_lock:
                summary["errors"].append(f"{model}: {exc}")

    # DWD-Strang (seriell gegen DWD-Throttling) und ECMWF-Strang (parallel!)
    dwd_models = [m for m in models if m in ("icon_d2", "icon_eu", "aicon")]
    ecmwf_models = [m for m in models if m in ("aifs", "ifs")]

    def _run_seq(mlist: Sequence[str]) -> None:
        for m in mlist:
            _process_model(m)

    threads: List[threading.Thread] = []
    if dwd_models:
        threads.append(threading.Thread(target=_run_seq, args=(dwd_models,), daemon=False))
    if ecmwf_models:
        threads.append(threading.Thread(target=_run_seq, args=(ecmwf_models,), daemon=False))

    for th in threads:
        th.start()
    for th in threads:
        th.join()

    # Auf laufende Hintergrund-Uploads warten, bevor Altdaten bereinigt werden
    if uploader_thread is not None:
        upload_queue.put(None)
        upload_queue.join()
        uploader_thread.join()

    # Altdaten auf Google Drive bereinigen & finales Manifest sichern (darf Upload nie fehlschlagen lassen)
    if not dry_run:
        if manifest.get("_unverified"):
            print("[Cloud-Cleanup] Übersprungen, da Remote-Manifest unverified ist.", flush=True)
            summary["removed"] = []
        else:
            try:
                removed = prune_remote_runs(
                    rclone_remote,
                    manifest,
                    keep_runs_per_model=keep_runs_per_model,
                    max_drive_gb=max_drive_gb,
                    dry_run=dry_run,
                )
                if removed:
                    with manifest_upload_lock:
                        save_remote_manifest(rclone_remote, manifest)
                summary["removed"] = removed
            except Exception as exc:
                print(f"[Cloud-Cleanup] Warnung (Upload bleibt erfolgreich): {exc}", file=sys.stderr, flush=True)
                summary["removed"] = []

    if os.environ.get("GITHUB_ACTIONS") == "true":
        for err in summary.get("errors", []):
            print(f"::warning::Cloud-Preload Fehler: {err}", flush=True)
        for err in summary.get("backfill_errors", []):
            print(f"::warning::Cloud-Preload Backfill-Hinweis: {err}", flush=True)

    summary["elapsed_s"] = round(time.time() - t_start, 1)
    print(f"\n[Cloud-Preload] Abgeschlossen in {summary['elapsed_s']} s: {json.dumps(summary, ensure_ascii=False)}", flush=True)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Cloud-Preload-Worker für Google Drive (via rclone).")
    parser.add_argument("--rclone-remote", default=os.environ.get("RCLONE_REMOTE", "gdrive:ForecastCache"))
    parser.add_argument("--models", default="icon_eu,aicon,icon_d2,aifs,ifs", help="Komma-getrennte Modellliste.")
    parser.add_argument("--cycles", default="00,06,12,18", help="Erlaubte UTC-Laufstunden für EU/AIFS/AICON/IFS (Standard: 00,06,12,18).")
    parser.add_argument("--d2-cycles", default="00,03,06,09,12,15,18,21", help="Erlaubte UTC-Laufstunden für ICON-D2 (Standard: alle 3h).")
    parser.add_argument("--det-step", type=int, default=3)
    parser.add_argument("--eps-step", type=int, default=6)
    parser.add_argument("--d2-det-step", type=int, default=1, help="ICON-D2 Det-Schrittweite (Standard: 1h).")
    parser.add_argument("--d2-eps-step", type=int, default=3, help="ICON-D2 EPS-Schrittweite (Standard: 3h).")
    parser.add_argument("--eu-horizon", default="120h")
    parser.add_argument("--aifs-horizon", default="180h")
    parser.add_argument("--ifs-horizon", default="240h")
    parser.add_argument("--ifs-gust-horizon", default="180h")
    parser.add_argument("--exact-gust", action="store_true", help="Exakte 1h-Böen statt 2h-Schnellmodus laden.")
    parser.add_argument("--keep-runs", type=int, default=6, help="Anzahl Läufe pro Modell auf Google Drive.")
    parser.add_argument("--max-drive-gb", type=float, default=24.0, help="Maximaler Speicher auf Google Drive in GB.")
    parser.add_argument("--backfill-depth", type=int, default=1, help="Anzahl älterer Vorgänger-Läufe für EU/AIFS/AICON zum Nachladen (Standard: 1).")
    parser.add_argument("--d2-backfill-depth", type=int, default=2, help="Anzahl älterer Vorgänger-Läufe für ICON-D2 zum Nachladen (Standard: 2).")
    parser.add_argument("--force", action="store_true", help="Auch bereits vorhandene Läufe neu hochladen.")
    parser.add_argument("--dry-run", action="store_true", help="Nur laden, nichts per rclone hochladen.")
    parser.add_argument("--keep-local", action="store_true", help="Lokale Dateien nach Upload nicht löschen.")
    parser.add_argument("--check-only", action="store_true", help="Nur stdlib-Pre-Check (Exit 10 = nichts zu tun, 0 = Arbeit nötig).")
    args = parser.parse_args()

    models = [m.strip() for m in args.models.split(",") if m.strip() in ALL_MODELS]
    cycles = [int(c.strip()) for c in args.cycles.split(",") if c.strip().isdigit()]
    d2_cycles = [int(c.strip()) for c in args.d2_cycles.split(",") if c.strip().isdigit()]
    if not models:
        print("Keine gültigen Modelle angegeben.", file=sys.stderr)
        return 2
    if not cycles:
        cycles = [0, 6, 12, 18]
    if not d2_cycles:
        d2_cycles = [0, 3, 6, 9, 12, 15, 18, 21]

    if args.check_only:
        return run_check_only(
            rclone_remote=args.rclone_remote,
            models=models,
            cycles=cycles,
            d2_cycles=d2_cycles,
            keep_runs_per_model=args.keep_runs,
            backfill_depth=args.backfill_depth,
            d2_backfill_depth=args.d2_backfill_depth,
            force=args.force,
        )

    res = run_cloud_preload(
        base_dir=SCRIPT_DIR,
        rclone_remote=args.rclone_remote,
        models=models,
        cycles=cycles,
        d2_cycles=d2_cycles,
        det_step_h=args.det_step,
        eps_step_h=args.eps_step,
        d2_det_step_h=args.d2_det_step,
        d2_eps_step_h=args.d2_eps_step,
        eu_horizon=args.eu_horizon,
        aifs_horizon=args.aifs_horizon,
        ifs_horizon=args.ifs_horizon,
        ifs_gust_horizon=args.ifs_gust_horizon,
        gust_fast=not args.exact_gust,
        keep_runs_per_model=args.keep_runs,
        max_drive_gb=args.max_drive_gb,
        backfill_depth=args.backfill_depth,
        d2_backfill_depth=args.d2_backfill_depth,
        force=args.force,
        dry_run=args.dry_run,
        cleanup_local_after_upload=not args.keep_local,
    )
    # Multiprocessing-Pool sauber schließen und sofort beenden (verhindert Exit-Hänger auf Linux)
    try:
        import grib_mp_worker

        grib_mp_worker._shutdown_decode_pool()
    except Exception:
        pass
    sys.stdout.flush()
    sys.stderr.flush()
    # Fehler ehrlich als Exit 1 melden, wenn Fehler auftraten und kein einziger Lauf neu hochgeladen wurde
    rc = 1 if (res["errors"] and not res["uploaded"]) else 0
    os._exit(rc)


if __name__ == "__main__":
    raise SystemExit(main())
