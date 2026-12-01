"""Bounded subprocess transport for reviewers with JSONL stdout."""

from __future__ import annotations

import errno
import math
import os
import selectors
import signal
import subprocess
import threading
import time
from typing import Any, Callable, Optional


class ReviewProcessError(OSError):
    """Transport failure with already-read bytes for diagnostics only."""

    def __init__(self, detail: str, stdout: bytes, stderr: bytes) -> None:
        super().__init__(detail)
        self.stdout = stdout
        self.stderr = stderr


def _safe_close_stream(stream: Any) -> None:
    if stream is None:
        return
    try:
        stream.close()
    except OSError:
        pass


def _killpg_strict(pgid: int, reviewer: str) -> None:
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        return
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            return
        raise OSError(
            f"{reviewer} POSIX process-group cleanup failed (pgid={pgid}): {exc}"
        ) from exc


def _run_subprocess_posix(
    argv: list,
    *,
    env: Optional[dict],
    input_bytes: bytes,
    timeout: float,
    cwd: Optional[str],
    reviewer: str,
    stdout_chunks: list,
    stderr_chunks: list,
    cleanup_timeout: float,
    post_exit_drain: float,
    on_stdout_chunk: Optional[Callable[[bytes], None]] = None,
    on_tick: Optional[Callable[[], None]] = None,
):
    sel = selectors.DefaultSelector()
    process = None
    stdin_stream = None
    completed_cleanly = False
    killpg_error: Optional[OSError] = None
    raising_timeout = False
    try:
        process = subprocess.Popen(
            argv,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            start_new_session=True,
            **({"cwd": cwd} if cwd is not None else {}),
        )
        open_readers: set = set()
        stdin_stream = process.stdin
        stdin_view = memoryview(input_bytes)
        stdin_offset = 0
        stdin_complete = len(input_bytes) == 0

        if stdin_stream is not None:
            if not input_bytes:
                _safe_close_stream(stdin_stream)
                stdin_stream = None
            else:
                os.set_blocking(stdin_stream.fileno(), False)
                sel.register(stdin_stream, selectors.EVENT_WRITE, "stdin")

        for tag, stream in (("stdout", process.stdout), ("stderr", process.stderr)):
            if stream is not None:
                os.set_blocking(stream.fileno(), False)
                sel.register(stream, selectors.EVENT_READ, tag)
                open_readers.add(tag)

        overall_deadline = time.monotonic() + float(timeout)
        exit_time: Optional[float] = None
        drain_deadline: Optional[float] = None

        while True:
            now = time.monotonic()
            if exit_time is None and process.poll() is not None:
                exit_time = now
                drain_deadline = min(overall_deadline, exit_time + post_exit_drain)
            if exit_time is not None and not open_readers:
                break
            ceiling = drain_deadline if drain_deadline is not None else overall_deadline
            remaining = ceiling - now
            if remaining <= 0:
                break
            events = sel.select(timeout=min(remaining, 0.05))
            for key, _mask in events:
                tag = key.data
                stream = key.fileobj
                if tag == "stdin":
                    broken_pipe = False
                    try:
                        written = os.write(stream.fileno(), stdin_view[stdin_offset : stdin_offset + 65536])
                    except (BlockingIOError, InterruptedError):
                        continue
                    except BrokenPipeError:
                        broken_pipe = True
                    except OSError as exc:
                        if exc.errno == errno.EPIPE:
                            broken_pipe = True
                        else:
                            raise OSError(f"{reviewer} stdin pipe write failed: {exc}") from exc
                    if broken_pipe:
                        sel.unregister(stream)
                        _safe_close_stream(stream)
                        stdin_stream = None
                    else:
                        if written <= 0:
                            raise OSError(f"{reviewer} stdin pipe write returned 0 bytes")
                        stdin_offset += written
                        if stdin_offset >= len(input_bytes):
                            stdin_complete = True
                            sel.unregister(stream)
                            _safe_close_stream(stream)
                            stdin_stream = None
                else:
                    try:
                        chunk = os.read(stream.fileno(), 65536)
                    except (BlockingIOError, InterruptedError):
                        continue
                    except OSError as exc:
                        raise OSError(f"{reviewer} {tag} pipe read failed: {exc}") from exc
                    if not chunk:
                        sel.unregister(stream)
                        _safe_close_stream(stream)
                        open_readers.discard(tag)
                    elif tag == "stdout":
                        stdout_chunks.append(chunk)
                        if on_stdout_chunk is not None:
                            try:
                                on_stdout_chunk(chunk)
                            except Exception:
                                pass
                    else:
                        stderr_chunks.append(chunk)
            if exit_time is None and on_tick is not None:
                try:
                    on_tick()
                except Exception:
                    pass

        if exit_time is None and process.poll() is not None:
            exit_time = time.monotonic()

        if exit_time is not None:
            if open_readers:
                # Launcher exited, but a descendant kept stdout/stderr open past drain deadline.
                try:
                    _killpg_strict(process.pid, reviewer)
                except OSError:
                    pass
                raise OSError(f"{reviewer} post-exit pipe drain timed out; descendant held output open")
            rc = process.wait(timeout=1.0)
            if not stdin_complete and rc == 0:
                raise OSError(f"{reviewer} stdin prompt delivery was incomplete before exit 0")
            completed_cleanly = True
            return subprocess.CompletedProcess(
                argv, rc, b"".join(stdout_chunks), b"".join(stderr_chunks)
            )

        # Timeout path: terminate adapter-owned process group, wait bounded, drain bounded.
        if stdin_stream is not None:
            try:
                sel.unregister(stdin_stream)
            except KeyError:
                pass
            _safe_close_stream(stdin_stream)
            stdin_stream = None

        try:
            _killpg_strict(process.pid, reviewer)
        except OSError as exc:
            killpg_error = exc
            raise

        cleanup_deadline = time.monotonic() + cleanup_timeout
        try:
            process.wait(timeout=max(0.01, cleanup_deadline - time.monotonic()))
        except subprocess.TimeoutExpired as exc:
            raise OSError(f"{reviewer} timeout cleanup did not terminate owned process") from exc

        while open_readers:
            rem = cleanup_deadline - time.monotonic()
            if rem <= 0:
                break
            events = sel.select(timeout=min(rem, 0.05))
            for key, _mask in events:
                tag = key.data
                stream = key.fileobj
                try:
                    chunk = os.read(stream.fileno(), 65536)
                except (BlockingIOError, InterruptedError):
                    continue
                except OSError as exc:
                    raise OSError(f"{reviewer} timeout drain {tag} pipe read failed: {exc}") from exc
                if not chunk:
                    sel.unregister(stream)
                    _safe_close_stream(stream)
                    open_readers.discard(tag)
                elif tag == "stdout":
                    stdout_chunks.append(chunk)
                    if on_stdout_chunk is not None:
                        try:
                            on_stdout_chunk(chunk)
                        except Exception:
                            pass
                else:
                    stderr_chunks.append(chunk)

        if open_readers:
            raise OSError(f"{reviewer} timeout cleanup did not close owned process pipes")
        if not stdin_complete:
            raise OSError(f"{reviewer} stdin prompt delivery was incomplete before timeout")

        raising_timeout = True
        raise subprocess.TimeoutExpired(
            argv,
            timeout,
            output=b"".join(stdout_chunks),
            stderr=b"".join(stderr_chunks),
        )
    finally:
        # Ensure any I/O, selector, or timeout exit after Popen terminates the
        # entire owned PGID, even if the direct launcher already exited with 0.
        if process is not None and not completed_cleanly:
            try:
                _killpg_strict(process.pid, reviewer)
            except OSError as exc:
                if killpg_error is None:
                    killpg_error = exc
            if process.poll() is None:
                try:
                    process.kill()
                except (ProcessLookupError, OSError):
                    pass
                try:
                    process.wait(timeout=cleanup_timeout)
                except (subprocess.TimeoutExpired, OSError):
                    pass
        for key in list(sel.get_map().values()):
            try:
                sel.unregister(key.fileobj)
            except (KeyError, ValueError):
                pass
            _safe_close_stream(key.fileobj)
        sel.close()
        _safe_close_stream(stdin_stream)
        if process is not None:
            _safe_close_stream(process.stdout)
            _safe_close_stream(process.stderr)
        if killpg_error is not None and raising_timeout:
            raise killpg_error


