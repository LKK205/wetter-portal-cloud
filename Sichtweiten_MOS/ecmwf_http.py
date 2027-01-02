#!/usr/bin/env python3
"""
Gemeinsamer HTTP-Mirror-Client für ECMWF Open Data (AIFS & IFS).

Bündelt:
  - Gepooltes HTTP/1.1 Keep-Alive via urllib3 (vermeidet tausende TLS-Handshakes)
  - Verbindliche HTTP-206- und Byte-Längen-Prüfung bei Range-Requests
  - Streaming mit sofortigem Abbruch via cancel_event
  - Synchronisierten Mirror-Cooldown mit jittered Backoff & Retry-After
  - Gap-tolerantes Range-Coalescing & Multi-Variable-Batching für GRIB2-Dateien
"""

from __future__ import annotations

import random
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

try:
    import urllib3

    _HAS_URLLIB3 = True
except ImportError:
    urllib3 = None  # type: ignore[assignment]
    _HAS_URLLIB3 = False


def coalesce_ranges(
    items: Sequence[Tuple[Any, int, int]],
    max_gap: int = 65536,
    max_chunk: int = 4 * 1024 * 1024,
) -> List[Tuple[int, int, List[Tuple[Any, int, int]]]]:
    """Fasst nach Offset sortierte (key, offset, length)-Einträge zu Range-Chunks zusammen.

    Lücken bis `max_gap` Bytes (Standard: 64 KiB) werden überbrückt, damit auch
    nicht exakt lückenlose Member-/Variablenblöcke in wenigen HTTP-Requests landen.
    """
    if not items:
        return []
    ordered = sorted(items, key=lambda x: (int(x[1]), int(x[2])))
    chunks: List[Tuple[int, int, List[Tuple[Any, int, int]]]] = []
    cur_start = int(ordered[0][1])
    cur_end = cur_start + int(ordered[0][2]) - 1
    cur_items: List[Tuple[Any, int, int]] = [(ordered[0][0], int(ordered[0][1]), int(ordered[0][2]))]
    for key, off_raw, ln_raw in ordered[1:]:
        off = int(off_raw)
        ln = int(ln_raw)
        if ln <= 0:
            continue
        end = off + ln - 1
        gap = off - (cur_end + 1)
        new_span = max(cur_end, end) - cur_start + 1
        if gap <= max_gap and new_span <= max_chunk:
            cur_end = max(cur_end, end)
            cur_items.append((key, off, ln))
        else:
            chunks.append((cur_start, cur_end, cur_items))
            cur_start = off
            cur_end = end
            cur_items = [(key, off, ln)]
    chunks.append((cur_start, cur_end, cur_items))
    return chunks


def _parse_retry_after(headers: Any) -> Optional[float]:
    if not headers:
        return None
    raw = headers.get("Retry-After")
    if not raw:
        return None
    try:
        return max(0.2, min(15.0, float(str(raw).strip())))
    except (TypeError, ValueError):
        return None


