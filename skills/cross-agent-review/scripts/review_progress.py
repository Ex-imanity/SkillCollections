"""Best-effort, redacted JSONL progress shared by streaming reviewer adapters."""

from __future__ import annotations

import collections
import io
import json
import math
import os
import sys
import threading
import time
from typing import Any, Optional

from .common import (
    _find_underlying_stream_fd,
    _try_nonblocking_posix_fd_write,
    emit_review_progress,
)


def _stream_uses_direct_emit(stream: Any) -> bool:
    if isinstance(stream, (io.StringIO, io.BytesIO)):
        return True
    return os.name == "posix" and _find_underlying_stream_fd(stream) is not None


def safe_label(value: object) -> Optional[str]:
    """Return a stripped single-line label of at most 80 characters, else None."""
    if not isinstance(value, str):
        return None
    label = value.strip()
    if not label or len(label) > 80 or any(char in label for char in "\r\n\x00"):
        return None
    return label


class ReviewObservation:
    """Native reviewer events folded into the shared failure-phase fields."""

    def __init__(self) -> None:
        self.events = 0
        self.init_received = False
        self.result_received = False
        self.step_count = 0
        self.last_event_type: Optional[str] = None
        self.last_step_type: Optional[str] = None
        self.last_step_state: Optional[str] = None
        self.last_tool_name: Optional[str] = None

    def diagnostics(
        self,
        elapsed_seconds: float,
        seconds_since_last_event: Optional[float],
        exit_code: Optional[int],
    ) -> dict:
        """Return the `## Execution diagnostics` fields; phase is the last observed signal."""
        if self.result_received:
            phase = "after_terminal_result"
        elif self.step_count:
            phase = "in_progress"
        elif self.init_received:
            phase = "waiting_first_step"
        else:
            phase = "before_init"
        return {
            "phase": phase,
            "init_received": self.init_received,
            "result_received": self.result_received,
            "step_update_count": self.step_count,
            "last_event_type": self.last_event_type,
            "last_step_type": self.last_step_type,
            "last_step_state": self.last_step_state,
            "last_tool_name": self.last_tool_name,
            "elapsed_seconds": round(max(0.0, elapsed_seconds), 3),
            "seconds_since_last_event": seconds_since_last_event,
            "process_exit_code": exit_code,
        }


