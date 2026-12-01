"""Native Codex assigns its UUID; timeout must retain it for counted continuation."""

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "skills" / "cross-agent-review"))
from scripts import common, to_codex


SESSION = "a2e62970-a22a-4c7e-9f88-35624d0d5a84"
OTHER_SESSION = "61486ce3-8e5c-48ca-821e-7a3337a7edab"


class CodexContinuationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "codex-home"
        self.history = self.home / "sessions/2026/10/19" / ("rollout-2026-10-19T00-00-00-" + SESSION + ".jsonl")
        self.artifact = self.root / "artifact.md"
        self.artifact.write_text("Original artifact\n")
        self.marker = self.root / "rounds.json"
        self.calls = []
        self.timeout = True
        self.partial = json.dumps({"type": "thread.started", "thread_id": SESSION}) + "\n"
        self.returned_session = SESSION

    def runner(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        self.history.parent.mkdir(parents=True, exist_ok=True)
        self.history.write_text('{"type":"session_meta"}\n')
        if self.timeout:
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"], output=self.partial.encode())
        Path(argv[argv.index("--output-last-message") + 1]).write_text("APPROVE\nEvidence checked.")
        events = self.partial if self.returned_session == SESSION else json.dumps(
            {"type": "thread.started", "thread_id": self.returned_session}) + "\n"
        events += json.dumps({"type": "turn.completed", "usage": {"input_tokens": 2, "output_tokens": 3}})
        return subprocess.CompletedProcess(argv, 0, events, "")

    def call(self, **overrides):
        kwargs = dict(request_prompt="Review artifact.md; do not edit it.", cd=str(self.root),
                      handoff_dir=str(self.root / "handoffs"), marker_path=str(self.marker),
                      gate_id="gate-a", artifact_key="artifact-a", cost_log_path=str(self.root / "cost.jsonl"),
                      output_path=str(self.root / "review.md"), settings_path=str(self.root / "absent-settings"),
                      runner=self.runner, timeout_seconds=1, artifact_paths=[str(self.artifact)])
        kwargs.update(overrides)
        with mock.patch.object(to_codex, "codex_available", return_value=True), \
                mock.patch.dict(os.environ, {"CODEX_HOME": str(self.home)}), \
                contextlib.redirect_stderr(io.StringIO()):
            return to_codex.codex_review_gate(**kwargs)

    def counts(self):
        return json.loads(self.marker.read_text())["artifact-a"]

    def test_timeout_captures_actual_native_thread_uuid_from_partial_bytes(self):
        result = self.call()
        self.assertEqual(result.status, "timeout")
        self.assertEqual(result.envelope["session_id"], SESSION)
        self.assertTrue(result.envelope["resumable"])
        state = json.loads(Path(result.envelope["continuation_state_path"]).read_text())
        self.assertEqual((state["state"], state["session_id"]), ("timed_out", SESSION))
        self.assertEqual(self.counts(), {"attempts": 1, "successes": 0})
        self.assertEqual("waiting_first_step", result.envelope.get("diagnostics", {}).get("phase"))
        handoff = Path(result.envelope["handoff_path"]).read_text()
        self.assertIn("## Execution diagnostics", handoff)
        self.assertIn("waiting_first_step", handoff)

    def test_timeout_after_terminal_event_records_cleanup_failure_without_resume(self):
        for terminal in ("turn.completed", "turn.failed"):
            with self.subTest(terminal=terminal):
                def runner(argv, **kwargs):
                    terminal_event = json.dumps({"type": terminal}) + "\n"
                    raise subprocess.TimeoutExpired(argv, kwargs["timeout"], output=self.partial + terminal_event)
                result = self.call(gate_id=terminal, artifact_key=terminal, runner=runner)
                self.assertEqual("other_error", result.status)
                self.assertFalse(result.envelope.get("resumable", False))
                self.assertEqual("after_terminal_result", result.envelope["diagnostics"]["phase"])
                self.assertEqual({"attempts": 1, "successes": 0}, json.loads(self.marker.read_text())[terminal])

    def test_failure_keeps_terminal_marker_without_exposing_model_text(self):
        def failed(argv, **kwargs):
            events = self.partial + json.dumps({
                "type": "turn.failed", "error": {"message": "private model text"}
            }) + "\n"
            return subprocess.CompletedProcess(argv, 1, events, "real CLI error")
        result = self.call(runner=failed)
        self.assertEqual("other_error", result.status)
        diag = result.envelope.get("diagnostics", {})
        self.assertEqual("after_terminal_result", diag.get("phase"))
        self.assertEqual("turn.failed", diag.get("last_event_type"))
        self.assertNotIn("private model text", Path(result.envelope["handoff_path"]).read_text())

    def test_timeout_without_verified_uuid_cannot_fabricate_a_resumable_session(self):
        self.partial = '{"type":"item.started","thread_id":"' + SESSION + '"}\n'
        result = self.call()
        self.assertFalse(result.envelope.get("resumable", False))
        self.assertEqual(result.status, "provenance_failure")
        self.assertIsNone(result.envelope.get("session_id"))
        self.assertEqual(self.counts(), {"attempts": 1, "successes": 0})

    def test_resume_keeps_native_session_and_commits_one_success(self):
        first = self.call()
        self.timeout = False
        result = self.call(resume=True, timeout_seconds=600)
        self.assertEqual(result.status, "success")
        self.assertEqual(result.envelope["session_id"], SESSION)
        argv, kwargs = self.calls[-1]
        self.assertEqual(argv[-3:], ["resume", SESSION, "-"])
        self.assertLess(argv.index("-C"), argv.index("resume"))
        self.assertIn(str(self.root), argv)
        self.assertNotIn("--last", argv)
        self.assertNotIn("--ephemeral", argv)
        self.assertIn("Review artifact.md", kwargs["input"])
        self.assertIn("SAME unfinished review", kwargs["input"])
        self.assertNotIn("Review artifact.md", " ".join(argv))
        self.assertEqual(self.counts(), {"attempts": 1, "successes": 1})
        self.assertEqual(json.loads(Path(first.envelope["continuation_state_path"]).read_text())["state"], "completed")
        self.assertIn("APPROVE", (self.root / "review.md").read_text())
        self.assertTrue(self.history.exists())
        self.assertFalse(list(self.root.glob(".codex-last-*")))
        self.assertEqual(self.artifact.read_text(), "Original artifact\n")
        logs = [json.loads(line) for line in (self.root / "cost.jsonl").read_text().splitlines()]
        self.assertEqual([(x["attempt"], x["continuation"], x["resumed"]) for x in logs], [(1, 0, False), (1, 1, True)])
        self.assertTrue(all(x["total_cost_usd"] is None for x in logs))

    def test_completed_session_cannot_be_resumed_for_a_free_review(self):
        self.call()
        self.timeout = False
        self.call(resume=True)
        self.assertEqual(self.call(resume=True).status, "continuation_rejected")
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.counts(), {"attempts": 1, "successes": 1})

    def test_repeated_timeout_keeps_attempt_and_uuid_then_can_finish(self):
        self.call()
        # A timeout before resume emits thread.started still retains the
        # already known identity; it must never adopt a new random UUID.
        self.partial = ""
        second = self.call(resume=True)
        self.assertEqual(second.status, "timeout")
        self.assertEqual(second.envelope["session_id"], SESSION)
        self.assertEqual(self.counts(), {"attempts": 1, "successes": 0})
        self.partial = json.dumps({"type": "thread.started", "thread_id": SESSION}) + "\n"
        self.timeout = False
        final = self.call(resume=True)
        self.assertEqual(final.status, "success")
        self.assertEqual(final.envelope["continuation"], 2)
        self.assertEqual(self.counts(), {"attempts": 1, "successes": 1})

    def test_resume_at_fresh_attempt_cap_reuses_second_attempt(self):
        self.marker.write_text(json.dumps({"artifact-a": {"attempts": 1, "successes": 0}}))
        self.call()
        self.timeout = False
        self.assertEqual(self.call(resume=True).status, "success")
        self.assertEqual(self.counts(), {"attempts": 2, "successes": 1})

    def test_changed_request_files_scope_model_or_store_is_rejected(self):
        first = self.call()
        path = Path(first.envelope["continuation_state_path"])
        original = path.read_text()
        for overrides in ({"request_prompt": "Different review"}, {"artifact_key": "other"},
                          {"model": "different-model"}, {"cd": str(self.home)},
                          {"output_path": str(self.root / "other.md")}, {"artifact_paths": []},
                          {"cost_log_path": str(self.root / "other.jsonl")}):
            with self.subTest(overrides=overrides):
                self.assertEqual(self.call(resume=True, **overrides).status, "continuation_rejected")
                self.assertEqual(path.read_text(), original)
        old_home = self.home
        self.home = self.root / "other-home"
        self.assertEqual(self.call(resume=True).status, "continuation_rejected")
        self.home = old_home
        self.artifact.write_text("Different content\n")
        self.assertEqual(self.call(resume=True).status, "continuation_rejected")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.counts(), {"attempts": 1, "successes": 0})

    def test_missing_native_history_is_refused_before_native_call(self):
        first = self.call()
        before = Path(first.envelope["continuation_state_path"]).read_text()
        self.history.unlink()
        self.assertEqual(self.call(resume=True).status, "setup_failure")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(Path(first.envelope["continuation_state_path"]).read_text(), before)
        self.assertEqual(self.counts(), {"attempts": 1, "successes": 0})

    def test_archived_history_is_retained_and_can_resume(self):
        self.call()
        archive = self.home / "archived_sessions" / self.history.name
        archive.parent.mkdir()
        self.history.rename(archive)
        self.timeout = False
        self.assertEqual(self.call(resume=True).status, "success")
        self.assertTrue(archive.exists())

    def test_wrong_native_session_on_success_or_timeout_never_becomes_free_work(self):
        for is_timeout in (True, False):
            with self.subTest(timeout=is_timeout):
                self.setUp()
                self.call()
                self.timeout = is_timeout
                self.returned_session = OTHER_SESSION
                self.partial = json.dumps({"type": "thread.started", "thread_id": OTHER_SESSION}) + "\n"
                result = self.call(resume=True)
                self.assertEqual(result.status, "provenance_failure")
                self.assertFalse(result.envelope["resumable"])
                self.assertEqual(self.counts(), {"attempts": 1, "successes": 0})
                self.assertFalse((self.root / "review.md").exists())

    def test_missing_damaged_or_running_state_cannot_start_a_resume(self):
        self.assertEqual(self.call(resume=True).status, "continuation_rejected")
        self.assertEqual(self.calls, [])
        first = self.call()
        path = Path(first.envelope["continuation_state_path"])
        data = json.loads(path.read_text()); data["state"] = "running"
        path.write_text(json.dumps(data))
        self.assertEqual(self.call(resume=True).status, "continuation_rejected")
        path.write_text("damaged")
        self.assertEqual(self.call(resume=True).status, "continuation_rejected")
        self.assertEqual(path.read_text(), "damaged")
        self.assertEqual(len(self.calls), 1)

    def test_reset_counter_cannot_reuse_timeout_exemption(self):
        self.call()
        self.marker.unlink()
        self.assertEqual(self.call(resume=True).status, "continuation_rejected")
        self.assertEqual(len(self.calls), 1)

    def test_fresh_call_does_not_replace_unfinished_session(self):
        self.call()
        self.assertEqual(self.call().status, "continuation_rejected")
        self.assertEqual(len(self.calls), 1)

    def test_auth_failure_is_counted_and_not_resumable(self):
        def failed(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 1, "", "unauthorized")
        self.assertEqual(self.call(runner=failed).status, "auth_failure")
        self.assertEqual(self.call(resume=True).status, "continuation_rejected")
        self.assertEqual(self.counts(), {"attempts": 1, "successes": 0})

    def test_cost_log_failure_cannot_leave_a_free_resumable_timeout(self):
        with mock.patch.object(common, "log_cost", side_effect=OSError("disk unavailable")):
            result = self.call()
        self.assertEqual(result.status, "cost_log_failure")
        self.assertFalse(result.envelope["resumable"])
        self.assertEqual(self.call(resume=True).status, "continuation_rejected")

    def test_partial_text_and_truncated_final_line_keep_verified_identity(self):
        self.partial += '{"type":"item.started",'
        def text_timeout(argv, **kwargs):
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"], output=self.partial)
        self.assertEqual(self.call(runner=text_timeout).envelope["session_id"], SESSION)

    def test_invalid_timeout_or_unsupported_native_resume_spends_no_attempt(self):
        for value in (0, -1, float("inf"), float("nan")):
            self.assertEqual(self.call(timeout_seconds=value).status, "setup_failure")
        def old_help(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 0, "Usage: codex exec --json", "")
        self.assertEqual(self.call(session_help_runner=old_help).status, "setup_failure")
        self.assertEqual(self.calls, [])
        self.assertFalse(self.marker.exists())

    @unittest.skipUnless(os.name == "posix", "POSIX wrapper/child process regression")
    def test_timeout_stops_native_child_of_cli_wrapper_before_resuming(self):
        marker = self.root / "orphan-kept-working"
        script = self.root / "wrapper.py"
        script.write_text('''import json, subprocess, sys, time
subprocess.Popen([sys.executable, '-c', 'import pathlib,time,sys; time.sleep(0.6); pathlib.Path(sys.argv[1]).touch()', str(sys.argv[1])])
print(json.dumps({'type':'thread.started','thread_id':'a2e62970-a22a-4c7e-9f88-35624d0d5a84'}),flush=True)
time.sleep(10)
''')
        result = to_codex.run_codex_review([sys.executable, str(script), str(marker)],
                                            str(self.root / "last.txt"), timeout_seconds=0.25)
        self.assertEqual(result.status, "timeout")
        time.sleep(0.8)
        self.assertFalse(marker.exists(), "the native child survived the CLI wrapper's timeout")

    def test_windows_taskkill_failure_cannot_reopen_a_resumable_gate(self):
        class WindowsOS:
            name = "nt"

            def __getattr__(self, name):
                return getattr(os, name)

        for taskkill_times_out in (True, False):
            with self.subTest(taskkill_times_out=taskkill_times_out):
                artifact_key = f"artifact-{taskkill_times_out}"
                gate_id = f"gate-{taskkill_times_out}"
                self.call(gate_id=gate_id, artifact_key=artifact_key)
                process = mock.MagicMock()
                process.pid = 999999
                process.stdin = io.BytesIO()
                process.stdout = io.BytesIO(self.partial.encode())
                process.stderr = io.BytesIO()
                process.wait.side_effect = [subprocess.TimeoutExpired(["codex"], 1), 1]
                taskkill = mock.MagicMock(returncode=1)
                if taskkill_times_out:
                    taskkill.wait.side_effect = [subprocess.TimeoutExpired(["taskkill"], 5), 1]
                with mock.patch.object(to_codex, "os", WindowsOS()), \
                        mock.patch.object(subprocess, "Popen", side_effect=[process, taskkill]):
                    result = self.call(gate_id=gate_id, artifact_key=artifact_key, resume=True,
                                       runner=to_codex._run_codex_subprocess)
                self.assertEqual("other_error", result.status)
                self.assertFalse(result.envelope["resumable"])
                self.assertEqual("waiting_first_step", result.envelope["diagnostics"]["phase"])
                self.assertEqual("continuation_rejected",
                                 self.call(gate_id=gate_id, artifact_key=artifact_key, resume=True).status)
                counts = json.loads(self.marker.read_text())[artifact_key]
                self.assertEqual({"attempts": 1, "successes": 0}, counts)

    def test_windows_post_exit_drain_respects_the_review_deadline(self):
        class WindowsOS:
            name = "nt"

        class LateOutput(io.BytesIO):
            def read(self, size=-1):
                time.sleep(0.25)
                return super().read(size)

        last_message = self.root / "last.txt"
        last_message.write_text("APPROVE\n")
        terminal = json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}})
        process = mock.MagicMock(pid=999999, returncode=0)
        process.stdin = io.BytesIO()
        process.stdout = LateOutput((self.partial + terminal + "\n").encode())
        process.stderr = io.BytesIO()
        taskkill = mock.MagicMock(returncode=0)
        with mock.patch.object(to_codex, "os", WindowsOS()), \
                mock.patch.object(subprocess, "Popen", side_effect=[process, taskkill]):
            result = to_codex.run_codex_review(["codex"], str(last_message), timeout_seconds=0.05)
        self.assertEqual("other_error", result.status)
        self.assertIn("post-exit pipe drain timed out", result.envelope["detail"])

    @unittest.skipUnless(os.name == "posix", "real pipe with the queued stderr fallback forced")
    def test_full_stderr_pipe_does_not_block_exit_with_queued_progress(self):
        script = """
import os, sys, threading
from scripts import common, review_progress, to_codex

fd = sys.stderr.fileno()
os.set_blocking(fd, False)
try:
    while True:
        os.write(fd, b'x' * 512)
except BlockingIOError:
    pass
os.set_blocking(fd, True)

attempted = threading.Event()
def force_fallback(*args, **kwargs):
    attempted.set()
    return False
review_progress._stream_uses_direct_emit = lambda stream: False
common._try_nonblocking_posix_fd_write = force_fallback
tracker = to_codex._CodexProgressTracker(gate_id='gate', artifact_key='artifact', attempt=1)
tracker.feed_chunk(b'{"type":"turn.started"}\\n')
assert attempted.wait(1)
tracker.close(timeout=0.1)
print('finished', flush=True)
"""
        skill_dir = Path(__file__).resolve().parents[2] / "skills" / "cross-agent-review"
        with subprocess.Popen(
            [sys.executable, "-B", "-c", script], cwd=skill_dir,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as process:
            try:
                self.assertEqual(0, process.wait(timeout=3))
                self.assertEqual(b"finished\n", process.stdout.read())
            finally:
                if process.poll() is None:
                    process.kill()

    def test_fixed_codex_diagnostics_survive_redaction_in_progress_and_handoff(self):
        events = self.partial + "".join(
            json.dumps(event) + "\n" for event in (
                {"type": "item.completed", "item": {"id": "item_1", "type": "error",
                                                    "message": "private reviewer output"}},
                {"type": "turn.failed", "error": {"message": "private reviewer output"}},
            )
        )
        script = self.root / "codex_diagnostics.py"
        script.write_text(
            "import sys\nsys.stdin.read()\n"
            f"sys.stdout.write({events!r})\n"
            "print('turn error', file=sys.stderr)\nsys.exit(1)\n",
            encoding="utf-8",
        )
        stderr = io.StringIO()
        with mock.patch.object(to_codex, "codex_available", return_value=True), \
                mock.patch.object(to_codex, "build_codex_command", return_value=[sys.executable, str(script)]), \
                mock.patch.dict(os.environ, {"HTTP_PROXY": "http://user:turn@example.invalid",
                                            "HTTPS_PROXY": "http://user:error@example.invalid"}), \
                contextlib.redirect_stderr(stderr):
            result = to_codex.codex_review_gate(
                request_prompt="Review.", cd=str(self.root), output_path=str(self.root / "review.md"),
                handoff_dir=str(self.root / "handoffs"), marker_path=str(self.marker),
                gate_id="gate-labels", artifact_key="artifact-labels", cost_log_path=str(self.root / "cost.jsonl"),
                settings_path=str(self.root / "absent-settings"), timeout_seconds=4,
            )
        self.assertEqual("other_error", result.status)
        handoff = Path(result.envelope["handoff_path"]).read_text(encoding="utf-8")
        diagnostic_block = handoff.split("## Execution diagnostics\n\n```json\n", 1)[1]
        diagnostics = json.loads(diagnostic_block.split("\n```", 1)[0])
        records = [json.loads(line) for line in stderr.getvalue().splitlines()]
        step = next(record for record in records if record.get("event") == "step_update")
        with self.subTest("native event type"):
            self.assertEqual("turn.failed", diagnostics["last_event_type"])
        with self.subTest("native step type in handoff"):
            self.assertEqual("error", diagnostics["last_step_type"])
        with self.subTest("native step type in progress"):
            self.assertEqual("error", step["last_step_type"])
        self.assertNotIn("private reviewer output", handoff + stderr.getvalue())
        self.assertNotIn("turn error", handoff)
        self.assertIn("[REDACTED] [REDACTED]", handoff)

    def test_private_runner_respects_text_argument_on_completion(self):
        script = "import sys; sys.stdout.buffer.write(b'line\\r\\n'); sys.stderr.buffer.write(b'err\\n')"
        for text in (True, False):
            with self.subTest(text=text):
                result = to_codex._run_codex_subprocess(
                    [sys.executable, "-c", script],
                    env=None, input=None, capture_output=True, text=text, timeout=4,
                )
                self.assertEqual(("line\n", "err\n") if text else (b"line\r\n", b"err\n"),
                                 (result.stdout, result.stderr))

    def test_direct_runner_progress_redacts_explicit_sensitive_values(self):
        secret = "custom-secret-value-for-progress"
        stderr = io.StringIO()
        statement = f"print({self.partial!r}, end='', flush=True)"
        with contextlib.redirect_stderr(stderr):
            to_codex.run_codex_review(
                [sys.executable, "-c", statement], str(self.root / "last.txt"),
                progress_context={"gate_id": secret, "artifact_key": "artifact", "attempt": 1},
                sensitive_values=[secret],
            )
        self.assertEqual("[REDACTED]", json.loads(stderr.getvalue())["gate_id"])

    def test_live_progress_and_heartbeat_reach_stderr_before_cli_exits(self):
        # The child waits for an acknowledgement written by the stderr consumer.
        # Replaying events after subprocess completion cannot satisfy this test.
        ack = self.root / "progress-ack"
        script = self.root / "codex_progress.py"
        private_text = "private command and tool body"
        events = [
            {"type": "thread.started", "thread_id": SESSION},
            {"type": "turn.started"},
            {"type": "item.started", "item": {
                "id": "item_0", "type": "command_execution", "command": private_text
            }},
        ]
        script.write_text(
            "import json, pathlib, sys, time\n"
            "sys.stdin.buffer.read()\n"
            f"for event in {events!r}: print(json.dumps(event), flush=True)\n"
            f"ack = pathlib.Path({str(ack)!r})\n"
            "deadline = time.monotonic() + 2\n"
            "while not ack.exists() and time.monotonic() < deadline: time.sleep(0.01)\n"
            "if not ack.exists(): sys.exit(1)\n"
            "print(json.dumps({'type':'turn.completed','usage':{'input_tokens':2,'output_tokens':3}}), flush=True)\n"
            "pathlib.Path(sys.argv[1]).write_text('APPROVE\\nEvidence checked.')\n",
            encoding="utf-8",
        )

        class ProgressSink(io.StringIO):
            def write(self, text):
                if text.strip() and json.loads(text).get("event") == "heartbeat":
                    ack.touch()
                return super().write(text)

        stderr = ProgressSink()
        def command(cd, last_message_path, **kwargs):
            return [sys.executable, str(script), last_message_path]

        with mock.patch.object(to_codex, "HEARTBEAT_INTERVAL_SECONDS", 0.08), \
                mock.patch.object(to_codex, "build_codex_command", side_effect=command), \
                mock.patch.object(to_codex, "codex_available", return_value=True), \
                mock.patch.dict(os.environ, {"CODEX_HOME": str(self.home)}), \
                contextlib.redirect_stderr(stderr):
            result = to_codex.codex_review_gate(
                request_prompt="Review.", cd=str(self.root), output_path=str(self.root / "review.md"),
                handoff_dir=str(self.root / "handoffs"), marker_path=str(self.marker),
                gate_id="gate-live", artifact_key="artifact-live", cost_log_path=str(self.root / "cost.jsonl"),
                timeout_seconds=4, artifact_paths=[str(self.artifact)],
            )
        self.assertEqual("success", result.status)
        records = [json.loads(line) for line in stderr.getvalue().splitlines()]
        self.assertEqual("review_started", records[0]["status"])
        progress = [record for record in records if record["status"] == "review_progress"]
        self.assertEqual("init", progress[0]["event"])
        self.assertIn("step_update", [event["event"] for event in progress])
        heartbeat = next(event for event in progress if event["event"] == "heartbeat")
        self.assertGreater(heartbeat["step_count"], 0)
        self.assertEqual("result", progress[-1]["event"])
        self.assertNotIn(private_text, stderr.getvalue())

    @unittest.skipIf(os.name == "nt", "POSIX executable fixture")
    def test_source_cli_real_subprocess_timeout_resume_and_completed_refusal(self):
        # Removing TimeoutExpired.stdout capture, using the wrong native
        # subcommand/flags, or reserving a fresh attempt breaks this contract.
        executable = self.root / "bin/codex"
        executable.parent.mkdir()
        executable.write_text("#!" + sys.executable + "\n" + '''import json, os, pathlib, sys, time
args=sys.argv[1:]
if '--help' in args:
    print('SESSION_ID --json --output-last-message'); sys.exit(0)
assert args[0]=='exec'
prompt=sys.stdin.read()
assert 'Review artifact.md' in prompt
sid='a2e62970-a22a-4c7e-9f88-35624d0d5a84'
history=pathlib.Path(os.environ['CODEX_HOME'])/'sessions'/('rollout-fixture-'+sid+'.jsonl')
history.parent.mkdir(parents=True, exist_ok=True)
if 'resume' not in args:
    history.write_text('{"type":"session_meta"}\\n')
    print(json.dumps({'type':'thread.started','thread_id':sid}), flush=True)
    time.sleep(10)
else:
    assert args[-3:]==['resume',sid,'-']
    assert args.index('-C')<args.index('resume')
    assert 'SAME unfinished review' in prompt
    assert history.exists()
    pathlib.Path(args[args.index('--output-last-message')+1]).write_text('APPROVE\\nFixture checked.')
    print(json.dumps({'type':'thread.started','thread_id':sid}))
    print(json.dumps({'type':'turn.completed','usage':{'input_tokens':2,'output_tokens':3}}))
''')
        executable.chmod(0o755)
        request = self.root / "request.md"
        request.write_text("Review artifact.md; do not edit it.")
        args = [sys.executable, "-m", "scripts.to_codex", "--request-file", str(request),
                "--cd", str(self.root), "--handoff-dir", str(self.root / "handoffs"),
                "--marker-path", str(self.marker), "--gate-id", "gate-a", "--artifact-key", "artifact-a",
                "--cost-log", str(self.root / "cost.jsonl"), "--output", str(self.root / "review.md"),
                "--settings", str(self.root / "absent-settings"), "--artifact-path", str(self.artifact),
                "--timeout-seconds", "0.3"]
        env = {**os.environ, "CODEX_HOME": str(self.home),
               "PATH": str(executable.parent) + os.pathsep + os.environ.get("PATH", "")}
        first = subprocess.run(args, cwd=Path(__file__).resolve().parents[2] / "skills" / "cross-agent-review", env=env,
                               capture_output=True, text=True, timeout=5)
        first_payload = json.loads(first.stdout)
        self.assertEqual(first_payload["status"], "timeout", first.stderr)
        self.assertEqual(first_payload["session_id"], SESSION)
        args[-1] = "3"
        args += ["--resume"]
        second = subprocess.run(args, cwd=Path(__file__).resolve().parents[2] / "skills" / "cross-agent-review", env=env,
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(json.loads(second.stdout)["status"], "success", second.stderr)
        self.assertEqual(self.counts(), {"attempts": 1, "successes": 1})
        final = subprocess.run(args, cwd=Path(__file__).resolve().parents[2] / "skills" / "cross-agent-review", env=env,
                               capture_output=True, text=True, timeout=5)
        self.assertEqual(json.loads(final.stdout)["status"], "continuation_rejected")
        self.assertNotIn("review_started", final.stderr)
        self.assertEqual(self.counts(), {"attempts": 1, "successes": 1})


if __name__ == "__main__":
    unittest.main()