class EcmwfMirrorClient:
    """Thread-sicherer Mirror-HTTP-Client mit Keep-Alive-Pool und Cooldown."""

    def __init__(
        self,
        mirrors: Sequence[str],
        user_agent: str,
        label: str = "ECMWF",
        maxsize: int = 36,
        num_pools: int = 6,
    ) -> None:
        self.mirrors = tuple(m.rstrip("/") + "/" for m in mirrors)
        self.user_agent = user_agent
        self.label = label
        self._lock = threading.Lock()
        self._preferred_idx = 0
        self._cooldown_until: List[float] = [0.0] * len(self.mirrors)
        self._pool = (
            urllib3.PoolManager(
                num_pools=num_pools,
                maxsize=maxsize,
                retries=False,
                headers={"User-Agent": user_agent},
            )
            if _HAS_URLLIB3 and urllib3 is not None
            else None
        )

    def ordered_mirrors(self) -> List[Tuple[int, str]]:
        now = time.time()
        with self._lock:
            pref = self._preferred_idx % len(self.mirrors)
            cd = list(self._cooldown_until)
        healthy: List[Tuple[int, str]] = []
        cooling: List[Tuple[int, str]] = []
        indices = [pref] + [i for i in range(len(self.mirrors)) if i != pref]
        for i in indices:
            pair = (i, self.mirrors[i])
            if cd[i] <= now:
                healthy.append(pair)
            else:
                cooling.append(pair)
        return healthy + cooling

    def _mark_success(self, m_idx: int) -> None:
        with self._lock:
            self._preferred_idx = m_idx
            self._cooldown_until[m_idx] = 0.0

    def _mark_cooldown(self, m_idx: int, seconds: float = 25.0) -> None:
        with self._lock:
            self._cooldown_until[m_idx] = max(self._cooldown_until[m_idx], time.time() + seconds)

    def _sleep_cancellable(
        self,
        delay: float,
        cancel_event: Optional[threading.Event],
    ) -> None:
        jitter = delay * random.uniform(0.75, 1.25)
        if cancel_event is not None:
            if cancel_event.wait(jitter):
                raise InterruptedError("Preload abgebrochen")
        else:
            time.sleep(jitter)

    def fetch(
        self,
        rel_path: str,
        byte_range: Optional[Tuple[int, int]] = None,
        timeout: int = 30,
        retries: int = 3,
        cancel_event: Optional[threading.Event] = None,
    ) -> bytes:
        last_err: Optional[Exception] = None
        max_rounds = 2 if byte_range is not None else 1
        expected_len = (byte_range[1] - byte_range[0] + 1) if byte_range is not None else None
        decode_body = byte_range is None
        accept_enc = "gzip, deflate" if byte_range is None else "identity"

        for round_idx in range(max_rounds):
            if round_idx > 0:
                self._sleep_cancellable(1.6 * round_idx, cancel_event)
            for m_idx, base_url in self.ordered_mirrors():
                url = base_url + rel_path.lstrip("/")
                headers: Dict[str, str] = {
                    "User-Agent": self.user_agent,
                    "Accept-Encoding": accept_enc,
                }
                if byte_range is not None:
                    headers["Range"] = f"bytes={byte_range[0]}-{byte_range[1]}"

                for attempt in range(retries):
                    if cancel_event is not None and cancel_event.is_set():
                        raise InterruptedError("Preload abgebrochen")
                    try:
                        if self._pool is not None and urllib3 is not None:
                            req_timeout = urllib3.Timeout(connect=5.0, read=float(timeout))
                            resp = self._pool.request(
                                "GET",
                                url,
                                headers=headers,
                                timeout=req_timeout,
                                preload_content=False,
                                decode_content=decode_body,
                            )
                            conn_released = False
                            try:
                                status = int(resp.status)
                                if status == 404:
                                    resp.drain_conn()
                                    resp.release_conn()
                                    conn_released = True
                                    last_err = urllib.error.HTTPError(url, 404, "Not Found", resp.headers, None)  # type: ignore[arg-type]
                                    break
                                if status in (400, 403, 410):
                                    resp.drain_conn()
                                    resp.release_conn()
                                    conn_released = True
                                    last_err = RuntimeError(f"HTTP {status} für {url}")
                                    self._mark_cooldown(m_idx, 30.0)
                                    break
                                if status == 429 or status >= 500:
                                    ra = _parse_retry_after(resp.headers)
                                    resp.drain_conn()
                                    resp.release_conn()
                                    conn_released = True
                                    last_err = RuntimeError(f"HTTP {status} für {url}")
                                    if status == 429 or status == 503:
                                        self._mark_cooldown(m_idx, ra or 12.0)
                                    if attempt < retries - 1:
                                        self._sleep_cancellable(ra if ra is not None else 0.45 * (attempt + 1), cancel_event)
                                        continue
                                    self._mark_cooldown(m_idx, 20.0)
                                    break
                                if byte_range is not None:
                                    if status != 206:
                                        # Verhindert Download einer kompletten 150-400-MB-GRIB2-Datei bei ignoriertem Range-Header
                                        resp.close()
                                        conn_released = True
                                        last_err = RuntimeError(f"Range nicht unterstützt (HTTP {status} statt 206) für {url}")
                                        self._mark_cooldown(m_idx, 30.0)
                                        break
                                    content_range = str(resp.headers.get("Content-Range") or "")
                                    if content_range and content_range.startswith("bytes "):
                                        rng_part = content_range[6:].split("/", 1)[0].strip()
                                        if "-" in rng_part:
                                            got_start_s = rng_part.split("-", 1)[0].strip()
                                            if got_start_s.isdigit() and int(got_start_s) != byte_range[0]:
                                                resp.close()
                                                conn_released = True
                                                last_err = RuntimeError(
                                                    f"Falscher Content-Range-Start ({got_start_s} != {byte_range[0]}) für {url}"
                                                )
                                                break
                                elif status >= 300:
                                    resp.drain_conn()
                                    resp.release_conn()
                                    conn_released = True
                                    last_err = RuntimeError(f"HTTP {status} für {url}")
                                    break

                                chunks: List[bytes] = []
                                got_len = 0
                                for chunk in resp.stream(65536, decode_content=decode_body):
                                    if cancel_event is not None and cancel_event.is_set():
                                        raise InterruptedError("Preload abgebrochen")
                                    if chunk:
                                        chunks.append(chunk)
                                        got_len += len(chunk)
                                resp.release_conn()
                                conn_released = True

                                if expected_len is not None and got_len != expected_len:
                                    last_err = RuntimeError(
                                        f"Unvollständiger Range-Response ({got_len}/{expected_len} Bytes) für {url}"
                                    )
                                    if attempt < retries - 1:
                                        self._sleep_cancellable(0.35 * (attempt + 1), cancel_event)
                                        continue
                                    break

                                data = b"".join(chunks)
                                self._mark_success(m_idx)
                                return data
                            except BaseException:
                                if not conn_released:
                                    try:
                                        resp.close()
                                    except Exception:
                                        pass
                                raise

                        # Fallback ohne urllib3
                        req = urllib.request.Request(url, headers=headers)
                        with urllib.request.urlopen(req, timeout=timeout) as resp:
                            status = int(getattr(resp, "status", 200))
                            if byte_range is not None and status != 206:
                                last_err = RuntimeError(f"Range nicht unterstützt (HTTP {status} statt 206) für {url}")
                                break
                            chunks = []
                            while True:
                                if cancel_event is not None and cancel_event.is_set():
                                    raise InterruptedError("Preload abgebrochen")
                                chunk = resp.read(65536)
                                if not chunk:
                                    break
                                chunks.append(chunk)
                        data = b"".join(chunks)
                        if expected_len is not None and len(data) != expected_len:
                            last_err = RuntimeError(
                                f"Unvollständiger Range-Response ({len(data)}/{expected_len} Bytes) für {url}"
                            )
                            if attempt < retries - 1:
                                self._sleep_cancellable(0.35 * (attempt + 1), cancel_event)
                                continue
                            break
                        self._mark_success(m_idx)
                        return data
                    except InterruptedError:
                        raise
                    except urllib.error.HTTPError as exc:
                        last_err = exc
                        if exc.code == 404:
                            break
                        if exc.code in (400, 403, 410):
                            self._mark_cooldown(m_idx, 30.0)
                            break
                        if attempt < retries - 1:
                            self._sleep_cancellable(0.35 * (attempt + 1), cancel_event)
                    except Exception as exc:
                        last_err = exc
                        if attempt < retries - 1:
                            self._sleep_cancellable(0.4 * (attempt + 1), cancel_event)
                        else:
                            self._mark_cooldown(m_idx, 20.0)
        raise RuntimeError(f"{self.label} Download fehlgeschlagen ({rel_path}): {last_err}")

    def exists_rel(self, rel_path: str, timeout: int = 6, fast_404: bool = False) -> bool:
        clean_404s = 0
        for m_idx, base_url in self.ordered_mirrors():
            url = base_url + rel_path.lstrip("/")
            try:
                if self._pool is not None and urllib3 is not None:
                    req_timeout = urllib3.Timeout(connect=3.5, read=float(timeout))
                    resp = self._pool.request("HEAD", url, timeout=req_timeout)
                    status = int(resp.status)
                    if status in (200, 206):
                        self._mark_success(m_idx)
                        return True
                    if status == 404:
                        clean_404s += 1
                        if fast_404 and clean_404s >= 1 and m_idx < len(self.mirrors) - 1:
                            # Zweiter Mirror nur bei schneller Bestätigung, langsamen 3. Mirror bei sauberem 404 überspringen
                            if clean_404s >= 2:
                                return False
                            continue
                        if fast_404 and clean_404s >= 2:
                            return False
                        continue
                    self._mark_cooldown(m_idx, 15.0)
                else:
                    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": self.user_agent})
                    with urllib.request.urlopen(req, timeout=timeout) as resp:
                        if resp.status in (200, 206):
                            self._mark_success(m_idx)
                            return True
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    clean_404s += 1
                    if fast_404 and clean_404s >= 2:
                        return False
                continue
            except Exception:
                self._mark_cooldown(m_idx, 15.0)
                continue
        return False

    def fetch_det_vars_batched(
        self,
        rel_grib: str,
        index_entries: Sequence[Tuple[Any, int, int]],
        max_gap: int = 65536,
        max_chunk: int = 4 * 1024 * 1024,
        timeout: int = 35,
        cancel_event: Optional[threading.Event] = None,
        pool: Optional[Any] = None,
    ) -> Dict[Any, bytes]:
        """Lädt mehrere GRIB2-Variablen derselben Datei in wenigen zusammengefassten Range-Requests."""
        if not index_entries:
            return {}
        chunks = coalesce_ranges(index_entries, max_gap=max_gap, max_chunk=max_chunk)

        def _fetch_chunk(c: Tuple[int, int, List[Tuple[Any, int, int]]]) -> List[Tuple[Any, bytes]]:
            c_start, c_end, items = c
            blob = self.fetch(
                rel_grib,
                byte_range=(c_start, c_end),
                timeout=timeout,
                cancel_event=cancel_event,
            )
            res: List[Tuple[Any, bytes]] = []
            for key, off, ln in items:
                s = off - c_start
                res.append((key, blob[s : s + ln]))
            return res

        out: Dict[Any, bytes] = {}
        if len(chunks) == 1 or pool is None:
            for c in chunks:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("Preload abgebrochen")
                for k, v in _fetch_chunk(c):
                    out[k] = v
            return out

        futs = [pool.submit(_fetch_chunk, c) for c in chunks]
        try:
            for fut in futs:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("Preload abgebrochen")
                for k, v in fut.result():
                    out[k] = v
            return out
        except Exception:
            for f in futs:
                f.cancel()
            raise
