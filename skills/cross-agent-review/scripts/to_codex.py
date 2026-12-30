"""Any primary -> Codex direct review adapter.

Asks the local Codex CLI for an unattended full-access review via `codex exec`,
WITHOUT depending on the official Codex plugin. Self-contained and
distributable (needs only the `codex` CLI on PATH for this direction).

Shared guards (round cap, redaction, fail-closed, cost log) are imported from
`common` so every direction enforces the exact same protocol.

Pure stdlib. The subprocess boundary is injectable (`runner`) so unit tests
never make real Codex calls.
"""

from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from typing import Callable, Optional
from uuid import UUID

from .continuation import ReviewContinuation
from .review_progress import LiveReviewProgress, ReviewObservation
from .review_subprocess import ReviewProcessError, decode_output, run_tracked_subprocess

from .review_fix import REVIEW_MODE, add_review_mode_arguments, resolve_review_fix, worktree_env

from .common import (
    ReviewResult,
    _CODEX_EVENT_TYPES,
    _CODEX_ITEM_TYPES,
    _known_sensitive_values,
    _redact_sensitive_text,
    fail_closed as _fail_closed,
    gate_failure_result as _gate_failure_result,
    MODEL_FLAG,
    build_reviewer_prompt,
    run_review_gate,
    validate_requested_model,
)

_REVIEWER_NAME = "Codex"
HEARTBEAT_INTERVAL_SECONDS = 30.0
PROGRESS_MIN_INTERVAL_SECONDS = 15.0


def fail_closed(*args, **kwargs):
    kwargs.setdefault("reviewer", _REVIEWER_NAME)
    return _fail_closed(*args, **kwargs)


def gate_failure_result(*args, **kwargs):
    kwargs.setdefault("reviewer", _REVIEWER_NAME)
    return _gate_failure_result(*args, **kwargs)

DEFAULT_SETTINGS_PATH = os.path.expanduser("~/.claude/settings.json")
# Auth-failure signatures in codex stderr. Specific phrases only (no bare "login").
_CODEX_AUTH_PHRASES = (
    "not logged in",
    "unauthorized",
    "forbidden",
    "authentication",
    "authenticate",
    "401",
    "403",
)


def codex_available() -> bool:
    """True when the `codex` CLI is on PATH. Portability precheck."""
    return shutil.which("codex") is not None


