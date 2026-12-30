"""Any-primary -> Grok review adapter.

Symmetric to `to_codex.py` for the third local peer: a primary agent
(Codex, ClaudeCode, or another Grok session) asks the local `grok` CLI for an
unattended full-access review via headless mode.

Grok headless does not read the review prompt from stdin. The adapter writes a
temporary prompt file and passes it with `--prompt-file`. The production CLI
uses `--output-format streaming-json` so the adapter can emit live progress.
The success contract is still the reduced final envelope (`text`, `sessionId`,
`stopReason`, usage), never the first JSON line.

Shared guards (round cap, redaction, fail-closed, cost log, completion
contract) are imported from `common` so every direction enforces the
same protocol.

Pure stdlib. The subprocess boundary is injectable (`runner`) so unit tests
never make real Grok calls.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import subprocess
import tempfile
import time
from typing import Callable, Optional
from uuid import UUID

from .continuation import ReviewContinuation
from .review_progress import LiveReviewProgress, ReviewObservation, safe_label
from .review_subprocess import ReviewProcessError, decode_output, run_tracked_subprocess

from .review_fix import REVIEW_MODE, add_review_mode_arguments, resolve_review_fix, worktree_env

from .common import (
    MODEL_FLAG,
    ReviewResult,
    _GROK_EVENT_TYPES,
    _known_sensitive_values,
    _normalize_cost_usd,
    _redact_sensitive_text,
    build_reviewer_prompt,
    fail_closed as _fail_closed,
    gate_failure_result as _gate_failure_result,
    has_review_verdict,
    run_review_gate,
    validate_requested_model,
)

_REVIEWER_NAME = "Grok"
HEARTBEAT_INTERVAL_SECONDS = 30.0
PROGRESS_MIN_INTERVAL_SECONDS = 15.0
_GROK_OUTPUT_FORMAT = "streaming-json"
_ACTIVITY_EVENT_TYPES = frozenset({
    "plan", "text", "thought", "tool_call", "tool_call_update", "usage",
})
_TERMINAL_EVENT_TYPES = frozenset({"end", "error"})
_STEP_TYPE_BY_EVENT = {
    "plan": "plan",
    "text": "agent_response",
    "thought": "thinking",
    "tool_call": "tool",
    "tool_call_update": "tool",
}
_STEP_STATE_BY_STATUS = {
    "in_progress": "ACTIVE",
    "started": "ACTIVE",
    "running": "ACTIVE",
    "pending": "PENDING",
    "waiting": "WAITING",
    "completed": "DONE",
    "complete": "DONE",
    "success": "DONE",
    "failed": "ERROR",
    "error": "ERROR",
    "cancelled": "CANCELED",
    "canceled": "CANCELED",
    "interrupted": "INTERRUPTED",
}


def fail_closed(*args, **kwargs):
    kwargs.setdefault("reviewer", _REVIEWER_NAME)
    return _fail_closed(*args, **kwargs)


def gate_failure_result(*args, **kwargs):
    kwargs.setdefault("reviewer", _REVIEWER_NAME)
    return _gate_failure_result(*args, **kwargs)

DEFAULT_SETTINGS_PATH = os.path.expanduser("~/.claude/settings.json")
# Auth-failure signatures in grok stderr / error envelopes. Specific phrases only.
_GROK_AUTH_PHRASES = (
    "not logged in",
    "unauthorized",
    "forbidden",
    "authentication",
    "authenticate",
    "auth required",
    "invalid api key",
    "invalid_api_key",
    "missing api key",
    "401",
    "403",
)
_GROK_SENSITIVE_ENV_KEYS = (
    "XAI_API_KEY",
    "GROK_API_KEY",
    "OPENAI_API_KEY",
)


def grok_available() -> bool:
    """True when the `grok` CLI is on PATH. Portability precheck."""
    return shutil.which("grok") is not None


def grok_supports_model(
    executable: Optional[str] = None,
    help_runner: Callable = subprocess.run,
    timeout_seconds: float = 5,
) -> Optional[bool]:
    """Best-effort check that local `grok` accepts the model flag."""
    exe = executable or shutil.which("grok")
    if not exe:
        return None
    try:
        completed = help_runner(
            [exe, "--help"],
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    text = (getattr(completed, "stdout", "") or "") + (getattr(completed, "stderr", "") or "")
    return None if not text.strip() else MODEL_FLAG in text


def grok_supports_sessions(help_runner: Callable = subprocess.run) -> Optional[bool]:
    """Conclusive unsupported local help fails before reserving an attempt."""
    try:
        result = help_runner([shutil.which("grok") or "grok", "--help"],
                             capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    text = (getattr(result, "stdout", "") or "") + (getattr(result, "stderr", "") or "")
    return None if not text.strip() else all(flag in text for flag in ("--session-id", "--resume"))


def grok_supports_streaming_json(help_runner: Callable = subprocess.run) -> Optional[bool]:
    """Conclusive help without streaming-json fails before reserving an attempt."""
    try:
        result = help_runner([shutil.which("grok") or "grok", "--help"],
                             capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    text = (getattr(result, "stdout", "") or "") + (getattr(result, "stderr", "") or "")
    return None if not text.strip() else _GROK_OUTPUT_FORMAT in text


def build_grok_command(
    prompt_file: str,
    cwd: str,
    model: Optional[str] = None,
    grok_executable: str = "grok",
    session_id: Optional[str] = None,
    resume: bool = False,
) -> list:
    """Assemble an unattended full-access headless `grok` argv.

    Headless mode is triggered by ``--prompt-file`` (Grok does not consume the
    review prompt from stdin). ``--always-approve`` mirrors the other adapters'
    non-interactive full tool permission so verification commands and requested
    review-artifact writes cannot stall. The review prompt still forbids
    modifying the reviewed artifact or primary-owned state.
    """
    if not isinstance(prompt_file, str) or not prompt_file.strip():
        raise ValueError("prompt_file must be a non-empty path")
    if not isinstance(cwd, str) or not cwd.strip():
        raise ValueError("cwd must be a non-empty path")
    argv = [
        grok_executable,
        "--prompt-file",
        prompt_file,
        "--output-format",
        _GROK_OUTPUT_FORMAT,
        "--always-approve",
        "--cwd",
        cwd,
    ]
    requested_model = validate_requested_model(model)
    if requested_model is not None:
        # One native token keeps flag parsing unambiguous across clap-style CLIs.
        argv.append(f"--model={requested_model}")
    if session_id is not None:
        try:
            UUID(session_id)
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("session_id must be an exact UUID") from exc
        argv.append(("--resume=" if resume else "--session-id=") + session_id)
    elif resume:
        raise ValueError("resume requires a recorded session UUID")
    return argv


def _envelope_text(envelope: dict) -> Optional[str]:
    text = envelope.get("text")
    if isinstance(text, str):
        return text
    # Defensive: tolerate a Claude-shaped `result` if a proxy rewrites output.
    result = envelope.get("result")
    return result if isinstance(result, str) else None


def _envelope_session_id(envelope: dict) -> Optional[str]:
    for key in ("sessionId", "session_id"):
        value = envelope.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _envelope_usage(envelope: dict) -> Optional[dict]:
    usage = envelope.get("usage")
    if not isinstance(usage, dict):
        return None
    normalized: dict = {}
    for key in (
        "input_tokens",
        "output_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
        "reasoning_tokens",
        "total_tokens",
    ):
        value = usage.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            normalized[key] = value
    return normalized or None


def _auth_failure_text(*parts: str) -> bool:
    blob = " ".join(part or "" for part in parts).lower()
    return any(phrase in blob for phrase in _GROK_AUTH_PHRASES)


def classify_grok(exit_code: int, envelope: dict, stderr: str = "") -> str:
    """Classify a headless grok JSON result: success | auth_failure | other_error.

    Readiness is judged on the real envelope, never on an auth-status command.
    A success classification still requires provenance + stopReason checks in
    ``run_grok_review`` before the gate treats the review as verified.
    """
    if not isinstance(envelope, dict):
        return "other_error"
    message = envelope.get("message") if isinstance(envelope.get("message"), str) else ""
    detail = envelope.get("detail") if isinstance(envelope.get("detail"), str) else ""
    text = _envelope_text(envelope) or ""
    if envelope.get("type") == "error" or exit_code != 0:
        if _auth_failure_text(message, detail, text, stderr):
            return "auth_failure"
        return "other_error"
    if exit_code == 0 and text.strip():
        return "success"
    return "other_error"


def _envelope_stop_reason(envelope: dict) -> Optional[str]:
    for key in ("stopReason", "stop_reason"):
        value = envelope.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _valid_usage_token_pair(usage: object) -> bool:
    """True when usage carries a complete non-negative input/output token pair."""
    if not isinstance(usage, dict):
        return False
    for key in ("input_tokens", "output_tokens"):
        value = usage.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            return False
    return True


def _valid_grok_provenance(envelope: dict) -> bool:
    """Require session id + token pair, symmetric with the Codex route.

    Cost may still be null when the provider withholds USD.
    """
    return (
        _envelope_session_id(envelope) is not None
        and _valid_usage_token_pair(envelope.get("usage"))
    )


def _grok_provenance_detail(envelope: dict) -> str:
    missing = []
    if _envelope_session_id(envelope) is None:
        missing.append("sessionId")
    if not _valid_usage_token_pair(envelope.get("usage")):
        missing.append("usage.input_tokens/output_tokens")
    detail = f"grok provenance incomplete: missing verified {missing}"
    # Headless Grok may omit the usage object when usage_is_incomplete is true.
    incomplete = envelope.get("usage_is_incomplete")
    if incomplete is True:
        detail += "; usage_is_incomplete=true"
    return detail


def _valid_grok_completion(envelope: dict) -> bool:
    """Require a complete-turn signal so truncated reviews cannot pass.

    Live headless Grok reports ``stopReason: "end_turn"`` on a finished
    successful turn. Other values (or absence) fail closed.
    """
    return _envelope_stop_reason(envelope) == "end_turn"


def _parse_json_object(stdout: str) -> dict:
    """Parse the first JSON object from stdout (tolerate leading banners)."""
    text = stdout or ""
    start = text.find("{")
    if start < 0:
        raise ValueError("no json object in stdout")
    obj, _end = json.JSONDecoder().raw_decode(text, start)
    if not isinstance(obj, dict):
        raise ValueError("envelope is not an object")
    return obj


def _normalize_total_cost(raw_cost: object) -> Optional[float]:
    """Record provider cost only when it is a real finite number; never fake 0."""
    return _normalize_cost_usd(raw_cost)


def _mapped_step_state(value: object) -> Optional[str]:
    if not isinstance(value, str):
        return None
    return _STEP_STATE_BY_STATUS.get(value.strip().lower())


class _GrokObservation(ReviewObservation):
    """Fold streaming-json lifecycle events without treating them as a review."""

    def observe(self, obj: dict) -> None:
        event_type = obj.get("type")
        if not isinstance(event_type, str) or event_type not in _GROK_EVENT_TYPES:
            return
        self.events += 1
        self.last_event_type = event_type
        if not self.init_received:
            self.init_received = True
        if event_type in _ACTIVITY_EVENT_TYPES:
            self.step_count += 1
            mapped_type = _STEP_TYPE_BY_EVENT.get(event_type)
            if mapped_type is not None:
                self.last_step_type = mapped_type
            mapped_state = _mapped_step_state(obj.get("status"))
            if mapped_state is not None:
                self.last_step_state = mapped_state
            if event_type in ("tool_call", "tool_call_update"):
                tool_name = safe_label(obj.get("toolName"))
                if tool_name is not None:
                    self.last_tool_name = tool_name
        if event_type in _TERMINAL_EVENT_TYPES:
            self.result_received = True

    def observe_legacy(self, envelope: dict) -> None:
        """A completed single JSON object is a terminal receipt, not a live step."""
        if not isinstance(envelope, dict) or not envelope:
            return
        self.events += 1
        self.init_received = True
        self.result_received = True
        self.last_event_type = "error" if envelope.get("type") == "error" else "end"


class _GrokProgressTracker(LiveReviewProgress):
    def __init__(self, *, known_session_id: Optional[str] = None, **kwargs) -> None:
        super().__init__(**kwargs, heartbeat_interval=HEARTBEAT_INTERVAL_SECONDS)
        self.observation = _GrokObservation()
        self._known_session_id = known_session_id if _is_uuid(known_session_id) else None
        self._emitted_init = False
        self._emitted_result = False

    def _observe_event(self, obj: dict, now: float, direct_batch: list) -> None:
        observation = self.observation
        previous_events = observation.events
        previous_steps = observation.step_count
        observation.observe(obj)
        if observation.events == previous_events:
            return
        self._record_event(observation.last_event_type or "", now)
        if observation.init_received and not self._emitted_init:
            self._emitted_init = True
            if self._known_session_id is not None:
                self._session_id = self._known_session_id
            self._emit_locked("init", now, direct_batch)
        if observation.step_count != previous_steps:
            self._step_update_count = observation.step_count
            self._last_step_type = observation.last_step_type
            self._last_step_state = observation.last_step_state
            self._last_tool_name = observation.last_tool_name
            signature = (
                observation.last_event_type,
                self._last_step_type,
                self._last_step_state,
                self._last_tool_name,
            )
            self._emit_step_throttled(signature, now, direct_batch, PROGRESS_MIN_INTERVAL_SECONDS)
        if observation.result_received and not self._emitted_result:
            self._emitted_result = True
            self._emit_locked("result", now, direct_batch)


def _is_uuid(value: object) -> bool:
    try:
        UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        return False
    return True


def _iter_grok_objects(stdout: str) -> tuple:
    text = decode_output(stdout).replace("\r\n", "\n").replace("\r", "\n")
    objects = []
    streaming = False
    for raw in text.split("\n"):
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except (ValueError, TypeError, RecursionError):
            continue
        if not isinstance(obj, dict):
            continue
        objects.append(obj)
        if obj.get("type") in _GROK_EVENT_TYPES:
            streaming = True
    return objects, streaming


def _reduce_grok_stream(objects: list) -> dict:
    """Collapse streaming-json into the historical single-object success envelope."""
    text_parts = []
    terminal = None
    for obj in objects:
        kind = obj.get("type")
        if kind == "text" and isinstance(obj.get("data"), str):
            text_parts.append(obj["data"])
        elif kind in _TERMINAL_EVENT_TYPES:
            terminal = obj
    envelope: dict = {}
    if terminal is not None:
        if terminal.get("type") == "error":
            envelope["type"] = "error"
            message = terminal.get("message")
            if isinstance(message, str):
                envelope["message"] = message
        for key in (
            "sessionId", "session_id", "stopReason", "stop_reason", "usage",
            "total_cost_usd", "num_turns", "usage_is_incomplete", "detail",
        ):
            if key in terminal:
                envelope[key] = terminal[key]
        error_text = terminal.get("error")
        if isinstance(error_text, str) and error_text and "message" not in envelope:
            envelope["message"] = error_text
        end_text = terminal.get("text")
        if isinstance(end_text, str) and end_text.strip():
            envelope["text"] = end_text
    if "text" not in envelope and text_parts:
        envelope["text"] = "".join(text_parts)
    return envelope


def _load_grok_stdout(stdout: str, observation: _GrokObservation) -> dict:
    objects, streaming = _iter_grok_objects(stdout)
    if streaming:
        for obj in objects:
            observation.observe(obj)
        return _reduce_grok_stream(objects)
    envelope = _parse_json_object(stdout)
    observation.observe_legacy(envelope)
    return envelope


def _run_grok_subprocess(
    argv: list,
    *,
    env: Optional[dict],
    capture_output: bool,
    text: bool,
    timeout: float,
    tracker: Optional[_GrokProgressTracker] = None,
):
    """Own the Grok CLI under the shared bounded runner. Prompt stays in the file."""
    return run_tracked_subprocess(
        argv,
        reviewer=_REVIEWER_NAME,
        env=env,
        input_bytes=b"",
        timeout=timeout,
        text=text,
        tracker=tracker,
        platform=os.name,
    )


_REAL_RUN_GROK_SUBPROCESS = _run_grok_subprocess


def run_grok_review(
    argv: list,
    runner: Callable = subprocess.run,
    env: Optional[dict] = None,
    timeout_seconds: float = 600,
    progress_context: Optional[dict] = None,
    sensitive_values: Optional[list] = None,
    known_session_id: Optional[str] = None,
) -> ReviewResult:
    """Invoke headless `grok` and classify the reduced final JSON envelope.

    Production uses the streaming runner so `streaming-json` can emit progress
    before the process exits. An injected runner may still return the historical
    single JSON object; that object is a terminal receipt, not a live step.
    """
    started = time.monotonic()
    tracker = None
    if progress_context:
        context = dict(progress_context)
        context.setdefault("sensitive_values", sensitive_values)
        tracker = _GrokProgressTracker(
            **context,
            known_session_id=known_session_id,
            start_monotonic=started,
        )
    observation = _GrokObservation()

    def diagnostics(exit_code: Optional[int] = None) -> dict:
        since = tracker.seconds_since_matching_event(observation) if tracker is not None else None
        return observation.diagnostics(time.monotonic() - started, since, exit_code)

    def with_diagnostics(
        status: str,
        text: Optional[str],
        envelope: dict,
        exit_code: int,
        process_exit_code: Optional[int] = None,
    ) -> ReviewResult:
        return ReviewResult(
            status=status,
            text=text,
            envelope={**envelope, "diagnostics": diagnostics(process_exit_code)},
            exit_code=exit_code,
        )

    try:
        try:
            invoke_runner = _run_grok_subprocess if runner is subprocess.run else runner
            runner_kwargs = {"tracker": tracker} if invoke_runner is _REAL_RUN_GROK_SUBPROCESS and tracker else {}
            completed = invoke_runner(
                argv,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                **runner_kwargs,
            )
        finally:
            if tracker is not None:
                tracker.close()
    except subprocess.TimeoutExpired as exc:
        partial = getattr(exc, "stdout", None)
        if partial is None:
            partial = getattr(exc, "output", None)
        try:
            _load_grok_stdout(decode_output(partial), observation)
        except (ValueError, TypeError):
            pass
        status = "other_error" if observation.result_received else "timeout"
        detail = (
            "Grok emitted a terminal event but the subprocess timed out"
            if observation.result_received
            else "review subprocess timed out; no completed review"
        )
        return with_diagnostics(status, None, {
            "error_type": "TimeoutExpired",
            "total_cost_usd": None,
            "detail": detail,
        }, 1, None)
    except (OSError, subprocess.SubprocessError, RuntimeError, UnicodeError) as exc:
        if isinstance(exc, ReviewProcessError):
            try:
                _load_grok_stdout(decode_output(exc.stdout), observation)
            except (ValueError, TypeError):
                pass
        return with_diagnostics(
            "other_error",
            None,
            {
                "error_type": type(exc).__name__,
                "detail": _redact_sensitive_text(str(exc), sensitive_values)[:200],
                "total_cost_usd": None,
            },
            1,
            None,
        )
    exit_code = getattr(completed, "returncode", 1)
    stderr = decode_output(getattr(completed, "stderr", ""))
    stdout = decode_output(getattr(completed, "stdout", ""))
    try:
        envelope = _load_grok_stdout(stdout, observation)
    except (ValueError, TypeError):
        return with_diagnostics(
            "other_error",
            None,
            {"detail": "invalid_json_envelope", "total_cost_usd": None},
            exit_code or 1,
            exit_code if isinstance(exit_code, int) else None,
        )

    status = classify_grok(exit_code, envelope, stderr)
    text = _envelope_text(envelope)
    stop_reason = _envelope_stop_reason(envelope)
    if status == "success" and not has_review_verdict(text):
        status = "other_error"
    if status == "success" and not _valid_grok_provenance(envelope):
        status = "provenance_failure"
    if status == "success" and not _valid_grok_completion(envelope):
        status = "completion_failure"

    session_id = _envelope_session_id(envelope)
    usage = _envelope_usage(envelope)
    total_cost = _normalize_total_cost(envelope.get("total_cost_usd"))

    if status == "provenance_failure":
        detail = _grok_provenance_detail(envelope)
    elif status == "completion_failure":
        observed = stop_reason if stop_reason is not None else "<missing>"
        detail = f"grok completion incomplete: stopReason must be end_turn, got {observed!r}"
    elif status == "success":
        detail = ""
    else:
        detail = message_from_failure(envelope, stderr)

    normalized = {
        "detail": detail,
        "session_id": session_id,
        "usage": usage,
        "total_cost_usd": total_cost,
        "text": text,
        "stopReason": stop_reason,
        "num_turns": envelope.get("num_turns"),
        "diagnostics": diagnostics(exit_code if isinstance(exit_code, int) else None),
    }
    effective_exit_code = exit_code if status == "success" or exit_code != 0 else 1
    return ReviewResult(
        status=status,
        text=text if status == "success" else None,
        envelope=normalized,
        exit_code=effective_exit_code,
    )


def message_from_failure(envelope: dict, stderr: str = "") -> str:
    for key in ("message", "detail", "text", "result"):
        value = envelope.get(key)
        if isinstance(value, str) and value.strip():
            return value[:200]
    err = (stderr or "").strip()
    return err[:200] if err else "no result"


def _create_prompt_file(marker_dir: str, prompt: str) -> str:
    fd, path = tempfile.mkstemp(prefix=".grok-prompt-", suffix=".txt", dir=marker_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(prompt)
            fh.flush()
            os.fsync(fh.fileno())
    except Exception:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    return path


def _grok_sensitive_values(settings_path: str, explicit_env: Optional[dict]) -> list:
    """Known secrets for redaction: Claude proxy values plus Grok API key envs."""
    values = list(_known_sensitive_values(settings_path, explicit_env))
    sources = [os.environ, explicit_env or {}]
    for source in sources:
        for key in _GROK_SENSITIVE_ENV_KEYS:
            value = source.get(key) if hasattr(source, "get") else None
            if isinstance(value, str) and value and value not in values:
                values.append(value)
    return values


def grok_review_gate(
    request_prompt: str,
    cd: str,
    handoff_dir: str,
    marker_path: str,
    gate_id: str,
    artifact_key: str,
    cost_log_path: str,
    output_path: Optional[str] = None,
    settings_path: str = DEFAULT_SETTINGS_PATH,
    runner: Callable = subprocess.run,
    timeout_seconds: float = 600,
    model: Optional[str] = None,
    model_help_runner: Optional[Callable] = None,
    explicit_env: Optional[dict] = None,
    resume: bool = False,
    artifact_paths: Optional[list] = None,
    session_help_runner: Optional[Callable] = None,
    mode: str = REVIEW_MODE,
    write_paths: Optional[list] = None,
) -> ReviewResult:
    """End-to-end single Grok reviewer gate (any primary -> Grok).

    Order: grok-available -> fixed caps -> reserve attempt -> invoke ->
    classify -> log cost -> commit success. A fresh session consumes an attempt
    even if it fails; --resume continues only this gate's recorded timeout.
    Every segment remains time bounded and audited. Grok has no provider USD cap.
    """
    sensitive_values = _grok_sensitive_values(settings_path, explicit_env)
    try:
        fix = resolve_review_fix(
            mode, cd, write_paths, [handoff_dir, marker_path, cost_log_path, output_path]
        )
    except (OSError, ValueError, RuntimeError) as exc:
        return ReviewResult("setup_failure", None, {
            "detail": _redact_sensitive_text(str(exc), sensitive_values)
        }, 1)
    grok_home = (explicit_env or {}).get("GROK_HOME") or os.environ.get("GROK_HOME") or os.path.expanduser("~/.grok")
    continuation = ReviewContinuation(resume=resume, cwd=cd, artifact_paths=artifact_paths or [],
                                      session_store=grok_home)
    try:
        requested_model = validate_requested_model(model)
        if (not isinstance(timeout_seconds, (int, float)) or isinstance(timeout_seconds, bool)
                or not math.isfinite(timeout_seconds) or timeout_seconds <= 0):
            raise ValueError("timeout_seconds must be finite and positive")
    except ValueError as exc:
        return gate_failure_result(
            handoff_dir,
            gate_id,
            "setup_failure",
            str(exc),
            request_prompt,
            sensitive_values,
        )

    if not grok_available():
        written = fail_closed(
            handoff_dir,
            gate_id,
            "grok_unavailable",
            "grok CLI not found on PATH",
            request_prompt,
            sensitive_values,
        )
        return ReviewResult("grok_unavailable", None, {"handoff_path": written}, exit_code=1)
    if requested_model is not None and model_help_runner is not None and (
        grok_supports_model(help_runner=model_help_runner) is False
    ):
        return gate_failure_result(
            handoff_dir,
            gate_id,
            "setup_failure",
            f"local grok does not support {MODEL_FLAG}; upgrade the grok CLI",
            request_prompt,
            sensitive_values,
        )
    if session_help_runner is not None and grok_supports_sessions(session_help_runner) is False:
        return gate_failure_result(handoff_dir, gate_id, "setup_failure",
                                   "local grok must support --session-id and --resume; upgrade the CLI",
                                   request_prompt, sensitive_values)
    if session_help_runner is not None and grok_supports_streaming_json(session_help_runner) is False:
        return gate_failure_result(
            handoff_dir,
            gate_id,
            "setup_failure",
            "local grok must support --output-format streaming-json; upgrade the CLI",
            request_prompt,
            sensitive_values,
        )

    def prepare(marker_dir: str) -> dict:
        # Fallible argv/env construction stays pre-reservation so a setup error
        # does not burn an attempt or emit a false review_started.
        prompt = request_prompt
        if resume:
            if fix is None:
                prompt = ("Continue the SAME unfinished review from the saved conversation. "
                          "Reuse your inspection progress and findings, check any remaining evidence, "
                          "and finish with the self-contained verdict. This is a timeout continuation; "
                          "the original scope and reviewed files are unchanged. Do not start a new review "
                          "or modify primary-owned files.\n\nOriginal request (unchanged):\n\n" + prompt)
            else:
                prompt = ("Continue the SAME unfinished review-and-fix gate from the saved conversation. "
                          "Reuse your inspection progress and findings, edit only the explicitly authorized "
                          "files in the dedicated worktree to fix proven findings, run focused verification, "
                          "and finish with the self-contained verdict. This is a timeout continuation; "
                          "the original snapshot and authorized write scope are unchanged. Do not start a "
                          "new review or modify files outside the authorized scope.\n\nOriginal request (unchanged):\n\n"
                          + prompt)
        prompt_path = _create_prompt_file(marker_dir, build_reviewer_prompt(prompt, fix=fix))
        try:
            argv = build_grok_command(
                prompt_file=prompt_path,
                cwd=cd,
                model=requested_model,
                session_id=continuation.session_id,
                resume=resume,
            )
        except Exception:
            try:
                if os.path.exists(prompt_path):
                    os.unlink(prompt_path)
            except OSError:
                pass
            raise
        child_env = dict(os.environ)
        if explicit_env:
            for key, value in explicit_env.items():
                if value is not None:
                    child_env[key] = value
        return {"prompt_path": prompt_path, "argv": argv, "env": child_env}

    def invoke(state: object) -> ReviewResult:
        payload = state if isinstance(state, dict) else {}
        return run_grok_review(
            list(payload.get("argv") or []),
            runner=runner,
            env=worktree_env(payload["env"]) if fix is not None else payload.get("env"),
            timeout_seconds=timeout_seconds,
            progress_context={
                "gate_id": gate_id,
                "artifact_key": artifact_key,
                "attempt": continuation.data["attempt"],
                "continuation_index": continuation.data["continuation"] if resume else None,
            },
            sensitive_values=sensitive_values,
            known_session_id=continuation.session_id,
        )

    def cleanup(state: object) -> None:
        payload = state if isinstance(state, dict) else {}
        prompt_path = payload.get("prompt_path")
        if isinstance(prompt_path, str) and os.path.exists(prompt_path):
            os.unlink(prompt_path)

    return run_review_gate(
        request_prompt=request_prompt,
        handoff_dir=handoff_dir,
        marker_path=marker_path,
        gate_id=gate_id,
        artifact_key=artifact_key,
        cost_log_path=cost_log_path,
        sensitive_values=sensitive_values,
        reviewer=_REVIEWER_NAME,
        invoke=invoke,
        output_path=output_path,
        timeout_seconds=timeout_seconds,
        requested_model=requested_model,
        provider="grok",
        prepare=prepare,
        cleanup=cleanup,
        continuation=continuation,
        fix=fix,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Run a fail-closed any-primary->Grok review gate "
            "(headless grok --prompt-file, no plugin dependency)"
        )
    )
    parser.add_argument("--request-file", required=True)
    parser.add_argument("--cd", required=True, help="trusted repository/working dir Grok reviews")
    parser.add_argument("--handoff-dir", required=True)
    parser.add_argument("--marker-path", required=True)
    parser.add_argument("--gate-id", required=True)
    parser.add_argument("--artifact-key", required=True)
    parser.add_argument("--cost-log", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--settings", default=DEFAULT_SETTINGS_PATH)
    parser.add_argument("--timeout-seconds", type=float, default=600)
    parser.add_argument("--model")
    parser.add_argument("--resume", action="store_true",
                        help="Continue this gate's recorded timeout in its original session; no new attempt")
    parser.add_argument("--artifact-path", action="append", default=[], dest="artifact_paths",
                        help="File under review, relative to --cd; hash must match on continuation (repeatable)")
    add_review_mode_arguments(parser)
    return parser


def main(argv: Optional[list] = None) -> int:
    args = _build_parser().parse_args(argv)
    with open(args.request_file, encoding="utf-8") as fh:
        request_prompt = fh.read()
    result = grok_review_gate(
        request_prompt=request_prompt,
        cd=args.cd,
        handoff_dir=args.handoff_dir,
        marker_path=args.marker_path,
        gate_id=args.gate_id,
        artifact_key=args.artifact_key,
        cost_log_path=args.cost_log,
        output_path=args.output,
        settings_path=args.settings,
        timeout_seconds=args.timeout_seconds,
        model=args.model,
        model_help_runner=subprocess.run,
        resume=args.resume,
        artifact_paths=args.artifact_paths,
        session_help_runner=subprocess.run,
        mode=args.mode,
        write_paths=args.write_path,
    )
    payload = {
        "status": result.status,
        "exit_code": result.exit_code,
        "session_id": result.envelope.get("session_id"),
        "resumable": result.envelope.get("resumable", False),
        "continuation_state_path": result.envelope.get("continuation_state_path"),
        "attempt": result.envelope.get("attempt"),
        "continuation": result.envelope.get("continuation"),
        "output_path": args.output if result.status == "success" else None,
        "handoff_path": (
            None
            if result.status == "success"
            else result.envelope.get("handoff_path")
        ),
    }
    payload.update(result.probe_handoff(args.mode))
    if "fix" in result.envelope:
        payload["fix"] = result.envelope["fix"]
    if (args.mode != REVIEW_MODE or args.write_path) and result.status == "setup_failure" and not payload["handoff_path"]:
        payload["detail"] = result.envelope.get("detail")
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    return 0 if result.status == "success" else 1


if __name__ == "__main__":
    raise SystemExit(main())
