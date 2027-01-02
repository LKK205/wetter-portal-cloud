#!/usr/bin/env python3
"""
Leichtgewichtiger Multiprocessing-GRIB2-Decoder (GIL-frei, Mac-schonend).

Bewusst als eigenständiges Modul ohne matplotlib/scipy/Pillow-Imports gehalten,
damit macOS-'spawn'-Worker in ~150 ms starten und nur ~25 MB RAM belegen.
Nutzt maximal 4 Worker mit reduzierter CPU-Priorität (os.nice(10)) und fällt
bei Fehlern automatisch auf In-Process-Dekodierung zurück.
"""

from __future__ import annotations

import os

# BLAS/OpenMP-Threads zwingend VOR dem numpy-Import auf 1 begrenzen (wichtig für macOS spawn!)
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")
os.environ.setdefault("VECLIB_MAXIMUM_THREADS", "1")

import atexit
import bz2
import concurrent.futures
import contextlib
import multiprocessing
import struct
import threading
import time
from typing import Dict, Iterator, List, Optional, Sequence, Tuple

import eccodes
import numpy as np

_IS_CI = bool(os.environ.get("CI") or os.environ.get("GITHUB_ACTIONS"))
GRIB_MP_WORKERS = (
    min(4, max(2, os.cpu_count() or 4))
    if _IS_CI
    else min(4, max(2, (os.cpu_count() or 4) // 2))
)
POOL_IDLE_TIMEOUT_S = 90.0
_MP_COOLDOWN_S = 60.0

_POOL_LOCK = threading.Lock()
_POOL: Optional[concurrent.futures.ProcessPoolExecutor] = None
_ACTIVE_TASKS = 0
_IDLE_TIMER: Optional[threading.Timer] = None
_MP_DISABLED_UNTIL = 0.0

# Worker-seitiger Cache für (idx_grid, valid_mask), spart wiederholtes Multi-MB-Pickling über IPC
_WORKER_GRID_CACHE: Dict[Tuple[str, str, str], Tuple[np.ndarray, np.ndarray]] = {}


def _worker_init() -> None:
    os.environ["OMP_NUM_THREADS"] = "1"
    os.environ["OPENBLAS_NUM_THREADS"] = "1"
    os.environ["MKL_NUM_THREADS"] = "1"
    os.environ["VECLIB_MAXIMUM_THREADS"] = "1"
    try:
        os.nice(10)
    except Exception:
        pass


def _resolve_worker_grid(
    idx_grid: Optional[np.ndarray],
    valid_mask: Optional[np.ndarray],
    grid_cache_path: Optional[str] = None,
    idx_key: str = "idx",
    valid_key: str = "valid",
) -> Tuple[np.ndarray, np.ndarray]:
    if grid_cache_path:
        ck = (grid_cache_path, idx_key, valid_key)
        hit = _WORKER_GRID_CACHE.get(ck)
        if hit is not None:
            return hit
        if os.path.isfile(grid_cache_path):
            try:
                with np.load(grid_cache_path) as z:
                    ig = np.asarray(z[idx_key], dtype=np.int32)
                    vm = np.asarray(z[valid_key], dtype=bool)
                _WORKER_GRID_CACHE[ck] = (ig, vm)
                return ig, vm
            except Exception:
                pass
    if idx_grid is None or valid_mask is None:
        raise ValueError("Weder grid_cache_path noch (idx_grid, valid_mask) verfügbar.")
    return idx_grid, valid_mask


def _cancel_idle_timer_locked() -> None:
    global _IDLE_TIMER
    timer = _IDLE_TIMER
    _IDLE_TIMER = None
    if timer is not None:
        try:
            timer.cancel()
        except Exception:
            pass


def _shutdown_pool_bg(pool: concurrent.futures.ProcessPoolExecutor) -> None:
    def _close() -> None:
        try:
            pool.shutdown(wait=True, cancel_futures=True)
        except TypeError:
            pool.shutdown(wait=True)
        except Exception:
            pass

    th = threading.Thread(target=_close, daemon=True)
    th.start()


def _shutdown_if_idle() -> None:
    global _POOL, _IDLE_TIMER
    with _POOL_LOCK:
        _IDLE_TIMER = None
        if _ACTIVE_TASKS > 0 or _POOL is None:
            return
        pool = _POOL
        _POOL = None
    _shutdown_pool_bg(pool)


def _schedule_idle_shutdown_locked() -> None:
    global _IDLE_TIMER
    _cancel_idle_timer_locked()
    if _POOL is None or _ACTIVE_TASKS > 0:
        return
    timer = threading.Timer(POOL_IDLE_TIMEOUT_S, _shutdown_if_idle)
    timer.daemon = True
    _IDLE_TIMER = timer
    timer.start()


def _shutdown_decode_pool() -> None:
    global _POOL
    with _POOL_LOCK:
        _cancel_idle_timer_locked()
        pool = _POOL
        _POOL = None
    if pool is not None:
        try:
            pool.shutdown(wait=True, cancel_futures=True)
        except TypeError:
            pool.shutdown(wait=True)
        except Exception:
            pass


def shutdown_decode_pool() -> None:
    """Beendet den GRIB2-Worker-Pool sofort und bricht einen laufenden Idle-Timer ab."""
    _shutdown_decode_pool()


atexit.register(_shutdown_decode_pool)


def _get_or_create_pool_locked() -> Optional[concurrent.futures.ProcessPoolExecutor]:
    global _POOL, _MP_DISABLED_UNTIL
    if GRIB_MP_WORKERS <= 1 or time.time() < _MP_DISABLED_UNTIL:
        return None
    if _POOL is None:
        try:
            ctx = multiprocessing.get_context("spawn")
            _POOL = concurrent.futures.ProcessPoolExecutor(
                max_workers=GRIB_MP_WORKERS,
                mp_context=ctx,
                initializer=_worker_init,
            )
        except Exception:
            _MP_DISABLED_UNTIL = time.time() + _MP_COOLDOWN_S
            _POOL = None
    return _POOL


def get_decode_pool() -> Optional[concurrent.futures.ProcessPoolExecutor]:
    with _POOL_LOCK:
        _cancel_idle_timer_locked()
        pool = _get_or_create_pool_locked()
        if pool is not None and _ACTIVE_TASKS == 0:
            _schedule_idle_shutdown_locked()
        return pool


@contextlib.contextmanager
def _acquire_decode_pool() -> Iterator[Optional[concurrent.futures.ProcessPoolExecutor]]:
    global _ACTIVE_TASKS
    pool: Optional[concurrent.futures.ProcessPoolExecutor]
    acquired = False
    with _POOL_LOCK:
        _cancel_idle_timer_locked()
        pool = _get_or_create_pool_locked()
        if pool is not None:
            _ACTIVE_TASKS += 1
            acquired = True
    try:
        yield pool
    finally:
        if acquired:
            with _POOL_LOCK:
                _ACTIVE_TASKS = max(0, _ACTIVE_TASKS - 1)
                if _ACTIVE_TASKS == 0:
                    _schedule_idle_shutdown_locked()


def _reset_broken_pool() -> None:
    global _POOL, _MP_DISABLED_UNTIL
    with _POOL_LOCK:
        _cancel_idle_timer_locked()
        old = _POOL
        _POOL = None
        _MP_DISABLED_UNTIL = time.time() + _MP_COOLDOWN_S
    if old is not None:
        _shutdown_pool_bg(old)


def _wait_futures_cancellable(
    futs: Sequence[concurrent.futures.Future],
    cancel_event: Optional[threading.Event] = None,
) -> List:
    if cancel_event is None:
        try:
            return [f.result() for f in futs]
        except Exception:
            for f in futs:
                f.cancel()
            raise

    pending = set(futs)
    wake = threading.Event()

    def _on_done(_fut: concurrent.futures.Future) -> None:
        wake.set()

    for f in futs:
        f.add_done_callback(_on_done)

    try:
        while pending:
            if cancel_event.is_set():
                for f in pending:
                    f.cancel()
                raise InterruptedError("Preload abgebrochen")
            done = {f for f in pending if f.done()}
            if done:
                pending -= done
                for f in done:
                    # Löst sofort bei erstem Fehler aus
                    if f.exception() is not None:
                        for p in pending:
                            p.cancel()
                        raise f.exception()  # type: ignore[misc]
                continue
            wake.clear()
            # Nach clear() nochmal prüfen gegen Race zwischen done-Callback und clear
            if any(f.done() for f in pending):
                continue
            wake.wait(timeout=0.35)
        return [f.result() for f in futs]
    except BaseException:
        for f in pending:
            f.cancel()
        raise


def split_grib2_messages(buf: bytes) -> List[bytes]:
    """Zerlegt einen GRIB2-Puffer anhand der Section-0-Längenfelder in Einzelnachrichten."""
    msgs: List[bytes] = []
    n = len(buf)
    pos = 0
    while pos < n:
        idx = buf.find(b"GRIB", pos)
        if idx < 0 or idx + 16 > n:
            break
        edition = buf[idx + 7]
        if edition != 2:
            pos = idx + 4
            continue
        msg_len = struct.unpack(">Q", buf[idx + 8 : idx + 16])[0]
        if msg_len < 16 or idx + msg_len > n:
            break
        end = idx + msg_len
        if buf[end - 4 : end] != b"7777":
            pos = idx + 4
            continue
        msgs.append(buf[idx:end])
        pos = end
    return msgs


def _decode_dwd_messages_regrid(
    messages: Sequence[bytes],
    idx_grid: Optional[np.ndarray],
    valid_mask: Optional[np.ndarray],
    expected_grid_size: int,
    grid_cache_path: Optional[str] = None,
    idx_key: str = "idx",
    valid_key: str = "valid",
) -> List[Tuple[int, np.ndarray]]:
    """Dekodiert eine Liste von GRIB2-Nachrichten und regriddet direkt auf (NY, NX) float32."""
    ig, vm = _resolve_worker_grid(idx_grid, valid_mask, grid_cache_path, idx_key, valid_key)
    out: List[Tuple[int, np.ndarray]] = []
    min_grid_size = int(ig.max()) + 1 if ig.size > 0 else 0
    inv_vm = ~vm
    for raw in messages:
        gid = eccodes.codes_new_from_message(raw)
        try:
            try:
                pnum = int(eccodes.codes_get_long(gid, "perturbationNumber"))
            except Exception:
                pnum = 0
            has_bitmap = False
            mv = 9999.0
            try:
                has_bitmap = eccodes.codes_get_long(gid, "bitmapPresent") != 0
                if has_bitmap:
                    mv = float(eccodes.codes_get_double(gid, "missingValue"))
            except Exception:
                has_bitmap = False

            vals = np.asarray(eccodes.codes_get_values(gid))
            if vals.size < min_grid_size:
                raise ValueError(
                    f"GRIB2-Gitter zu klein: {vals.size} < {min_grid_size}"
                )
            if expected_grid_size > 0 and vals.size != expected_grid_size:
                raise ValueError(
                    f"GRIB2-Gittergröße passt nicht: {vals.size} != {expected_grid_size}"
                )
            # Erst auf Zielgitter slicen, dann float32 + Missing-Masking in-place
            reg = vals[ig].astype(np.float32)
            if has_bitmap:
                reg[reg == np.float32(mv)] = np.nan
            if np.any(inv_vm):
                reg[inv_vm] = np.nan
            out.append((pnum, reg))
        finally:
            eccodes.codes_release(gid)
    return out


def _assemble_member_stack(
    decoded: Sequence[Tuple[int, np.ndarray]],
    expected_members: int,
    shape_2d: Tuple[int, int],
) -> np.ndarray:
    ny, nx = shape_2d
    stack = np.full((expected_members, ny, nx), np.nan, dtype=np.float32)
    by_pnum: Dict[int, np.ndarray] = {}
    for pnum, arr in decoded:
        if 1 <= pnum <= expected_members:
            by_pnum[pnum] = arr

    if len(by_pnum) == expected_members:
        for pnum in range(1, expected_members + 1):
            stack[pnum - 1] = by_pnum[pnum]
        return stack

    # Fallback: falls perturbationNumber fehlt/0 ist, aber exakt N Nachrichten vorliegen
    if len(decoded) == expected_members and all(pnum == 0 for pnum, _ in decoded):
        for i, (_pnum, arr) in enumerate(decoded):
            stack[i] = arr
        return stack

    raise ValueError(
        f"Unvollständige Multi-Member-GRIB2-Datei: {len(by_pnum)}/{expected_members} Member "
        f"(Nachrichten gesamt: {len(decoded)})"
    )


def _decode_bz2_bundle_regrid_worker(
    raw_bz2: bytes,
    idx_grid: Optional[np.ndarray],
    valid_mask: Optional[np.ndarray],
    expected_members: int,
    expected_grid_size: int,
    grid_cache_path: Optional[str] = None,
    idx_key: str = "idx",
    valid_key: str = "valid",
) -> np.ndarray:
    """Entpackt .grib2.bz2, dekodiert alle Member und regriddet in einem Worker-Prozess."""
    ig, vm = _resolve_worker_grid(idx_grid, valid_mask, grid_cache_path, idx_key, valid_key)
    raw_grib = bz2.decompress(raw_bz2)
    msgs = split_grib2_messages(raw_grib)
    if len(msgs) < expected_members:
        raise ValueError(
            f"Zu wenige GRIB2-Nachrichten im Bündel: {len(msgs)} < {expected_members}"
        )
    decoded = _decode_dwd_messages_regrid(msgs, ig, vm, expected_grid_size)
    return _assemble_member_stack(decoded, expected_members, ig.shape)


def decode_dwd_multi_member_bz2(
    raw_bz2: bytes,
    idx_grid: np.ndarray,
    valid_mask: np.ndarray,
    expected_members: int,
    expected_grid_size: int,
    use_mp: bool = True,
    split_across_workers: bool = True,
    grid_cache_path: Optional[str] = None,
    idx_key: str = "idx",
    valid_key: str = "valid",
    cancel_event: Optional[threading.Event] = None,
) -> np.ndarray:
    """Dekodiert eine einzelne DWD-Multi-Member-.grib2.bz2-Datei auf (M, NY, NX) float32."""
    if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError("Preload abgebrochen")

    pass_ig = None if grid_cache_path else idx_grid
    pass_vm = None if grid_cache_path else valid_mask

    if use_mp and not split_across_workers:
        with _acquire_decode_pool() as pool:
            if pool is not None:
                try:
                    fut = pool.submit(
                        _decode_bz2_bundle_regrid_worker,
                        raw_bz2,
                        pass_ig,
                        pass_vm,
                        expected_members,
                        expected_grid_size,
                        grid_cache_path,
                        idx_key,
                        valid_key,
                    )
                    return _wait_futures_cancellable([fut], cancel_event)[0]
                except (concurrent.futures.BrokenExecutor, OSError, PermissionError):
                    _reset_broken_pool()

    raw_grib = bz2.decompress(raw_bz2)
    msgs = split_grib2_messages(raw_grib)
    if len(msgs) < expected_members:
        raise ValueError(
            f"Zu wenige GRIB2-Nachrichten im Bündel: {len(msgs)} < {expected_members}"
        )

    if use_mp and len(msgs) >= 8:
        with _acquire_decode_pool() as pool:
            if pool is not None:
                n_chunks = min(GRIB_MP_WORKERS, len(msgs))
                chunks = [msgs[i::n_chunks] for i in range(n_chunks)]
                try:
                    futs = [
                        pool.submit(
                            _decode_dwd_messages_regrid,
                            ch,
                            pass_ig,
                            pass_vm,
                            expected_grid_size,
                            grid_cache_path,
                            idx_key,
                            valid_key,
                        )
                        for ch in chunks
                    ]
                    decoded: List[Tuple[int, np.ndarray]] = []
                    for part in _wait_futures_cancellable(futs, cancel_event):
                        decoded.extend(part)
                    return _assemble_member_stack(decoded, expected_members, idx_grid.shape)
                except (concurrent.futures.BrokenExecutor, OSError, PermissionError):
                    _reset_broken_pool()

    decoded = _decode_dwd_messages_regrid(msgs, idx_grid, valid_mask, expected_grid_size)
    return _assemble_member_stack(decoded, expected_members, idx_grid.shape)


def decode_dwd_multi_member_bz2_batch(
    bz2_list: Sequence[bytes],
    idx_grid: np.ndarray,
    valid_mask: np.ndarray,
    expected_members: int,
    expected_grid_size: int,
    use_mp: bool = True,
    grid_cache_path: Optional[str] = None,
    idx_key: str = "idx",
    valid_key: str = "valid",
    cancel_event: Optional[threading.Event] = None,
) -> List[np.ndarray]:
    """Dekodiert mehrere DWD-Multi-Member-.grib2.bz2-Dateien parallel über Worker-Prozesse."""
    if not bz2_list:
        return []
    if len(bz2_list) == 1:
        return [
            decode_dwd_multi_member_bz2(
                bz2_list[0],
                idx_grid,
                valid_mask,
                expected_members,
                expected_grid_size,
                use_mp=use_mp,
                split_across_workers=True,
                grid_cache_path=grid_cache_path,
                idx_key=idx_key,
                valid_key=valid_key,
                cancel_event=cancel_event,
            )
        ]

    pass_ig = None if grid_cache_path else idx_grid
    pass_vm = None if grid_cache_path else valid_mask

    if use_mp:
        with _acquire_decode_pool() as pool:
            if pool is not None:
                try:
                    futs = [
                        pool.submit(
                            _decode_bz2_bundle_regrid_worker,
                            blob,
                            pass_ig,
                            pass_vm,
                            expected_members,
                            expected_grid_size,
                            grid_cache_path,
                            idx_key,
                            valid_key,
                        )
                        for blob in bz2_list
                    ]
                    return _wait_futures_cancellable(futs, cancel_event)
                except (concurrent.futures.BrokenExecutor, OSError, PermissionError):
                    _reset_broken_pool()

    out: List[np.ndarray] = []
    for blob in bz2_list:
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Preload abgebrochen")
        out.append(
            _decode_bz2_bundle_regrid_worker(
                blob, idx_grid, valid_mask, expected_members, expected_grid_size
            )
        )
    return out


def _decode_aifs_europe_batch_worker(
    items: Sequence[Tuple[int, bytes]],
    aifs_lats: np.ndarray,
    aifs_lons: np.ndarray,
    return_units: bool = False,
) -> List[Any]:
    """Dekodiert eine Liste von (member_num, raw_grib2) direkt auf das Europa-Gitter.

    Slicet Europa vor dem float32-Cast und Missing-Masking (vermeidet globale float64-Kopien).
    """
    out: List[Any] = []
    for num, raw_bytes in items:
        gid = eccodes.codes_new_from_message(raw_bytes)
        try:
            ni = int(eccodes.codes_get_long(gid, "Ni"))
            nj = int(eccodes.codes_get_long(gid, "Nj"))
            lat0 = float(eccodes.codes_get_double(gid, "latitudeOfFirstGridPointInDegrees"))
            lat1 = float(eccodes.codes_get_double(gid, "latitudeOfLastGridPointInDegrees"))
            lon0 = float(eccodes.codes_get_double(gid, "longitudeOfFirstGridPointInDegrees"))
            dlat = float(eccodes.codes_get_double(gid, "jDirectionIncrementInDegrees"))
            dlon = float(eccodes.codes_get_double(gid, "iDirectionIncrementInDegrees"))
            units = ""
            if return_units:
                try:
                    units = str(eccodes.codes_get_string(gid, "units") or "")
                except Exception:
                    units = ""
            has_bitmap = False
            missing_val = 9999.0
            try:
                has_bitmap = eccodes.codes_get_long(gid, "bitmapPresent") != 0
                if has_bitmap:
                    missing_val = float(eccodes.codes_get_double(gid, "missingValue"))
            except Exception:
                has_bitmap = False

            arr2d = np.asarray(eccodes.codes_get_values(gid)).reshape(nj, ni)

            if lat0 >= lat1:
                r_frac = (lat0 - aifs_lats) / dlat
            else:
                r_frac = (aifs_lats - lat0) / dlat
            r_frac = np.clip(r_frac, 0.0, float(nj - 1))
            r_lo = np.floor(r_frac).astype(np.int32)
            r_hi = np.minimum(nj - 1, r_lo + 1)
            w_hi = (r_frac - r_lo).astype(np.float32)[:, None]
            w_lo = np.float32(1.0) - w_hi

            c_frac = ((aifs_lons - lon0) % 360.0) / dlon
            c_idx = np.round(c_frac).astype(np.int32) % ni

            # Erst Europa-Ausschnitt slicen, dann float32 & Missing-Masking in-place
            row_lo = arr2d[r_lo[:, None], c_idx[None, :]].astype(np.float32)
            row_hi = arr2d[r_hi[:, None], c_idx[None, :]].astype(np.float32)
            if has_bitmap:
                mv32 = np.float32(missing_val)
                row_lo[row_lo == mv32] = np.nan
                row_hi[row_hi == mv32] = np.nan
            arr_eu = (w_lo * row_lo + w_hi * row_hi).astype(np.float32)
            if return_units:
                out.append((num, arr_eu, units))
            else:
                out.append((num, arr_eu))
        finally:
            eccodes.codes_release(gid)
    return out


def decode_aifs_messages_parallel(
    items: Sequence[Tuple[int, bytes]],
    aifs_lats: np.ndarray,
    aifs_lons: np.ndarray,
    use_mp: bool = True,
    return_units: bool = False,
    cancel_event: Optional[threading.Event] = None,
) -> List[Any]:
    """Dekodiert ECMWF/AIFS-EPS-GRIB2-Nachrichten über den Worker-Pool (GIL-frei)."""
    if not items:
        return []
    if use_mp and len(items) >= 2:
        with _acquire_decode_pool() as pool:
            if pool is not None:
                try:
                    if len(items) < 4:
                        fut = pool.submit(
                            _decode_aifs_europe_batch_worker,
                            list(items),
                            aifs_lats,
                            aifs_lons,
                            return_units,
                        )
                        return _wait_futures_cancellable([fut], cancel_event)
                    n_chunks = min(GRIB_MP_WORKERS, max(1, len(items) // 2))
                    chunks = [items[i::n_chunks] for i in range(n_chunks)]
                    futs = [
                        pool.submit(
                            _decode_aifs_europe_batch_worker,
                            ch,
                            aifs_lats,
                            aifs_lons,
                            return_units,
                        )
                        for ch in chunks
                    ]
                    out: List[Any] = []
                    for part in _wait_futures_cancellable(futs, cancel_event):
                        out.extend(part)
                    return out
                except (concurrent.futures.BrokenExecutor, OSError, PermissionError):
                    _reset_broken_pool()
    return _decode_aifs_europe_batch_worker(items, aifs_lats, aifs_lons, return_units=return_units)