def _run_subprocess_windows(
    argv: list,
    *,
    env: Optional[dict],
    input_bytes: bytes,
    timeout: float,
    cwd: Optional[str],
    reviewer: str,
    stdout_chunks: list,
    stderr_chunks: list,
    cleanup_timeout: float,
    post_exit_drain: float,
    on_stdout_chunk: Optional[Callable[[bytes], None]] = None,
    on_tick: Optional[Callable[[], None]] = None,
    next_tick_delay: Optional[Callable[[], float]] = None,
    heartbeat_interval: float = 30.0,
):
    process = subprocess.Popen(
        argv,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
        **({"cwd": cwd} if cwd is not None else {}),
    )
    read_errors: list = []
    write_errors: list = []
    stdin_complete = [len(input_bytes) == 0]

    def _write_stdin() -> None:
        stream = process.stdin
        if stream is None:
            return
        try:
            view = memoryview(input_bytes)
            offset = 0
            while offset < len(input_bytes):
                written = stream.write(view[offset : offset + 65536])
                if not written or written <= 0:
                    write_errors.append("stdin: zero-byte write")
                    break
                offset += written
            else:
                stdin_complete[0] = True
        except BrokenPipeError:
            pass
        except OSError as exc:
            # On Windows, writing to a pipe after the child exits early can raise
            # EINVAL as well as BrokenPipeError/EPIPE (see CPython subprocess.py).
            if getattr(exc, "errno", None) not in (errno.EPIPE, errno.EINVAL):
                write_errors.append(f"stdin: {exc}")
        finally:
            _safe_close_stream(stream)

    def _read_pipe(stream: Any, sink: list, tag: str) -> None:
        if stream is None:
            return
        try:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    break
                sink.append(chunk)
                if tag == "stdout" and on_stdout_chunk is not None:
                    try:
                        on_stdout_chunk(chunk)
                    except Exception:
                        pass
        except OSError as exc:
            read_errors.append(f"{tag}: {exc}")

    def _taskkill_tree() -> bool:
        try:
            killer = subprocess.Popen(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        try:
            killer.wait(timeout=cleanup_timeout)
            return killer.returncode == 0
        except subprocess.TimeoutExpired:
            try:
                killer.kill()
            except OSError:
                pass
            try:
                killer.wait(timeout=1.0)
            except (subprocess.TimeoutExpired, OSError):
                pass
            return False

    def _terminate_bounded() -> bool:
        cleanup_ok = False
        try:
            cleanup_ok = _taskkill_tree()
        finally:
            try:
                process.kill()
            except (ProcessLookupError, OSError):
                pass
            try:
                process.wait(timeout=cleanup_timeout)
            except (subprocess.TimeoutExpired, OSError):
                cleanup_ok = False
        return cleanup_ok

    writer = threading.Thread(target=_write_stdin, daemon=True)
    out_reader = threading.Thread(
        target=_read_pipe, args=(process.stdout, stdout_chunks, "stdout"), daemon=True
    )
    err_reader = threading.Thread(
        target=_read_pipe, args=(process.stderr, stderr_chunks, "stderr"), daemon=True
    )
    started_threads: list = []
    overall_deadline = time.monotonic() + float(timeout)
    try:
        for thread in (writer, out_reader, err_reader):
            thread.start()
            started_threads.append(thread)
        if on_tick is None:
            process.wait(timeout=max(0.0, overall_deadline - time.monotonic()))
        else:
            while True:
                rem = overall_deadline - time.monotonic()
                if rem <= 0:
                    raise subprocess.TimeoutExpired(argv, timeout)
                if next_tick_delay is not None:
                    try:
                        slice_cap = float(next_tick_delay())
                    except Exception:
                        slice_cap = float(heartbeat_interval)
                    if math.isfinite(slice_cap) and slice_cap <= 0:
                        try:
                            on_tick()
                        except Exception:
                            pass
                        try:
                            slice_cap = float(next_tick_delay())
                        except Exception:
                            slice_cap = float(heartbeat_interval)
                else:
                    slice_cap = float(heartbeat_interval)
                if not math.isfinite(slice_cap) or slice_cap <= 0:
                    slice_cap = rem
                wait_slice = min(rem, slice_cap)
                try:
                    process.wait(timeout=wait_slice)
                    break
                except subprocess.TimeoutExpired:
                    if wait_slice >= rem or time.monotonic() >= overall_deadline:
                        raise
                    try:
                        on_tick()
                    except Exception:
                        pass
    except subprocess.TimeoutExpired:
        cleanup_ok = _terminate_bounded()
        drain_deadline = time.monotonic() + cleanup_timeout
        for thread in started_threads:
            rem = max(0.0, drain_deadline - time.monotonic())
            thread.join(timeout=rem)
        threads_done = not any(t.is_alive() for t in started_threads)
        if threads_done:
            _safe_close_stream(process.stdout)
            _safe_close_stream(process.stderr)
        if not cleanup_ok or not threads_done or read_errors or write_errors or not stdin_complete[0]:
            # Never call blocking close() on hung Windows pipes; fail closed and release lock.
            io_errors = read_errors + write_errors
            if io_errors:
                detail = "; ".join(io_errors)
            elif not stdin_complete[0]:
                detail = "stdin prompt delivery was incomplete before timeout"
            else:
                detail = "closure is unverified"
            raise OSError(f"{reviewer} Windows process-tree cleanup/I/O failed: {detail}")
        raise subprocess.TimeoutExpired(
            argv,
            timeout,
            output=b"".join(stdout_chunks),
            stderr=b"".join(stderr_chunks),
        ) from None
    except BaseException as exc:
        _terminate_bounded()
        drain_deadline = time.monotonic() + cleanup_timeout
        for thread in started_threads:
            rem = max(0.0, drain_deadline - time.monotonic())
            thread.join(timeout=rem)
        if not any(t.is_alive() for t in started_threads):
            _safe_close_stream(process.stdin)
            _safe_close_stream(process.stdout)
            _safe_close_stream(process.stderr)
        if isinstance(exc, RuntimeError):
            raise OSError(f"{reviewer} Windows I/O thread startup failed: {exc}") from exc
        raise

    # Normal exit: drain all pipes within the remaining review time.
    drain_deadline = min(overall_deadline, time.monotonic() + post_exit_drain)
    for thread in started_threads:
        rem = max(0.0, drain_deadline - time.monotonic())
        thread.join(timeout=rem)
    if any(t.is_alive() for t in started_threads):
        _terminate_bounded()
        raise OSError(f"{reviewer} post-exit pipe drain timed out; pipe thread stayed active")
    _safe_close_stream(process.stdout)
    _safe_close_stream(process.stderr)
    io_errors = read_errors + write_errors
    if io_errors:
        raise OSError(f"{reviewer} Windows pipe I/O failed: {'; '.join(io_errors)}")
    if not stdin_complete[0] and process.returncode == 0:
        raise OSError(f"{reviewer} stdin prompt delivery was incomplete before exit 0")
    return subprocess.CompletedProcess(
        argv, process.returncode, b"".join(stdout_chunks), b"".join(stderr_chunks)
    )


def decode_output(output: object) -> str:
    """Return ``output`` as text; bytes decode as UTF-8 with replacement, non-text becomes ''."""
    if isinstance(output, bytes):
        return output.decode("utf-8", errors="replace")
    return output if isinstance(output, str) else ""


def _normalize_newlines(output: object) -> str:
    return decode_output(output).replace("\r\n", "\n").replace("\r", "\n")


def run_tracked_subprocess(
    argv: list,
    *,
    reviewer: str,
    env: Optional[dict],
    input_bytes: bytes,
    timeout: float,
    text: bool,
    tracker: Any = None,
    cwd: Optional[str] = None,
    platform: Optional[str] = None,
) -> subprocess.CompletedProcess:
    """Run ``argv`` with ``tracker`` fed live stdout and heartbeats; ``text`` yields LF-normalized str output."""
    completed = run_streaming_subprocess(
        argv,
        reviewer=reviewer,
        env=env,
        input_bytes=input_bytes,
        timeout=timeout,
        cwd=cwd,
        platform=platform,
        on_stdout_chunk=tracker.feed_chunk if tracker is not None else None,
        on_tick=tracker.maybe_heartbeat if tracker is not None else None,
        next_tick_delay=tracker.seconds_until_heartbeat if tracker is not None else None,
    )
    if text:
        completed.stdout = _normalize_newlines(completed.stdout)
        completed.stderr = _normalize_newlines(completed.stderr)
    return completed


def run_streaming_subprocess(
    argv: list,
    *,
    reviewer: str,
    env: Optional[dict],
    input_bytes: bytes,
    timeout: float,
    cwd: Optional[str] = None,
    platform: Optional[str] = None,
    cleanup_timeout: float = 5.0,
    post_exit_drain: float = 5.0,
    heartbeat_interval: float = 30.0,
    on_stdout_chunk: Optional[Callable[[bytes], None]] = None,
    on_tick: Optional[Callable[[], None]] = None,
    next_tick_delay: Optional[Callable[[], float]] = None,
) -> subprocess.CompletedProcess:
    """Keep pipe I/O and process-tree cleanup bounded, even when a child hangs."""
    stdout_chunks: list = []
    stderr_chunks: list = []
    kwargs = dict(
        env=env,
        input_bytes=input_bytes,
        timeout=timeout,
        cwd=cwd,
        reviewer=reviewer,
        stdout_chunks=stdout_chunks,
        stderr_chunks=stderr_chunks,
        cleanup_timeout=cleanup_timeout,
        post_exit_drain=post_exit_drain,
        on_stdout_chunk=on_stdout_chunk,
        on_tick=on_tick,
    )
    try:
        if (platform or os.name) == "posix":
            return _run_subprocess_posix(argv, **kwargs)
        return _run_subprocess_windows(
            argv, next_tick_delay=next_tick_delay, heartbeat_interval=heartbeat_interval, **kwargs
        )
    except OSError as exc:
        raise ReviewProcessError(str(exc), b"".join(stdout_chunks), b"".join(stderr_chunks)) from exc