def codex_supports_model(
    executable: Optional[str] = None,
    help_runner: Callable = subprocess.run,
    timeout_seconds: float = 5,
) -> Optional[bool]:
    """Best-effort check that ``codex exec`` accepts the model flag."""
    exe = executable or shutil.which("codex")
    if not exe:
        return None
    try:
        completed = help_runner(
            [exe, "exec", "--help"],
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    text = (getattr(completed, "stdout", "") or "") + (getattr(completed, "stderr", "") or "")
    return None if not text.strip() else MODEL_FLAG in text


def codex_supports_sessions(help_runner: Callable = subprocess.run) -> Optional[bool]:
    """Probe native resume syntax without launching a model."""
    try:
        result = help_runner([shutil.which("codex") or "codex", "exec", "resume", "--help"],
                             capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    text = (getattr(result, "stdout", "") or "") + (getattr(result, "stderr", "") or "")
    return None if not text.strip() else all(flag in text for flag in (
        "SESSION_ID", "--json", "--output-last-message"))


class _CodexContinuation(ReviewContinuation):
    """Replace the pending identity with the CLI-issued UUID, never invent one."""

    def decorate(self, result: ReviewResult) -> ReviewResult:
        native_id = result.envelope.get("session_id")
        if result.status in {"timeout", "success"}:
            detail = None
            if self.resume:
                if native_id is not None and native_id != self.session_id:
                    detail = "resumed Codex returned a different native thread UUID"
            else:
                try:
                    UUID(native_id)
                except (ValueError, TypeError, AttributeError):
                    detail = "Codex did not return a verified native thread UUID; timeout cannot be resumed"
                else:
                    self.data["session_id"] = native_id
            if detail:
                result = ReviewResult("provenance_failure", None,
                                      {**result.envelope, "detail": detail}, 1)
        return super().decorate(result)

    def require_history(self) -> None:
        # Native local history is user-owned. Inspect filenames only, never
        # copy/delete it or parse unstable transcript contents. Refuse before
        # starting a paid resume if it has been pruned or persistence was off.
        for name in ("sessions", "archived_sessions"):
            directory = Path(self.session_store) / name
            if directory.is_dir() and any(
                p.is_file() and p.stat().st_size > 0
                for p in directory.rglob("rollout-*-" + self.session_id + ".jsonl")
            ):
                return
        raise ValueError("original Codex native history is missing; cannot resume this gate")


def build_codex_command(
    cd: str,
    last_message_path: str,
    output_schema: Optional[str] = None,
    skip_git_repo_check: bool = True,
    model: Optional[str] = None,
    session_id: Optional[str] = None,
) -> list:
    """Assemble an unattended full-access `codex exec` argv.

    The sandbox and approval bypass are hardcoded rather than caller-tunable:
    review subprocesses may use verification tools and write their requested
    review output without stalling for non-interactive confirmation. The review
    prompt still forbids modifying the reviewed artifact or primary-owned
    state. Review instructions are passed via stdin, never argv.
    """
    argv = [
        "codex",
        "exec",
        # Keep both flags: the sandbox mode declares the intended full-access
        # profile, while the bypass flag guarantees non-interactive execution.
        "--sandbox",
        "danger-full-access",
        "--dangerously-bypass-approvals-and-sandbox",
        "--json",
        "--output-last-message",
        last_message_path,
        "-C",
        cd,
    ]
    if not isinstance(cd, str) or not cd.strip():
        raise ValueError("cd must be a non-empty path")
    if not isinstance(last_message_path, str) or not last_message_path.strip():
        raise ValueError("last_message_path must be a non-empty path")
    if skip_git_repo_check:
        argv.append("--skip-git-repo-check")
    requested_model = validate_requested_model(model)
    if requested_model is not None:
        argv.append(f"--model={requested_model}")
    if output_schema:
        argv += ["--output-schema", output_schema]
    if session_id is not None:
        try:
            UUID(session_id)
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("resume requires an exact recorded session UUID") from exc
        # Parent exec options precede the resume subcommand: resume's parser
        # does not accept -C/--sandbox. '-' keeps the request on stdin.
        argv += ["resume", session_id, "-"]
    return argv


def classify_codex(exit_code: int, last_message_text: Optional[str], stderr: str = "") -> str:
    """Classify a codex exec run: 'success' | 'auth_failure' | 'other_error'.

    Readiness is judged by a real result (non-empty last message on exit 0),
    never by a status command.
    """
    text = last_message_text if isinstance(last_message_text, str) else ""
    err = (stderr or "").lower()
    if exit_code != 0 and any(phrase in err for phrase in _CODEX_AUTH_PHRASES):
        return "auth_failure"
    if exit_code == 0 and text.strip():
        return "success"
    return "other_error"


# --- provenance: verified success contract + diagnostic-only drift hints ------
#
# ONLY the source-verified paths below may gate a successful review (codex
# rust-v0.144.1, `codex-rs/exec/src/exec_events.rs`): a session id from a
# `thread.started` event's `thread_id`, and a token pair from a `turn.completed`
# event's `usage.{input_tokens,output_tokens}`. Requiring both the event type
# and the exact field keeps a foreign/partial signal from being mistaken for
# provenance. Nothing is ever fabricated; a missing verified pair fails closed.
#
# The stream is UNVERSIONED, so if codex renames these we must NOT silently
# accept a guessed alias as success (that would persist an unverified review).
# Instead we fail closed loudly and record diagnostic hints — observed event
# types plus any conventional alias names seen — so a human can add the new
# names to the verified contract WITH fresh source evidence. Alias names never
# flip provenance_failure into success.
_VERIFIED_SESSION_EVENT = "thread.started"
_VERIFIED_SESSION_KEY = "thread_id"
_VERIFIED_USAGE_EVENT = "turn.completed"
_REQUIRED_USAGE_KEYS = ("input_tokens", "output_tokens")
# Verified optional fields on the codex usage struct — captured for telemetry
# when present, never required for validity.
_OPTIONAL_TOKEN_KEYS = ("cached_input_tokens", "reasoning_output_tokens")
# Diagnostic-only alias names (NOT accepted as provenance). Seeing one on a
# failed gate signals a likely schema rename worth investigating.
_DIAGNOSTIC_SESSION_KEYS = ("session_id", "threadId", "sessionId")
_DIAGNOSTIC_USAGE_KEYS = ("prompt_tokens", "completion_tokens")


def _nonneg_int(value: object) -> Optional[int]:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _verified_session_id(event: dict, event_type: object) -> Optional[str]:
    """Session id from the verified `thread.started` + `thread_id` path only.

    Exact-key on the verified event type, so a collab field like
    `sender_thread_id` or an item/tool id is never mistaken for the session id.
    """
    if event_type != _VERIFIED_SESSION_EVENT:
        return None
    value = event.get(_VERIFIED_SESSION_KEY)
    if isinstance(value, str) and value.strip():
        return value
    return None


def _verified_usage(event: dict, event_type: object) -> Optional[dict]:
    """Token pair from the verified `turn.completed` + `usage` path only.

    Requires a complete non-negative ``input_tokens``/``output_tokens`` pair;
    captures the verified optional cached/reasoning fields when present.
    """
    if event_type != _VERIFIED_USAGE_EVENT:
        return None
    usage = event.get("usage")
    if not isinstance(usage, dict):
        return None
    input_tokens = _nonneg_int(usage.get("input_tokens"))
    output_tokens = _nonneg_int(usage.get("output_tokens"))
    if input_tokens is None or output_tokens is None:
        return None
    normalized = {"input_tokens": input_tokens, "output_tokens": output_tokens}
    for extra in _OPTIONAL_TOKEN_KEYS:
        value = _nonneg_int(usage.get(extra))
        if value is not None:
            normalized[extra] = value
    return normalized


def _collect_drift_hints(event: dict, event_type: object, hints: set) -> None:
    """Record conventional alias names for diagnosis only (never for success)."""
    label = event_type if isinstance(event_type, str) else "<untyped>"
    for key in _DIAGNOSTIC_SESSION_KEYS:
        value = event.get(key)
        if isinstance(value, str) and value.strip():
            hints.add(f"{label}:{key}")
    for container_key in ("usage", "token_usage"):
        usage = event.get(container_key)
        if isinstance(usage, dict):
            for key in _DIAGNOSTIC_USAGE_KEYS:
                if key in usage:
                    hints.add(f"{label}:{container_key}.{key}")


# Map native Codex activity to the shared progress states.
_ITEM_EVENTS = {"item.started": "ACTIVE", "item.updated": "ACTIVE", "item.completed": "DONE"}
_TERMINAL_EVENTS = frozenset({_VERIFIED_USAGE_EVENT, "turn.failed"})
_ACTIVITY_EVENTS = frozenset({"turn.started", *_ITEM_EVENTS})


class _CodexObservation(ReviewObservation):
    """Fold known lifecycle events for diagnostics without accepting new provenance."""

    def observe(self, obj: dict) -> Optional[str]:
        event_type = obj.get("type")
        if not isinstance(event_type, str) or event_type not in _CODEX_EVENT_TYPES:
            return None
        self.events += 1
        self.last_event_type = event_type
        if event_type == _VERIFIED_SESSION_EVENT and _verified_session_id(obj, event_type):
            self.init_received = True
            return "init"
        if event_type in _TERMINAL_EVENTS:
            self.result_received = True
            return "result"
        if event_type in _ACTIVITY_EVENTS:
            self.step_count += 1
            item = obj.get("item")
            item_type = item.get("type") if isinstance(item, dict) else None
            self.last_step_type = item_type if isinstance(item_type, str) and item_type in _CODEX_ITEM_TYPES else None
            self.last_step_state = _ITEM_EVENTS.get(event_type)
            if isinstance(item, dict) and item.get("status") == "failed":
                self.last_step_state = "ERROR"
            return "step_update"
        return None


class _CodexProgressTracker(LiveReviewProgress):
    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs, heartbeat_interval=HEARTBEAT_INTERVAL_SECONDS)
        self.observation = _CodexObservation()

    def _observe_event(self, obj: dict, now: float, direct_batch: list) -> None:
        observation = self.observation
        previous_count = observation.events
        progress_event = observation.observe(obj)
        if observation.events != previous_count:
            self._record_event(observation.last_event_type, now)
        if progress_event == "init":
            session_id = _verified_session_id(obj, observation.last_event_type)
            try:
                UUID(session_id)
            except (ValueError, TypeError, AttributeError):
                return
            self._session_id = session_id
        elif progress_event == "step_update":
            self._step_update_count = observation.step_count
            self._last_step_type = observation.last_step_type
            self._last_step_state = observation.last_step_state
            item = obj.get("item")
            item_id = item.get("id") if isinstance(item, dict) else None
            signature = (observation.last_event_type, self._last_step_type, self._last_step_state, item_id)
            self._emit_step_throttled(signature, now, direct_batch, PROGRESS_MIN_INTERVAL_SECONDS)
            return
        if progress_event is not None:
            self._emit_locked(progress_event, now, direct_batch)




def _parse_codex_json_stream(
    stdout: str, observation: Optional[_CodexObservation] = None
) -> dict:
    """Extract verified provenance from a `codex exec --json` event stream.

    Takes the first verified session id and the last verified usage pair (final
    usage is cumulative). Records ``observed_types`` and ``drift_hints`` for
    failure diagnosis only. Codex reports no USD cost. Unparseable lines skipped.
    """
    meta: dict = {}
    observed_types: list = []
    drift_hints: set = set()
    last_usage: Optional[dict] = None
    for raw in (stdout or "").split("\n"):
        line = raw.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except (ValueError, TypeError, RecursionError):
            continue
        if not isinstance(event, dict):
            continue
        if observation is not None:
            observation.observe(event)
        event_type = event.get("type")
        if isinstance(event_type, str):
            observed_types.append(event_type)
        if "session_id" not in meta:
            session_id = _verified_session_id(event, event_type)
            if session_id is not None:
                meta["session_id"] = session_id
        usage = _verified_usage(event, event_type)
        if usage is not None:
            last_usage = usage
        _collect_drift_hints(event, event_type, drift_hints)
    if last_usage is not None:
        meta["usage"] = last_usage
    meta["observed_types"] = observed_types
    meta["drift_hints"] = sorted(drift_hints)
    return meta


def _valid_codex_provenance(meta: dict) -> bool:
    session_id = meta.get("session_id")
    usage = meta.get("usage")
    return (
        isinstance(session_id, str)
        and bool(session_id.strip())
        and isinstance(usage, dict)
        and all(
            isinstance(usage.get(key), int)
            and not isinstance(usage.get(key), bool)
            and usage[key] >= 0
            for key in _REQUIRED_USAGE_KEYS
        )
    )


def _run_codex_subprocess(
    argv: list,
    *,
    env: Optional[dict],
    input: Optional[str],
    capture_output: bool,
    text: bool,
    timeout: float,
    tracker: Optional[_CodexProgressTracker] = None,
):
    """Own the CLI launcher and native child under a single bounded runner."""
    return run_tracked_subprocess(
        argv,
        reviewer=_REVIEWER_NAME,
        env=env,
        input_bytes=(input or "").encode("utf-8"),
        timeout=timeout,
        text=text,
        tracker=tracker,
        platform=os.name,
    )


def run_codex_review(
    argv: list,
    last_message_path: str,
    runner: Callable = subprocess.run,
    env: Optional[dict] = None,
    timeout_seconds: float = 600,
    prompt: Optional[str] = None,
    progress_context: Optional[dict] = None,
    sensitive_values: Optional[list] = None,
) -> ReviewResult:
    """Invoke `codex exec` with instructions on stdin; read the last message.

    Parses the `--json` stdout stream for session/thread id and token usage so
    the persisted review and cost log carry real provenance instead of
    `unknown`/fake-0 (P1-c). Codex reports no USD, so `total_cost_usd` is None.
    """
    started = time.monotonic()
    tracker = None
    if progress_context:
        context = dict(progress_context)
        context.setdefault("sensitive_values", sensitive_values)
        tracker = _CodexProgressTracker(**context, start_monotonic=started)
    observation = _CodexObservation()

    def diagnostics(exit_code: Optional[int] = None) -> dict:
        since = tracker.seconds_since_matching_event(observation) if tracker is not None else None
        return observation.diagnostics(time.monotonic() - started, since, exit_code)

    try:
        try:
            invoke_runner = _run_codex_subprocess if runner is subprocess.run else runner
            runner_kwargs = {"tracker": tracker} if invoke_runner is _run_codex_subprocess and tracker else {}
            completed = invoke_runner(
                argv,
                env=env,
                input=prompt,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                **runner_kwargs,
            )
        finally:
            if tracker is not None:
                tracker.close()
    except subprocess.TimeoutExpired as exc:
        meta = _parse_codex_json_stream(decode_output(exc.stdout), observation)
        status = "other_error" if observation.result_received else "timeout"
        detail = (
            "Codex emitted a terminal turn event but the subprocess timed out"
            if observation.result_received
            else "review subprocess timed out; no completed review"
        )
        return ReviewResult(status, None, {
            "error_type": "TimeoutExpired", "session_id": meta.get("session_id"),
            "total_cost_usd": None,
            "detail": detail,
            "diagnostics": diagnostics(),
        }, 1)
    except (OSError, subprocess.SubprocessError, RuntimeError, UnicodeError) as exc:
        if isinstance(exc, ReviewProcessError):
            _parse_codex_json_stream(decode_output(exc.stdout), observation)
        return ReviewResult(
            status="other_error",
            text=None,
            envelope={
                "error_type": type(exc).__name__,
                "detail": _redact_sensitive_text(str(exc), sensitive_values)[:200],
                "total_cost_usd": None,
                "diagnostics": diagnostics(),
            },
            exit_code=1,
        )
    exit_code = getattr(completed, "returncode", 1)
    stderr = decode_output(getattr(completed, "stderr", ""))
    stdout = decode_output(getattr(completed, "stdout", ""))
    try:
        with open(last_message_path, encoding="utf-8") as fh:
            text = fh.read()
    except (OSError, UnicodeError):
        text = None
    meta = _parse_codex_json_stream(stdout, observation)
    observed_types = meta.pop("observed_types", [])
    drift_hints = meta.pop("drift_hints", [])
    status = classify_codex(exit_code, text, stderr)
    if status == "success" and not _valid_codex_provenance(meta):
        status = "provenance_failure"
    effective_exit_code = exit_code if status == "success" or exit_code != 0 else 1
    if status == "provenance_failure":
        missing = []
        if not (isinstance(meta.get("session_id"), str) and meta["session_id"].strip()):
            missing.append("session_id")
        if not isinstance(meta.get("usage"), dict):
            missing.append("usage")
        # Event types and alias hints are non-sensitive labels; surfacing them
        # makes a codex schema drift diagnosable instead of a silent failure.
        seen = sorted(set(observed_types))[:20]
        hint = (
            f"; saw unverified alias fields {drift_hints} — codex may have "
            "renamed its schema, add them to the verified contract in "
            "to_codex.py only with fresh source evidence"
            if drift_hints
            else ""
        )
        detail = (
            f"codex provenance incomplete: missing verified {missing}; "
            f"observed event types={seen or 'none'}{hint}"
        )
    else:
        detail = _redact_sensitive_text(stderr, sensitive_values)[:200]
    envelope = {
        "detail": detail,
        "session_id": meta.get("session_id"),
        "usage": meta.get("usage"),
        "diagnostics": diagnostics(exit_code),
        "total_cost_usd": None,  # Codex reports token usage, not USD; never fake 0.
    }
    return ReviewResult(
        status=status,
        text=text if status == "success" else None,
        envelope=envelope,
        exit_code=effective_exit_code,
    )


def _create_last_message_file(marker_dir: str) -> str:
    fd, path = tempfile.mkstemp(prefix=".codex-last-", suffix=".txt", dir=marker_dir)
    os.close(fd)
    return path


def codex_review_gate(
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
    resume: bool = False,
    artifact_paths: Optional[list] = None,
    session_help_runner: Optional[Callable] = None,
    mode: str = REVIEW_MODE,
    write_paths: Optional[list] = None,
) -> ReviewResult:
    """End-to-end single Codex reviewer gate (any primary -> Codex).

    Order: codex-available -> fixed caps -> reserve attempt -> invoke ->
    classify -> log cost -> commit success. A started call consumes an attempt
    even if it fails, preventing unbounded retries. The subprocess uses the
    same unattended full-access execution contract as the Claude direction.
    """
    sensitive_values = _known_sensitive_values(settings_path, os.environ)
    try:
        fix = resolve_review_fix(
            mode, cd, write_paths, [handoff_dir, marker_path, cost_log_path, output_path]
        )
    except (OSError, ValueError, RuntimeError) as exc:
        return ReviewResult("setup_failure", None, {
            "detail": _redact_sensitive_text(str(exc), sensitive_values)
        }, 1)
    try:
        requested_model = validate_requested_model(model)
        if (not isinstance(timeout_seconds, (int, float)) or isinstance(timeout_seconds, bool)
                or not math.isfinite(timeout_seconds) or timeout_seconds <= 0):
            raise ValueError("timeout_seconds must be finite and positive")
        if not isinstance(cd, str) or not cd.strip() or not os.path.isdir(cd):
            raise ValueError("cd must reference an existing working directory")
    except ValueError as exc:
        return gate_failure_result(
            handoff_dir,
            gate_id,
            "setup_failure",
            str(exc),
            request_prompt,
            sensitive_values,
        )

    if not codex_available():
        written = fail_closed(
            handoff_dir, gate_id, "codex_unavailable",
            "codex CLI not found on PATH", request_prompt, sensitive_values,
        )
        return ReviewResult("codex_unavailable", None, {"handoff_path": written}, exit_code=1)
    if requested_model is not None and model_help_runner is not None and (
        codex_supports_model(help_runner=model_help_runner) is False
    ):
        return gate_failure_result(
            handoff_dir,
            gate_id,
            "setup_failure",
            f"local codex does not support {MODEL_FLAG}; upgrade the codex CLI",
            request_prompt,
            sensitive_values,
        )

    if session_help_runner is not None and codex_supports_sessions(session_help_runner) is False:
        return gate_failure_result(handoff_dir, gate_id, "setup_failure",
                                   "local codex does not support exec resume with JSON output",
                                   request_prompt, sensitive_values)
    native_home = os.path.realpath(os.path.expanduser(os.environ.get("CODEX_HOME") or "~/.codex"))
    continuation = _CodexContinuation(resume=resume, cwd=cd,
                                      artifact_paths=artifact_paths or [], session_store=native_home)

    def prepare(marker_dir: str) -> dict:
        if resume:
            continuation.require_history()
        # Fallible argv construction stays pre-reservation.
        last_message_path = _create_last_message_file(marker_dir)
        try:
            argv = build_codex_command(
                cd=cd,
                last_message_path=last_message_path,
                model=requested_model,
                session_id=continuation.session_id if resume else None,
            )
        except Exception:
            try:
                if os.path.exists(last_message_path):
                    os.unlink(last_message_path)
            except OSError:
                pass
            raise
        return {
            "last_message_path": last_message_path,
            "argv": argv,
            "prompt": build_reviewer_prompt(
                (
                    (
                        "Continue the SAME unfinished review-and-fix gate in this original session. "
                        "Use its saved progress, edit only the explicitly authorized files in the "
                        "dedicated worktree, and do not start a new independent review.\n\n"
                        if fix is not None
                        else "Continue the SAME unfinished review in this original session. "
                        "Use its saved progress; do not start a new independent review.\n\n"
                    )
                    if resume
                    else ""
                )
                + request_prompt, fix=fix),
        }

    def invoke(state: object) -> ReviewResult:
        payload = state if isinstance(state, dict) else {}
        last_message_path = str(payload.get("last_message_path") or "")
        return run_codex_review(
            list(payload.get("argv") or []),
            last_message_path,
            runner=runner,
            env=worktree_env(os.environ) if fix is not None else None,
            timeout_seconds=timeout_seconds,
            prompt=payload.get("prompt"),
            progress_context={
                "gate_id": gate_id,
                "artifact_key": artifact_key,
                "attempt": continuation.data["attempt"],
                "continuation_index": continuation.data["continuation"] if resume else None,
            },
            sensitive_values=sensitive_values,
        )

    def cleanup(state: object) -> None:
        payload = state if isinstance(state, dict) else {}
        last_message_path = payload.get("last_message_path")
        if isinstance(last_message_path, str) and os.path.exists(last_message_path):
            os.unlink(last_message_path)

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
        provider="codex",
        prepare=prepare,
        cleanup=cleanup,
        continuation=continuation,
        fix=fix,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run a fail-closed any-primary->Codex review gate (direct codex CLI, no plugin)"
    )
    parser.add_argument("--request-file", required=True)
    parser.add_argument("--cd", required=True, help="trusted repository/working dir Codex reviews")
    parser.add_argument("--handoff-dir", required=True)
    parser.add_argument("--marker-path", required=True)
    parser.add_argument("--gate-id", required=True)
    parser.add_argument("--artifact-key", required=True)
    parser.add_argument("--cost-log", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--settings", default=DEFAULT_SETTINGS_PATH)
    parser.add_argument("--timeout-seconds", type=float, default=600)
    parser.add_argument("--model")
    parser.add_argument("--resume", action="store_true", help="Continue this gate's recorded timeout in its original session")
    parser.add_argument("--artifact-path", action="append", default=[], dest="artifact_paths")
    add_review_mode_arguments(parser)
    return parser


def main(argv: Optional[list] = None) -> int:
    args = _build_parser().parse_args(argv)
    with open(args.request_file, encoding="utf-8") as fh:
        request_prompt = fh.read()
    result = codex_review_gate(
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