class LiveReviewProgress:
    """Thread-safe incremental NDJSON observer with non-blocking droppable stderr emission."""

    observation: Optional[ReviewObservation] = None

    def __init__(
        self,
        *,
        gate_id: str,
        artifact_key: str,
        attempt: int,
        sensitive_values: Optional[list] = None,
        continuation_index: Optional[int] = None,
        start_monotonic: Optional[float] = None,
        heartbeat_interval: float = 30.0,
        max_line_bytes: int = 2 * 1024 * 1024,
    ) -> None:
        self._lock = threading.Lock()
        self._cv = threading.Condition(self._lock)
        self._queue: collections.deque = collections.deque(maxlen=64)
        self._closed = False
        self._writer_thread: Optional[threading.Thread] = None
        self._pending_fd_bytes = bytearray()
        self._last_fd_stream: Any = None
        self._gate_id = gate_id
        self._artifact_key = artifact_key
        self._attempt = attempt
        self._sensitive_values = sensitive_values
        self._continuation_index = continuation_index
        self._heartbeat_interval = heartbeat_interval
        self._max_line_bytes = max_line_bytes
        now = time.monotonic() if start_monotonic is None else float(start_monotonic)
        self._start_monotonic = now
        self._last_emit_monotonic = now
        self._last_event_monotonic: Optional[float] = None
        self._buf = bytearray()
        self._discarding_oversized_line = False
        self._total_events = 0
        self._skipped_oversized_lines = 0
        self._session_id: Optional[str] = None
        self._step_update_count = 0
        self._last_event_type: Optional[str] = None
        self._last_step_type: Optional[str] = None
        self._last_step_state: Optional[str] = None
        self._last_tool_name: Optional[str] = None
        self._throttle_signature: Optional[tuple] = None
        self._throttle_monotonic = 0.0

    def _writer_loop(self) -> None:
        while True:
            with self._cv:
                while not self._queue and not self._closed:
                    self._cv.wait()
                if not self._queue:
                    return
                stream, kwargs = self._queue.popleft()
            try:
                emit_review_progress(
                    self._gate_id,
                    self._artifact_key,
                    self._attempt,
                    stream=stream,
                    nonblocking=True,
                    _raw_fd_fallback=True,
                    **kwargs,
                )
            except Exception:
                pass

    def _emit_direct_batch(self, direct_batch: list) -> None:
        for stream, kwargs in direct_batch:
            try:
                if _find_underlying_stream_fd(stream) is not None:
                    self._last_fd_stream = stream
                emit_review_progress(
                    self._gate_id,
                    self._artifact_key,
                    self._attempt,
                    stream=stream,
                    nonblocking=True,
                    _pending=self._pending_fd_bytes,
                    **kwargs,
                )
            except Exception:
                pass

    def _flush_pending_fd(self) -> None:
        if self._pending_fd_bytes and self._last_fd_stream is not None:
            try:
                _try_nonblocking_posix_fd_write(
                    self._last_fd_stream, b"", pending=self._pending_fd_bytes
                )
            except Exception:
                pass

    def _emit_locked(self, event: str, now: float, direct_batch: list) -> None:
        self._last_emit_monotonic = now
        if self._closed:
            return
        kwargs = {
            "event": event,
            "elapsed_seconds": max(0.0, now - self._start_monotonic),
            "step_count": self._step_update_count,
            "last_step_type": self._last_step_type,
            "last_step_state": self._last_step_state,
            "last_tool_name": self._last_tool_name,
            "session_id": self._session_id,
            "sensitive_values": self._sensitive_values,
            "continuation_index": self._continuation_index,
        }
        stream = sys.stderr
        if _stream_uses_direct_emit(stream):
            direct_batch.append((stream, kwargs))
            return
        self._queue.append((stream, kwargs))
        if self._writer_thread is None:
            try:
                thread = threading.Thread(target=self._writer_loop, daemon=True)
                thread.start()
                self._writer_thread = thread
            except RuntimeError:
                self._queue.clear()
                return
        self._cv.notify()

    def close(self, timeout: float = 0.03) -> None:
        with self._cv:
            self._closed = True
            self._cv.notify_all()
            thread = self._writer_thread
        self._flush_pending_fd()
        if thread is not None:
            thread.join(timeout=max(0.0, float(timeout)))
            if thread.is_alive():
                with self._cv:
                    self._queue.clear()

    def seconds_until_heartbeat(self) -> float:
        with self._lock:
            interval = float(self._heartbeat_interval)
            if not math.isfinite(interval) or interval <= 0:
                return float("inf")
            return max(0.0, interval - (time.monotonic() - self._last_emit_monotonic))

    def feed_chunk(self, chunk: bytes) -> None:
        if not chunk:
            return
        direct_batch: list = []
        with self._lock:
            completed_lines: list = []
            pos = 0
            total = len(chunk)
            while pos < total:
                nl = chunk.find(b"\n", pos)
                if nl == -1:
                    rem = chunk[pos:]
                    if not self._discarding_oversized_line:
                        if len(self._buf) + len(rem) > self._max_line_bytes:
                            self._buf.clear()
                            self._discarding_oversized_line = True
                        else:
                            self._buf.extend(rem)
                    break
                piece = chunk[pos:nl]
                pos = nl + 1
                if self._discarding_oversized_line:
                    self._discarding_oversized_line = False
                    self._skipped_oversized_lines += 1
                    self._buf.clear()
                    continue
                if len(self._buf) + len(piece) > self._max_line_bytes:
                    self._skipped_oversized_lines += 1
                    self._buf.clear()
                    continue
                self._buf.extend(piece)
                completed_lines.append(bytes(self._buf))
                self._buf.clear()

            for line_bytes in completed_lines:
                if line_bytes.endswith(b"\r"):
                    line_bytes = line_bytes[:-1]
                if not line_bytes.strip():
                    continue
                try:
                    obj = json.loads(line_bytes.decode("utf-8"))
                except (UnicodeDecodeError, ValueError, TypeError, RecursionError):
                    continue
                if not isinstance(obj, dict):
                    continue
                self._observe_event(obj, time.monotonic(), direct_batch)
        if direct_batch:
            self._emit_direct_batch(direct_batch)

    def _record_event(self, event_type: str, now: float) -> None:
        self._total_events += 1
        self._last_event_monotonic = now
        self._last_event_type = event_type

    def _observe_event(self, obj: dict, now: float, direct_batch: list) -> None:
        """Fold one native event into the progress state. Called with the lock held."""
        raise NotImplementedError

    def maybe_heartbeat(self) -> None:
        direct_batch: list = []
        with self._lock:
            now = time.monotonic()
            interval = float(self._heartbeat_interval)
            if math.isfinite(interval) and interval > 0 and (now - self._last_emit_monotonic) >= interval:
                self._emit_locked("heartbeat", now, direct_batch)
        if direct_batch:
            self._emit_direct_batch(direct_batch)
        else:
            self._flush_pending_fd()

    def _seconds_since_last_event(self) -> Optional[float]:
        if self._last_event_monotonic is None:
            return None
        return round(max(0.0, time.monotonic() - self._last_event_monotonic), 3)

    def _emit_step_throttled(
        self, signature: tuple, now: float, direct_batch: list, min_interval: float
    ) -> None:
        """Emit `step_update` unless the same signature was emitted within ``min_interval``."""
        if signature == self._throttle_signature and now - self._throttle_monotonic < min_interval:
            return
        self._throttle_signature = signature
        self._throttle_monotonic = now
        self._emit_locked("step_update", now, direct_batch)

    def seconds_since_matching_event(self, observation: ReviewObservation) -> Optional[float]:
        """Return live silence only when ``observation`` matches this tracker's own fold, else None."""
        with self._lock:
            if (self._skipped_oversized_lines or self.observation is None
                    or vars(observation) != vars(self.observation)):
                return None
            return self._seconds_since_last_event()
