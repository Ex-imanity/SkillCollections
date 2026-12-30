"""Any primary -> ClaudeCode review adapter.

Fail-closed bridge that asks a ClaudeCode reviewer for a verdict via `claude -p`,
with fresh sessions for new gates and explicit continuation for recorded timeouts.

Design decisions (user-confirmed 2026-07-21):
- Credential = verify-then-fallback: prefer the persisted ~/.claude/settings.json
  `env` block; only inject explicit proxy vars if that block is missing.
- Readiness is judged by a real result envelope, never by `claude auth status`.
- Cost is treated as real: cap rounds tightly and log total_cost_usd per gate.
- Fail closed: any non-success writes a durable handoff and returns no text.

Shared protocol helpers live in `common`. Pure stdlib. The subprocess boundary
is injectable (`runner`) so unit tests never make real model calls.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from typing import Callable, Optional
from uuid import UUID

from .continuation import ReviewContinuation
from .review_progress import LiveReviewProgress, ReviewObservation, safe_label
from .review_subprocess import ReviewProcessError, decode_output, run_tracked_subprocess

from .review_fix import REVIEW_MODE, add_review_mode_arguments, resolve_review_fix, worktree_env

from .common import (
    DEFAULT_SETTINGS_PATH,
    _read_env_block,
    MAX_BUDGET_FLAG,
    MODEL_FLAG,
    PROXY_ENV_KEYS,
    ReviewResult,
    _CLAUDE_EVENT_TYPES,
    _is_valid_uuid,
    _known_sensitive_values,
    _redact_sensitive_text,
    build_reviewer_prompt,
    fail_closed as _fail_closed,
    gate_failure_result as _gate_failure_result,
    has_review_verdict,
    run_review_gate,
    validate_requested_model,
)

_REVIEWER_NAME = "ClaudeCode"
HEARTBEAT_INTERVAL_SECONDS = 30.0
PROGRESS_MIN_INTERVAL_SECONDS = 15.0
_STREAM_OUTPUT_FORMAT = "stream-json"


def fail_closed(*args, **kwargs):
    kwargs.setdefault("reviewer", _REVIEWER_NAME)
    return _fail_closed(*args, **kwargs)


def gate_failure_result(*args, **kwargs):
    kwargs.setdefault("reviewer", _REVIEWER_NAME)
    return _gate_failure_result(*args, **kwargs)

INHERITED_CLAUDE_IDENTITY_KEYS = (
    "ANTHROPIC_CUSTOM_HEADERS",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_AGENT_SDK_VERSION",
)
_TRUTHFUL_CLAUDE_CLI_USER_AGENT = re.compile(
    r"^claude-cli/[0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.-]+)?$"
)
_CLAUDE_CLI_VERSION = re.compile(
    r"\b([0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.-]+)?)\b"
)
_AUTH_ERROR_STATUSES = {401, 403}
_AUTH_ERROR_PHRASES = (
    "failed to authenticate",
    "authentication failed",
    "unauthorized",
    "forbidden",
)


def claude_available() -> bool:
    """True when the `claude` CLI is on PATH. Portability precheck."""
    return shutil.which("claude") is not None


def claude_supported_flags(
    executable: Optional[str] = None,
    help_runner: Callable = subprocess.run,
    timeout_seconds: float = 5,
    env: Optional[dict] = None,
) -> Optional[set[str]]:
    """Return recognized model/budget/session flags from local help, or ``None``.

    A missing or unreadable help result is inconclusive rather than a failure.
    Callers use this one probe to avoid an extra subprocess when checking both
    the required budget flag and an explicitly requested model flag.
    """
    exe = executable or shutil.which("claude")
    if not exe:
        return None
    probe_kwargs: dict = {"capture_output": True, "text": True, "timeout": timeout_seconds}
    if env is not None:
        probe_kwargs["env"] = env
    try:
        completed = help_runner([exe, "--help"], **probe_kwargs)
    except (OSError, subprocess.SubprocessError):
        return None
    text = (getattr(completed, "stdout", "") or "") + (getattr(completed, "stderr", "") or "")
    if not text.strip():
        return None
    return {flag for flag in (MAX_BUDGET_FLAG, MODEL_FLAG, "--session-id", "--resume", _STREAM_OUTPUT_FORMAT)
            if flag in text}


def claude_supports_max_budget(
    executable: Optional[str] = None,
    help_runner: Callable = subprocess.run,
    timeout_seconds: float = 5,
    env: Optional[dict] = None,
) -> Optional[bool]:
    """Best-effort check that the local `claude` accepts ``--max-budget-usd``."""
    flags = claude_supported_flags(executable, help_runner, timeout_seconds, env)
    return None if flags is None else MAX_BUDGET_FLAG in flags


@dataclass(frozen=True)
class ClaudeCliIdentity:
    """A version proven to come from the exact binary that will be invoked."""

    executable: str
    version: str

    @property
    def user_agent(self) -> str:
        return f"claude-cli/{self.version}"


def discover_claude_cli_identity(
    version_runner: Callable = subprocess.run,
    timeout_seconds: float = 5,
) -> ClaudeCliIdentity:
    """Resolve local `claude` and derive its truthful compatibility identity.

    This is a local version probe only. It never sends a model request or reads
    credentials. The returned executable is also used for the review command,
    preventing a PATH change from separating the advertised version and caller.
    """
    executable = shutil.which("claude")
    if not executable:
        raise ValueError("claude CLI is not available on PATH")
    try:
        completed = version_runner(
            [executable, "--version"],
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"unable to read local claude version: {exc}") from exc
    if completed.returncode != 0:
        raise ValueError("local claude --version exited non-zero")
    version_match = _CLAUDE_CLI_VERSION.search(completed.stdout or "")
    if not version_match:
        raise ValueError("local claude --version did not contain a semantic version")
    identity = ClaudeCliIdentity(executable=executable, version=version_match.group(1))
    if not _TRUTHFUL_CLAUDE_CLI_USER_AGENT.fullmatch(identity.user_agent):
        raise ValueError("local claude version is not a supported semantic version")
    return identity


@dataclass
class Readiness:
    """Where the live credential comes from. Never carries the token value."""

    credential_source: str  # 'settings-env' | 'explicit-inject' | 'inherited'
    base_url: Optional[str]
    token_present: bool

    def __repr__(self) -> str:  # defensive: keep token out of any dump
        return (
            f"Readiness(credential_source={self.credential_source!r}, "
            f"base_url={'[REDACTED]' if self.base_url else None}, "
            f"token_present={self.token_present!r})"
        )



def check_readiness(
    settings_path: str = DEFAULT_SETTINGS_PATH,
    explicit_env: Optional[dict] = None,
) -> Readiness:
    """Verify-then-fallback credential source.

    1. If both proxy keys are non-empty in settings.json, use 'settings-env'.
    2. Else if explicit_env supplies both non-empty keys, use 'explicit-inject'.
    3. Else 'inherited': no proxy gateway is configured, so let the local
       `claude` CLI use whatever auth it already holds (subscription/OAuth
       login in the default config dir, or an ambient ANTHROPIC_API_KEY). This
       is the common case for installers not behind a custom gateway. Actual
       auth is still judged on the real result envelope, never pre-asserted;
       an unauthenticated CLI classifies as `auth_failure` and fails closed.
    """
    env = _read_env_block(settings_path)
    if env.get("ANTHROPIC_BASE_URL") and env.get("ANTHROPIC_AUTH_TOKEN"):
        return Readiness(
            credential_source="settings-env",
            base_url=env.get("ANTHROPIC_BASE_URL"),
            token_present=True,
        )
    if (
        explicit_env
        and explicit_env.get("ANTHROPIC_BASE_URL")
        and explicit_env.get("ANTHROPIC_AUTH_TOKEN")
    ):
        return Readiness(
            credential_source="explicit-inject",
            base_url=explicit_env.get("ANTHROPIC_BASE_URL"),
            token_present=True,
        )
    return Readiness(credential_source="inherited", base_url=None, token_present=False)


def resolve_subprocess_env(
    readiness: Readiness,
    explicit_env: Optional[dict] = None,
    settings_path: str = DEFAULT_SETTINGS_PATH,
    claude_config_dir: Optional[str] = None,
    claude_cli_identity: Optional[str] = None,
) -> dict:
    """Build a deterministic child environment without exposing credentials in artifacts."""
    child = dict(os.environ)
    for key in INHERITED_CLAUDE_IDENTITY_KEYS:
        child.pop(key, None)
    if claude_cli_identity is not None:
        if not _TRUTHFUL_CLAUDE_CLI_USER_AGENT.fullmatch(claude_cli_identity):
            raise ValueError(
                "claude_cli_identity must identify the real CLI as claude-cli/<semantic-version>"
            )
        child["ANTHROPIC_CUSTOM_HEADERS"] = f"User-Agent: {claude_cli_identity}"
    if readiness.credential_source == "settings-env":
        settings_env = _read_env_block(settings_path)
        for key in PROXY_ENV_KEYS:
            value = settings_env.get(key)
            if not value:
                raise ValueError(f"configured {key} disappeared before invocation")
            child[key] = value
        if claude_config_dir:
            child["CLAUDE_CONFIG_DIR"] = claude_config_dir
    elif readiness.credential_source == "explicit-inject" and explicit_env:
        for key in PROXY_ENV_KEYS:
            if explicit_env.get(key):
                child[key] = explicit_env[key]
        if claude_config_dir:
            child["CLAUDE_CONFIG_DIR"] = claude_config_dir
    return child

# --- command assembly --------------------------------------------------------

def build_command(
    request_prompt: str,
    add_dirs: Optional[list] = None,
    max_budget_usd: Optional[float] = None,
    claude_executable: str = "claude",
    model: Optional[str] = None,
    session_id: Optional[str] = None,
    resume: bool = False,
) -> list:
    """Assemble the unattended full-access `claude -p` argv.

    The request prompt is intentionally excluded from argv and sent through
    stdin by `run_review`, avoiding argument-size and flag-parsing hazards.
    Every new gate starts fresh. Explicit continuation only restores the UUID
    recorded for an unfinished timeout; completed re-reviews carry new evidence.
    """
    argv = [
        claude_executable,
        "-p",
        "--output-format",
        _STREAM_OUTPUT_FORMAT,
        "--verbose",
        "--input-format",
        "text",
        "--permission-mode",
        "bypassPermissions",
        "--dangerously-skip-permissions",
    ]
    requested_model = validate_requested_model(model)
    if requested_model is not None:
        argv.append(f"--model={requested_model}")
    if session_id is not None:
        try:
            UUID(session_id)
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("session_id must be an exact UUID") from exc
        argv.append(("--resume=" if resume else "--session-id=") + session_id)
    elif resume:
        raise ValueError("resume requires a recorded session UUID")
    for d in add_dirs or []:
        argv += ["--add-dir", d]
    if max_budget_usd is not None:
        if max_budget_usd <= 0:
            raise ValueError("max_budget_usd must be positive")
        argv += ["--max-budget-usd", str(max_budget_usd)]
    return argv

# --- envelope classification -------------------------------------------------

def classify_envelope(exit_code: int, envelope: dict) -> str:
    """Classify a `claude -p` result object (the final stream-json `result` event).

    Returns 'success' | 'auth_failure' | 'other_error'. Readiness is decided
    here on the real envelope, never on `claude auth status`.
    """
    raw_status = envelope.get("api_error_status")
    try:
        status = int(raw_status) if raw_status is not None else None
    except (TypeError, ValueError):
        status = raw_status
    result = envelope.get("result")
    result_text = result if isinstance(result, str) else ""
    is_error = envelope.get("is_error") is True
    has_auth_phrase = any(phrase in result_text.lower() for phrase in _AUTH_ERROR_PHRASES)
    if status in _AUTH_ERROR_STATUSES or ((exit_code != 0 or is_error) and has_auth_phrase):
        return "auth_failure"
    if (
        exit_code == 0
        and envelope.get("is_error") is False
        and status is None
        and isinstance(result, str)
        and bool(result.strip())
    ):
        return "success"
    return "other_error"

# --- live progress -----------------------------------------------------------

_BLOCK_STEP_TYPES = {
    "tool_use": "tool",
    "tool_result": "tool",
    "thinking": "thinking",
    "redacted_thinking": "thinking",
    "text": "agent_response",
}
_MAX_REPORTED_MCP_SERVERS = 16
_MCP_SERVER_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
_MCP_SERVER_STATES = frozenset({"pending", "failed", "needs-auth", "disabled"})
_CLAUDE_MESSAGE_TYPES = frozenset({"assistant", "user", "result"})
_CLAUDE_SYSTEM_SUBTYPES = _CLAUDE_EVENT_TYPES - _CLAUDE_MESSAGE_TYPES - {"system"}


def _mcp_servers_not_connected(servers: object) -> Optional[list]:
    """Return `name:status` for each `init` MCP server not yet connected, or None without a list.

    Names outside `[A-Za-z0-9_.-]` and unknown states are reported as `?`.
    """
    if not isinstance(servers, list):
        return None
    pending = []
    for server in servers:
        if not isinstance(server, dict) or server.get("status") == "connected":
            continue
        name = server.get("name")
        status = server.get("status")
        name = name if isinstance(name, str) and _MCP_SERVER_NAME.match(name) else "?"
        status = status if status in _MCP_SERVER_STATES else "?"
        pending.append(f"{name}:{status}")
    return pending[:_MAX_REPORTED_MCP_SERVERS]


class _ClaudeObservation(ReviewObservation):
    """Fold stream-json lifecycle events; message text, tool input and tool output are never kept."""

    def __init__(self) -> None:
        super().__init__()
        self.mcp_servers_not_connected: Optional[list] = None

    def observe(self, obj: dict) -> Optional[str]:
        """Return the progress event this native event maps to, or None."""
        kind = obj.get("type")
        if kind == "system":
            subtype = obj.get("subtype")
            label = subtype if subtype in _CLAUDE_SYSTEM_SUBTYPES else "system"
        elif kind in _CLAUDE_MESSAGE_TYPES:
            label = kind
        else:
            return None
        self.events += 1
        self.last_event_type = label
        if label == "init":
            self.init_received = True
            self.mcp_servers_not_connected = _mcp_servers_not_connected(obj.get("mcp_servers"))
            return "init"
        if label == "result":
            self.result_received = True
            return "result"
        if kind not in ("assistant", "user"):
            return None
        message = obj.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        previous_steps = self.step_count
        for block in content if isinstance(content, list) else ():
            block_type = block.get("type") if isinstance(block, dict) else None
            step_type = _BLOCK_STEP_TYPES.get(block_type) if isinstance(block_type, str) else None
            if step_type is None:
                continue
            self.step_count += 1
            self.last_step_type = step_type
            if block_type == "tool_use":
                self.last_step_state = "ACTIVE"
                self.last_tool_name = safe_label(block.get("name")) or self.last_tool_name
            elif block_type == "tool_result":
                self.last_step_state = "ERROR" if block.get("is_error") is True else "DONE"
            else:
                self.last_step_state = "DONE"
        return "step_update" if self.step_count != previous_steps else None

    def diagnostics(self, *args, **kwargs) -> dict:
        result = super().diagnostics(*args, **kwargs)
        if self.mcp_servers_not_connected is not None:
            result["mcp_servers_not_connected"] = list(self.mcp_servers_not_connected)
        return result


class _ClaudeProgressTracker(LiveReviewProgress):
    def __init__(self, *, known_session_id: Optional[str] = None, **kwargs) -> None:
        super().__init__(**kwargs, heartbeat_interval=HEARTBEAT_INTERVAL_SECONDS)
        self.observation = _ClaudeObservation()
        self._known_session_id = known_session_id if _is_valid_uuid(known_session_id) else None

    def _observe_event(self, obj: dict, now: float, direct_batch: list) -> None:
        observation = self.observation
        previous_events = observation.events
        progress_event = observation.observe(obj)
        if observation.events == previous_events:
            return
        self._record_event(observation.last_event_type, now)
        if progress_event == "init":
            if self._known_session_id is not None and obj.get("session_id") == self._known_session_id:
                self._session_id = self._known_session_id
            self._emit_locked("init", now, direct_batch)
        elif progress_event == "step_update":
            self._step_update_count = observation.step_count
            self._last_step_type = observation.last_step_type
            self._last_step_state = observation.last_step_state
            self._last_tool_name = observation.last_tool_name
            signature = (observation.last_event_type, self._last_step_type,
                         self._last_step_state, self._last_tool_name)
            self._emit_step_throttled(signature, now, direct_batch, PROGRESS_MIN_INTERVAL_SECONDS)
        elif progress_event == "result":
            self._emit_locked("result", now, direct_batch)


def _load_claude_stdout(stdout: str, observation: _ClaudeObservation) -> Optional[dict]:
    """Return the last `result` event, or a legacy single JSON envelope; None when neither exists.

    Every stream-json event is folded into ``observation``.
    """
    envelope = None
    for raw in stdout.split("\n"):
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except (ValueError, TypeError, RecursionError):
            continue
        if not isinstance(obj, dict):
            continue
        observation.observe(obj)
        if obj.get("type") == "result":
            envelope = obj
    if envelope is not None:
        return envelope
    try:
        legacy = json.loads(stdout)
    except (ValueError, TypeError, RecursionError):
        return None
    return legacy if isinstance(legacy, dict) and "type" not in legacy else None


def _run_claude_subprocess(
    argv: list,
    *,
    env: Optional[dict],
    input: Optional[str],
    capture_output: bool,
    text: bool,
    timeout: float,
    cwd: Optional[str] = None,
    tracker: Optional[_ClaudeProgressTracker] = None,
):
    """Own the claude process tree under the shared bounded runner; the prompt goes to stdin."""
    return run_tracked_subprocess(
        argv,
        reviewer=_REVIEWER_NAME,
        env=env,
        input_bytes=(input or "").encode("utf-8"),
        timeout=timeout,
        text=text,
        tracker=tracker,
        cwd=cwd,
        platform=os.name,
    )


# --- run ---------------------------------------------------------------------

def run_review(
    argv: list,
    runner: Callable = subprocess.run,
    env: Optional[dict] = None,
    timeout_seconds: float = 600,
    request_prompt: Optional[str] = None,
    cwd: Optional[str] = None,
    progress_context: Optional[dict] = None,
    sensitive_values: Optional[list] = None,
    known_session_id: Optional[str] = None,
) -> ReviewResult:
    """Invoke `claude -p` with prompt on stdin and classify its final `result` event.

    Production streams stdout so progress reaches stderr before exit; an injected
    runner may return the legacy single JSON envelope instead.
    """
    started = time.monotonic()
    tracker = None
    if progress_context:
        context = dict(progress_context)
        context.setdefault("sensitive_values", sensitive_values)
        tracker = _ClaudeProgressTracker(**context, known_session_id=known_session_id, start_monotonic=started)
    observation = _ClaudeObservation()

    def diagnostics(exit_code: Optional[int] = None) -> dict:
        since = tracker.seconds_since_matching_event(observation) if tracker is not None else None
        return observation.diagnostics(time.monotonic() - started, since, exit_code)

    try:
        try:
            invoke_runner = _run_claude_subprocess if runner is subprocess.run else runner
            runner_kwargs = {"tracker": tracker} if invoke_runner is _run_claude_subprocess and tracker else {}
            completed = invoke_runner(
                argv,
                env=env,
                input=request_prompt,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                **({"cwd": cwd} if cwd is not None else {}),
                **runner_kwargs,
            )
        finally:
            if tracker is not None:
                tracker.close()
    except subprocess.TimeoutExpired as exc:
        _load_claude_stdout(decode_output(exc.output), observation)
        status = "other_error" if observation.result_received else "timeout"
        detail = (
            "ClaudeCode emitted a result event but the subprocess timed out"
            if observation.result_received
            else "review subprocess timed out; no completed review"
        )
        return ReviewResult(status, None, {"error_type": "TimeoutExpired", "total_cost_usd": None,
                                           "detail": detail, "diagnostics": diagnostics()}, 1)
    except (OSError, subprocess.SubprocessError, RuntimeError, UnicodeError) as exc:
        if isinstance(exc, ReviewProcessError):
            _load_claude_stdout(decode_output(exc.stdout), observation)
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
    process_exit_code = exit_code if isinstance(exit_code, int) else None
    envelope = _load_claude_stdout(decode_output(getattr(completed, "stdout", "")), observation)
    if envelope is None:
        stderr = decode_output(getattr(completed, "stderr", "")).strip()
        detail = _redact_sensitive_text(stderr, sensitive_values)[:200] or "no result event in reviewer output"
        return ReviewResult(status="other_error", text=None,
                            envelope={"detail": detail, "total_cost_usd": None,
                                      "diagnostics": diagnostics(process_exit_code)},
                            exit_code=exit_code or 1)

    status = classify_envelope(exit_code, envelope)
    if status == "success" and not has_review_verdict(envelope.get("result")):
        status = "other_error"
    text = envelope.get("result") if status == "success" else None
    effective_exit_code = exit_code if status == "success" or exit_code != 0 else 1
    return ReviewResult(
        status=status,
        text=text,
        envelope={**envelope, "diagnostics": diagnostics(process_exit_code)},
        exit_code=effective_exit_code,
    )

# --- orchestration helper ----------------------------------------------------

class _ClaudeContinuation(ReviewContinuation):
    """Keep owned proxy history only while a recorded timeout is unfinished."""
    config_dir: Optional[str] = None

    def finish(self, result: ReviewResult) -> ReviewResult:
        result = super().finish(result)
        if self.config_dir and result.status != "timeout" and (self.started or not self.resume):
            try:
                if os.path.isdir(self.config_dir):
                    shutil.rmtree(self.config_dir)
            except OSError as exc:
                result.envelope["cleanup_warning"] = f"{type(exc).__name__}: {exc}"
        return result


def review_gate(
    request_prompt: str,
    add_dirs: list,
    handoff_dir: str,
    marker_path: str,
    gate_id: str,
    artifact_key: str,
    cost_log_path: str,
    output_path: Optional[str] = None,
    settings_path: str = DEFAULT_SETTINGS_PATH,
    explicit_env: Optional[dict] = None,
    runner: Callable = subprocess.run,
    version_runner: Callable = subprocess.run,
    timeout_seconds: float = 600,
    max_budget_usd: Optional[float] = None,
    use_local_claude_cli_identity: bool = False,
    budget_help_runner: Optional[Callable] = None,
    model: Optional[str] = None,
    cd: Optional[str] = None,
    resume: bool = False,
    artifact_paths: Optional[list] = None,
    session_help_runner: Optional[Callable] = None,
    mode: str = REVIEW_MODE,
    write_paths: Optional[list] = None,
) -> ReviewResult:
    """End-to-end single review gate with all guards applied.

    Order: readiness -> fixed caps -> reserve/reuse attempt -> invoke -> classify
    -> log cost -> commit success. Only a recorded timeout can reuse its attempt.
    """
    sensitive_values = _known_sensitive_values(settings_path, explicit_env)
    try:
        fix = resolve_review_fix(
            mode, cd, write_paths, [handoff_dir, marker_path, cost_log_path, output_path],
            add_dirs=add_dirs,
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
        if cd is not None and (not isinstance(cd, str) or not cd.strip() or not os.path.isdir(cd)):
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
    if (
        not isinstance(max_budget_usd, (int, float))
        or isinstance(max_budget_usd, bool)
        or max_budget_usd <= 0
        or not math.isfinite(max_budget_usd)
    ):
        return gate_failure_result(
            handoff_dir,
            gate_id,
            "budget_required",
            "a positive user-approved max_budget_usd is required before invocation",
            request_prompt,
            sensitive_values,
        )
    if not claude_available():
        return gate_failure_result(
            handoff_dir,
            gate_id,
            "claude_unavailable",
            "claude CLI is not available on PATH",
            request_prompt,
            sensitive_values,
        )
    claude_identity = None
    claude_executable = "claude"
    if use_local_claude_cli_identity:
        try:
            local_cli = discover_claude_cli_identity(version_runner=version_runner)
        except ValueError as exc:
            return gate_failure_result(
                handoff_dir,
                gate_id,
                "setup_failure",
                str(exc),
                request_prompt,
                sensitive_values,
            )
        claude_identity = local_cli.user_agent
        claude_executable = local_cli.executable
    # Optional preflight: only run when the caller injects a help runner (the
    # CLI does; hermetic unit tests do not). A conclusive "unsupported" turns a
    # cryptic non-success envelope into a clear upgrade message; an
    # inconclusive probe never blocks.
    if budget_help_runner is not None:
        supported_flags = claude_supported_flags(
            executable=claude_executable, help_runner=budget_help_runner
        )
        if supported_flags is not None and MAX_BUDGET_FLAG not in supported_flags:
            return gate_failure_result(
                handoff_dir,
                gate_id,
                "setup_failure",
                f"local claude does not support {MAX_BUDGET_FLAG}; upgrade the claude CLI",
                request_prompt,
                sensitive_values,
            )
        if requested_model is not None and supported_flags is not None and MODEL_FLAG not in supported_flags:
            return gate_failure_result(
                handoff_dir,
                gate_id,
                "setup_failure",
                f"local claude does not support {MODEL_FLAG}; upgrade the claude CLI",
                request_prompt,
                sensitive_values,
            )
    readiness = check_readiness(settings_path=settings_path, explicit_env=explicit_env)
    if readiness.credential_source == "missing":
        written = fail_closed(
            handoff_dir,
            gate_id,
            "credential_missing",
            "no proxy token",
            request_prompt,
            sensitive_values,
        )
        return ReviewResult("credential_missing", None, {"handoff_path": written}, exit_code=1)

    if session_help_runner is not None:
        flags = claude_supported_flags(executable=claude_executable, help_runner=session_help_runner)
        if flags is not None and not {"--session-id", "--resume", _STREAM_OUTPUT_FORMAT} <= flags:
            return gate_failure_result(handoff_dir, gate_id, "setup_failure",
                                       "local claude must support --session-id, --resume and "
                                       "--output-format stream-json; upgrade the CLI",
                                       request_prompt, sensitive_values)

    working_dir = os.path.realpath(cd or os.getcwd())
    isolated = readiness.credential_source in {"settings-env", "explicit-inject"}
    store = (os.path.abspath(marker_path) + ".sessions" if isolated else
             os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"))
    continuation = _ClaudeContinuation(
        resume=resume, cwd=working_dir, artifact_paths=artifact_paths or [], session_store=store,
        binding_context={"credential_source": readiness.credential_source,
                         "add_dirs": sorted(os.path.realpath(os.path.join(working_dir, d)) for d in (add_dirs or [])),
                         "budget_ceiling_usd": float(max_budget_usd), "cli_identity": claude_identity})

    def prepare(_marker_dir: str) -> dict:
        # Proxy credentials stay in the child env. Owned config/history lives
        # under this gate until timeout continuation ends; inherited OAuth keeps
        # its existing user store. Setup remains before attempt reservation.
        argv = build_command(
            request_prompt,
            add_dirs,
            max_budget_usd=max_budget_usd,
            claude_executable=claude_executable,
            model=requested_model,
            session_id=continuation.session_id,
            resume=resume,
        )
        config_dir = None
        if isolated:
            config_dir = os.path.join(continuation.runtime_dir, "claude-config")
            if os.path.islink(config_dir):
                raise ValueError("isolated session store must not be a symlink")
            if resume and not os.path.isdir(config_dir):
                raise ValueError("retained isolated Claude session store is missing")
            os.makedirs(config_dir, mode=0o700, exist_ok=True)
            continuation.config_dir = config_dir
        try:
            child_env = resolve_subprocess_env(
                readiness,
                explicit_env,
                settings_path=settings_path,
                claude_config_dir=config_dir,
                claude_cli_identity=claude_identity,
            )
        except Exception:
            if config_dir and not resume:
                shutil.rmtree(config_dir)
            raise
        prompt = request_prompt
        if resume:
            if fix is None:
                prompt = ("Continue the SAME unfinished review from the saved conversation. Reuse your inspection "
                          "progress and finish with the self-contained verdict; do not modify primary-owned files."
                          "\n\nOriginal request (unchanged):\n\n" + prompt)
            else:
                prompt = ("Continue the SAME unfinished review-and-fix gate from the saved conversation. Reuse your "
                          "inspection progress, edit only the explicitly authorized files in the dedicated worktree "
                          "to fix proven findings, run focused verification, and finish with the self-contained "
                          "verdict; do not modify files outside the authorized scope."
                          "\n\nOriginal request (unchanged):\n\n" + prompt)
        return {
            "argv": argv,
            "env": child_env,
            "prompt": build_reviewer_prompt(prompt, fix=fix),
        }

    def invoke(state: object) -> ReviewResult:
        payload = state if isinstance(state, dict) else {}
        return run_review(
            list(payload.get("argv") or []),
            runner=runner,
            env=worktree_env(payload["env"]) if fix is not None else payload.get("env"),
            timeout_seconds=timeout_seconds,
            request_prompt=payload.get("prompt"),
            cwd=working_dir,
            progress_context={
                "gate_id": gate_id,
                "artifact_key": artifact_key,
                "attempt": continuation.data["attempt"],
                "continuation_index": continuation.data["continuation"] if resume else None,
            },
            sensitive_values=sensitive_values,
            known_session_id=continuation.session_id,
        )

    def failure_detail(result: ReviewResult) -> str:
        if result.status in {"fix_scope_violation", "fix_incomplete", "fix_verification_failure"}:
            return result.envelope.get("detail") or "no result"
        value = result.envelope.get("result") if isinstance(result.envelope, dict) else None
        if isinstance(value, str) and value.strip():
            return value
        return result.envelope.get("detail") or "no result"

    def cost_extra(_result: ReviewResult) -> dict:
        # Preserve the native cost and audit the unchanged approved ceiling;
        # do not infer a new cross-process dollar allowance from continuation.
        return {"max_budget_usd": max_budget_usd}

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
        prepare=prepare,
        failure_detail=failure_detail,
        cost_extra=cost_extra,
        continuation=continuation,
        fix=fix,
    )

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run a fail-closed any-primary -> ClaudeCode review gate")
    parser.add_argument("--request-file", required=True)
    parser.add_argument("--add-dir", action="append", default=[])
    parser.add_argument("--cd", help="Reviewer working directory (default: caller CWD)")
    parser.add_argument("--handoff-dir", required=True)
    parser.add_argument("--marker-path", required=True)
    parser.add_argument("--gate-id", required=True)
    parser.add_argument("--artifact-key", required=True)
    parser.add_argument("--cost-log", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--settings", default=DEFAULT_SETTINGS_PATH)
    parser.add_argument("--timeout-seconds", type=float, default=600)
    parser.add_argument("--max-budget-usd", type=float, required=True)
    parser.add_argument("--model")
    parser.add_argument("--resume", action="store_true", help="Continue this gate's recorded timeout in its original session")
    parser.add_argument("--artifact-path", action="append", default=[], dest="artifact_paths")
    parser.add_argument(
        "--gateway-compat-cli-identity",
        action="store_true",
        help=(
            "After explicit approval, derive a truthful plain claude-cli identity "
            "from the locally resolved claude binary; omitted by default"
        ),
    )
    add_review_mode_arguments(parser)
    return parser


def main(argv: Optional[list] = None) -> int:
    args = _build_parser().parse_args(argv)
    with open(args.request_file, encoding="utf-8") as fh:
        request_prompt = fh.read()
    explicit_env = {key: os.environ.get(key) for key in PROXY_ENV_KEYS}
    result = review_gate(
        request_prompt=request_prompt,
        add_dirs=args.add_dir,
        handoff_dir=args.handoff_dir,
        marker_path=args.marker_path,
        gate_id=args.gate_id,
        artifact_key=args.artifact_key,
        cost_log_path=args.cost_log,
        output_path=args.output,
        settings_path=args.settings,
        explicit_env=explicit_env,
        timeout_seconds=args.timeout_seconds,
        max_budget_usd=args.max_budget_usd,
        use_local_claude_cli_identity=args.gateway_compat_cli_identity,
        budget_help_runner=subprocess.run,
        model=args.model,
        cd=args.cd,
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
