"""Native Antigravity (`agy`) timeout continuation, history validation, and bounded cleanup."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

SKILL_DIR = Path(__file__).resolve().parents[2] / "skills" / "cross-agent-review"
sys.path.insert(0, str(SKILL_DIR))

from scripts import common, review_subprocess, to_agy


SESSION = "f7965130-c060-4181-abcf-4fadb1054401"
OTHER_SESSION = "61486ce3-8e5c-48ca-821e-7a3337a7edab"


def _init_line(session_id: str = SESSION) -> bytes:
    return (json.dumps({"event": "init", "conversation_id": session_id}) + "\n").encode("utf-8")


def _result_line(
    session_id: str = SESSION,
    status: str = "SUCCESS",
    response: str = "APPROVE\nEvidence checked.",
    error: str | None = None,
) -> bytes:
    payload: dict = {
        "conversation_id": session_id,
        "status": status,
        "response": response,
        "num_turns": 1,
        "usage": {"input_tokens": 12, "output_tokens": 7},
    }
    if error is not None:
        payload["error"] = error
    return (json.dumps({"event": "result", "result": payload}) + "\n").encode("utf-8")


class AgyContinuationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.agy_home = self.root / "agy-home"
        self.history = self.agy_home / "conversations" / f"{SESSION}.db"
        self.artifact = self.root / "artifact.md"
        self.artifact.write_text("Original artifact\n", encoding="utf-8")
        self.extra_dir = self.root / "extra-repo"
        self.extra_dir.mkdir()
        self.marker = self.root / "rounds.json"
        self.calls: list[tuple[list[str], dict]] = []
        self.timeout = True
        self.partial = _init_line(SESSION)
        self.returned_session = SESSION

    def runner(self, argv, **kwargs):
        self.calls.append((list(argv), dict(kwargs)))
        self.history.parent.mkdir(parents=True, exist_ok=True)
        self.history.write_bytes(b"SQLite format 3\x00dummy-session-data")
        if self.timeout:
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"], output=self.partial)
        stream = _init_line(self.returned_session) + _result_line(self.returned_session)
        return subprocess.CompletedProcess(argv, 0, stream, b"")

    def call(self, **overrides):
        kwargs = dict(
            request_prompt="Review artifact.md; do not edit it.",
            cd=str(self.root),
            add_dirs=[str(self.extra_dir)],
            handoff_dir=str(self.root / "handoffs"),
            marker_path=str(self.marker),
            gate_id="gate-a",
            artifact_key="artifact-a",
            cost_log_path=str(self.root / "cost.jsonl"),
            output_path=str(self.root / "review.md"),
            settings_path=str(self.root / "absent-settings"),
            runner=self.runner,
            timeout_seconds=1,
            artifact_paths=[str(self.artifact)],
            agy_home=str(self.agy_home),
        )
        kwargs.update(overrides)
        with mock.patch.object(to_agy.shutil, "which", return_value="/opt/bin/agy"), \
                contextlib.redirect_stderr(io.StringIO()):
            return to_agy.agy_review_gate(**kwargs)

    def counts(self) -> dict:
        return json.loads(self.marker.read_text(encoding="utf-8"))["artifact-a"]

    def test_timeout_captures_init_uuid_from_partial_bytes_and_truncated_tail(self) -> None:
        self.partial = _init_line(SESSION) + b'{"event":"step_update","step_update":{'
        result = self.call()
        self.assertEqual("timeout", result.status)
        self.assertEqual(SESSION, result.envelope["session_id"])
        self.assertTrue(result.envelope["resumable"])
        state = json.loads(Path(result.envelope["continuation_state_path"]).read_text(encoding="utf-8"))
        self.assertEqual(("timed_out", SESSION), (state["state"], state["session_id"]))
        self.assertEqual({"attempts": 1, "successes": 0}, self.counts())

    def test_timeout_invalid_streams_are_not_resumable(self) -> None:
        cases = [
            ("no_init", b'{"event":"step_update","step_update":{"step_index":0}}\n', "provenance_failure"),
            ("unterminated_init_without_lf", _init_line(SESSION).rstrip(b"\n"), "provenance_failure"),
            ("valid_init_then_lf_terminated_corrupt", _init_line(SESSION) + b'{"bad\n', "provenance_failure"),
            ("one_valid_one_invalid_init", _init_line(SESSION) + b'{"event":"init","conversation_id":"bad"}\n', "provenance_failure"),
            ("non_trailing_corrupt_json", b'{"broken\n' + _init_line(SESSION), "provenance_failure"),
            ("deeply_nested_json_on_timeout", _init_line(SESSION) + (b"[" * 2000 + b"]" * 2000 + b"\n"), "provenance_failure"),
            ("complete_success_before_timeout", _init_line(SESSION) + _result_line(SESSION, status="SUCCESS"), "other_error"),
            ("complete_error_before_timeout", _init_line(SESSION) + _result_line(SESSION, status="ERROR", response="", error="boom"), "other_error"),
        ]
        for name, partial_bytes, expected_status in cases:
            with self.subTest(case=name):
                self.setUp()
                self.partial = partial_bytes
                res = self.call()
                self.assertEqual(expected_status, res.status)
                self.assertFalse(res.envelope.get("resumable", False))
                state = json.loads(Path(res.envelope["continuation_state_path"]).read_text(encoding="utf-8"))
                self.assertEqual("failed", state["state"])
                self.assertTrue((self.root / "cost.jsonl").is_file())
                self.assertTrue(Path(res.envelope["handoff_path"]).is_file())
                self.assertEqual("continuation_rejected", self.call(resume=True).status)

    def test_timeout_without_artifact_path_is_non_resumable_everywhere(self) -> None:
        res = self.call(artifact_paths=[])
        self.assertEqual("other_error", res.status)
        self.assertFalse(res.envelope.get("resumable", False))
        state = json.loads(Path(res.envelope["continuation_state_path"]).read_text(encoding="utf-8"))
        self.assertEqual("failed", state["state"])
        handoff_text = Path(res.envelope["handoff_path"]).read_text(encoding="utf-8")
        self.assertNotIn("--resume", handoff_text)
        self.assertEqual("continuation_rejected", self.call(resume=True, artifact_paths=[]).status)

    def test_resume_requires_matching_init_receipt_and_decorate_is_idempotent(self) -> None:
        # 1) Resumed timeout WITHOUT init receipt fails closed and is no longer resumable.
        self.call()
        self.partial = b""
        resumed_missing = self.call(resume=True)
        self.assertEqual("provenance_failure", resumed_missing.status)
        self.assertFalse(resumed_missing.envelope.get("resumable", False))
        state = json.loads(Path(resumed_missing.envelope["continuation_state_path"]).read_text(encoding="utf-8"))
        self.assertEqual("failed", state["state"])
        self.assertEqual({"attempts": 1, "successes": 0}, self.counts())
        self.assertEqual("continuation_rejected", self.call(resume=True).status)

        # 2) Resumed timeout WITH matching init receipt remains resumable and can succeed.
        self.setUp()
        self.call()
        self.partial = _init_line(SESSION)
        second = self.call(resume=True)
        self.assertEqual("timeout", second.status)
        self.assertTrue(second.envelope["resumable"])
        self.assertEqual(SESSION, second.envelope["session_id"])
        self.assertEqual({"attempts": 1, "successes": 0}, self.counts())
        self.timeout = False
        final = self.call(resume=True)
        self.assertEqual("success", final.status)
        self.assertEqual(2, final.envelope["continuation"])
        self.assertEqual({"attempts": 1, "successes": 1}, self.counts())

        # 3) Resumed timeout or success WITH different UUID fails closed.
        for is_timeout in (True, False):
            with self.subTest(timeout=is_timeout):
                self.setUp()
                self.call()
                self.timeout = is_timeout
                self.returned_session = OTHER_SESSION
                self.partial = _init_line(OTHER_SESSION)
                res = self.call(resume=True)
                self.assertEqual("provenance_failure", res.status)
                self.assertFalse(res.envelope.get("resumable", False))
                self.assertEqual({"attempts": 1, "successes": 0}, self.counts())
                self.assertFalse((self.root / "review.md").exists())

    def test_resume_sends_conversation_flag_and_commits_single_success_with_audit(self) -> None:
        first = self.call()
        self.timeout = False
        result = self.call(resume=True, timeout_seconds=600)
        self.assertEqual("success", result.status)
        self.assertEqual(SESSION, result.envelope["session_id"])
        argv, kwargs = self.calls[-1]
        self.assertIn(f"--conversation={SESSION}", argv)
        self.assertNotIn("--continue", argv)
        self.assertNotIn("-c", argv)
        prompt_payload = json.loads(kwargs["input"].decode("utf-8"))
        self.assertIn("SAME unfinished review", prompt_payload["message"]["content"])
        self.assertIn("Review artifact.md", prompt_payload["message"]["content"])
        self.assertEqual({"attempts": 1, "successes": 1}, self.counts())
        self.assertEqual(
            "completed",
            json.loads(Path(first.envelope["continuation_state_path"]).read_text(encoding="utf-8"))["state"],
        )
        self.assertIn("APPROVE", (self.root / "review.md").read_text(encoding="utf-8"))
        self.assertTrue(self.history.exists())
        logs = [json.loads(line) for line in (self.root / "cost.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([(x["attempt"], x["continuation"], x["resumed"]) for x in logs], [(1, 0, False), (1, 1, True)])
        self.assertTrue(all(x["total_cost_usd"] is None for x in logs))
        # Completed gate cannot be resumed again.
        self.assertEqual("continuation_rejected", self.call(resume=True).status)
        self.assertEqual(2, len(self.calls))

    def test_caps_concurrency_and_io_failure_close_resumability(self) -> None:
        # 2 failed fresh attempts block 3rd attempt.
        def failing(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 1, _init_line(SESSION) + _result_line(status="ERROR", response="", error="fail"), b"")

        self.assertEqual("other_error", self.call(gate_id="g1", runner=failing).status)
        self.assertEqual("other_error", self.call(gate_id="g2", runner=failing).status)
        self.assertEqual("attempt_cap_exceeded", self.call(gate_id="g3", runner=failing).status)

        # 2 committed successes block 3rd review.
        self.setUp()
        self.timeout = False
        self.assertEqual("success", self.call(gate_id="s1").status)
        self.assertEqual("success", self.call(gate_id="s2").status)
        self.assertEqual("round_cap_exceeded", self.call(gate_id="s3").status)

        # Resume allowed at fresh attempt cap (attempt 2).
        self.setUp()
        self.marker.write_text(json.dumps({"artifact-a": {"attempts": 1, "successes": 0}}), encoding="utf-8")
        self.assertEqual("timeout", self.call().status)
        self.timeout = False
        self.assertEqual("success", self.call(resume=True).status)
        self.assertEqual({"attempts": 2, "successes": 1}, self.counts())

        # Concurrent resume under shared marker lock commits success only once.
        self.setUp()
        self.assertEqual("timeout", self.call().status)
        self.timeout = False
        results: list = []

        def slow_runner(argv, **kwargs):
            time.sleep(0.1)
            return self.runner(argv, **kwargs)

        def worker():
            results.append(self.call(resume=True, runner=slow_runner))

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        statuses = sorted(r.status for r in results)
        self.assertEqual(["continuation_rejected", "success"], statuses)
        self.assertEqual({"attempts": 1, "successes": 1}, self.counts())

        # cost_log failure closes resumability.
        self.setUp()
        with mock.patch.object(common, "log_cost", side_effect=OSError("disk full")):
            res = self.call()
        self.assertEqual("cost_log_failure", res.status)
        self.assertFalse(res.envelope.get("resumable", False))
        self.assertEqual("continuation_rejected", self.call(resume=True).status)

        # persist_success failure closes resumability.
        self.setUp()
        self.timeout = False
        with mock.patch.object(common, "persist_success", side_effect=OSError("read-only")):
            res = self.call()
        self.assertEqual("persistence_failure", res.status)
        self.assertFalse(res.envelope.get("resumable", False))
        self.assertEqual("continuation_rejected", self.call(resume=True).status)

    def test_changed_bindings_rejected(self) -> None:
        first = self.call()
        path = Path(first.envelope["continuation_state_path"])
        original = path.read_text(encoding="utf-8")
        other_extra = self.root / "other-extra"
        other_extra.mkdir()
        other_home = self.root / "other-home"
        other_home.mkdir()
        for overrides in (
            {"request_prompt": "Different review"},
            {"artifact_key": "other"},
            {"model": "gemini-4-neon-high"},
            {"cd": str(self.extra_dir)},
            {"add_dirs": []},
            {"add_dirs": [str(self.extra_dir), str(other_extra)]},
            {"output_path": str(self.root / "other.md")},
            {"cost_log_path": str(self.root / "other.jsonl")},
            {"agy_home": str(other_home)},
        ):
            with self.subTest(overrides=overrides):
                self.assertEqual("continuation_rejected", self.call(resume=True, **overrides).status)
                self.assertEqual(original, path.read_text(encoding="utf-8"))
        self.artifact.write_text("Modified artifact\n", encoding="utf-8")
        self.assertEqual("continuation_rejected", self.call(resume=True).status)
        self.assertEqual(1, len(self.calls))
        self.assertEqual({"attempts": 1, "successes": 0}, self.counts())

    def test_native_history_validation_rejects_missing_empty_wal_only_and_escaping_symlink(self) -> None:
        # Missing .db
        first = self.call()
        before = Path(first.envelope["continuation_state_path"]).read_text(encoding="utf-8")
        self.history.unlink()
        self.assertEqual("setup_failure", self.call(resume=True).status)
        self.assertEqual(1, len(self.calls))
        self.assertEqual(before, Path(first.envelope["continuation_state_path"]).read_text(encoding="utf-8"))

        # Empty 0-byte .db
        self.history.write_bytes(b"")
        self.assertEqual("setup_failure", self.call(resume=True).status)

        # Orphan .db-wal with missing .db (and with 0-byte .db)
        wal = self.history.with_name(self.history.name + "-wal")
        wal.write_bytes(b"wal-bytes")
        self.assertEqual("setup_failure", self.call(resume=True).status)
        self.history.unlink()
        self.assertEqual("setup_failure", self.call(resume=True).status)
        wal.unlink()

        # Symlink escaping session_store
        if os.name == "posix":
            outside = self.root / "outside.db"
            outside.write_bytes(b"non-empty")
            self.history.symlink_to(outside)
            self.assertEqual("setup_failure", self.call(resume=True).status)
            self.history.unlink()

        # Valid non-empty .db where native CLI refuses resume -> other_error, state failed
        self.history.write_bytes(b"SQLite format 3\x00data")
        def native_refuse(argv, **kwargs):
            return subprocess.CompletedProcess(
                argv, 1,
                _init_line(SESSION) + _result_line(status="ERROR", response="", error="conversation not found"),
                b"",
            )
        res = self.call(resume=True, runner=native_refuse)
        self.assertEqual("other_error", res.status)
        self.assertFalse(res.envelope.get("resumable", False))
        state = json.loads(Path(res.envelope["continuation_state_path"]).read_text(encoding="utf-8"))
        self.assertEqual("failed", state["state"])

    @unittest.skipUnless(os.name == "posix", "POSIX process-group regression")
    def test_posix_timeout_kills_owned_pgid(self) -> None:
        marker = self.root / "orphan-kept-working"
        script = self.root / "wrapper.py"
        script.write_text(
            "import json, subprocess, sys, time\n"
            "subprocess.Popen([sys.executable, '-c', 'import pathlib,time,sys; time.sleep(0.6); pathlib.Path(sys.argv[1]).touch()', sys.argv[1]])\n"
            f"print(json.dumps({{'event':'init','conversation_id':'{SESSION}'}}), flush=True)\n"
            "time.sleep(10)\n",
            encoding="utf-8",
        )
        result = to_agy.run_agy_review(
            [sys.executable, str(script), str(marker)],
            timeout_seconds=0.25,
            prompt="Review.",
            cwd=str(self.root),
        )
        self.assertEqual("timeout", result.status)
        self.assertEqual(SESSION, result.envelope["session_id"])
        time.sleep(0.8)
        self.assertFalse(marker.exists(), "owned child survived agy wrapper timeout")

    @unittest.skipUnless(os.name == "posix", "POSIX process-group regression")
    def test_posix_detached_stdout_holder_fails_bounded_and_releases_lock(self) -> None:
        pid_file = self.root / "detached.pid"
        holder = self.root / "detached_holder.py"
        holder.write_text(
            "import json, pathlib, subprocess, sys\n"
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(5)'], start_new_session=True)\n"
            "pathlib.Path(sys.argv[1]).write_text(str(p.pid), encoding='utf-8')\n"
            f"print(json.dumps({{'event':'init','conversation_id':'{SESSION}'}}), flush=True)\n",
            encoding="utf-8",
        )
        t0 = time.monotonic()
        with mock.patch.object(to_agy, "POST_EXIT_DRAIN_SECONDS", 0.2), \
                mock.patch.object(to_agy, "CLEANUP_TIMEOUT_SECONDS", 0.2):
            res2 = to_agy.run_agy_review(
                [sys.executable, str(holder), str(pid_file)],
                timeout_seconds=2.0,
                prompt="Review.",
                cwd=str(self.root),
            )
        elapsed = time.monotonic() - t0
        # Clean up the detached sleep helper so it doesn't linger in CI.
        if pid_file.exists():
            try:
                os.kill(int(pid_file.read_text(encoding="utf-8").strip()), 9)
            except OSError:
                pass
        self.assertLess(elapsed, 1.5, f"detached stdout holder blocked for {elapsed:.2f}s")
        self.assertEqual("other_error", res2.status)
        self.assertFalse(res2.envelope.get("resumable", False))

        # 3) Detached stdout holder executed THROUGH agy_review_gate releases the shared marker lock.
        pid_file2 = self.root / "detached2.pid"
        gate_marker = self.root / "gate-lock-rounds.json"
        with mock.patch.object(to_agy, "POST_EXIT_DRAIN_SECONDS", 0.2), \
                mock.patch.object(to_agy, "CLEANUP_TIMEOUT_SECONDS", 0.2), \
                mock.patch.object(to_agy.shutil, "which", return_value=sys.executable), \
                mock.patch.object(to_agy, "build_agy_command", return_value=[sys.executable, str(holder), str(pid_file2)]), \
                contextlib.redirect_stderr(io.StringIO()):
            gate_res = to_agy.agy_review_gate(
                request_prompt="Review.",
                cd=str(self.root),
                handoff_dir=str(self.root / "handoffs"),
                marker_path=str(gate_marker),
                gate_id="gate-detached-lock",
                artifact_key="art-detached-lock",
                cost_log_path=str(self.root / "cost-lock.jsonl"),
                settings_path=str(self.root / "absent"),
                timeout_seconds=2.0,
                artifact_paths=[str(self.artifact)],
                agy_home=str(self.agy_home),
            )
        if pid_file2.exists():
            try:
                os.kill(int(pid_file2.read_text(encoding="utf-8").strip()), 9)
            except OSError:
                pass
        self.assertEqual("other_error", gate_res.status)
        self.assertFalse(gate_res.envelope.get("resumable", False))
        # Marker lock must be released and immediately acquirable.
        with common.round_cap_guard(str(gate_marker), "art-detached-lock") as decision:
            self.assertTrue(decision.allowed)

    @unittest.skipUnless(os.name == "posix", "POSIX process-group regression")
    def test_posix_selector_oserror_kills_live_child_and_post_exit_descendant(self) -> None:
        io_marker = self.root / "survived-io-error"
        io_script = self.root / "io_err_child.py"
        io_script.write_text(
            "import pathlib, sys, time\n"
            "time.sleep(0.5)\n"
            "pathlib.Path(sys.argv[1]).touch()\n",
            encoding="utf-8",
        )
        orig_selector = review_subprocess.selectors.DefaultSelector

        class FailingSelector:
            def __init__(self):
                self._inner = orig_selector()
            def register(self, *a, **kw):
                return self._inner.register(*a, **kw)
            def unregister(self, *a, **kw):
                return self._inner.unregister(*a, **kw)
            def get_map(self):
                return self._inner.get_map()
            def close(self):
                return self._inner.close()
            def select(self, timeout=None):
                raise OSError("injected selector failure")

        with mock.patch.object(review_subprocess.selectors, "DefaultSelector", FailingSelector):
            io_res = to_agy.run_agy_review(
                [sys.executable, str(io_script), str(io_marker)],
                timeout_seconds=2.0,
                prompt="Review.",
                cwd=str(self.root),
            )
        self.assertEqual("other_error", io_res.status)
        time.sleep(0.7)
        self.assertFalse(io_marker.exists(), "child survived selector OSError and kept running")

        # 5) POSIX launcher exits 0 AFTER spawning a same-PGID descendant, then select() raises OSError.
        #    Even though process.poll() == 0, finally MUST kill the PGID so the descendant cannot keep running.
        desc_marker = self.root / "descendant-survived-after-launcher-exit"
        launcher_script = self.root / "launcher_exits_early.py"
        launcher_script.write_text(
            "import pathlib, subprocess, sys, time\n"
            "marker = sys.argv[1]\n"
            "subprocess.Popen([sys.executable, '-c', "
            "'import pathlib, sys, time; time.sleep(0.45); pathlib.Path(sys.argv[1]).touch()', marker])\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        orig_selector2 = review_subprocess.selectors.DefaultSelector

        class PostExitFailingSelector:
            def __init__(self):
                self._inner = orig_selector2()
                self._calls = 0
            def register(self, *a, **kw):
                return self._inner.register(*a, **kw)
            def unregister(self, *a, **kw):
                return self._inner.unregister(*a, **kw)
            def get_map(self):
                return self._inner.get_map()
            def close(self):
                return self._inner.close()
            def select(self, timeout=None):
                self._calls += 1
                if self._calls == 1:
                    time.sleep(0.15)
                    raise OSError("injected post-launcher-exit selector failure")
                return self._inner.select(timeout=timeout)

        with mock.patch.object(review_subprocess.selectors, "DefaultSelector", PostExitFailingSelector):
            early_res = to_agy.run_agy_review(
                [sys.executable, str(launcher_script), str(desc_marker)],
                timeout_seconds=2.0,
                prompt="Review.",
                cwd=str(self.root),
            )
        self.assertEqual("other_error", early_res.status)
        time.sleep(0.65)
        self.assertFalse(
            desc_marker.exists(),
            "same-PGID descendant survived selector OSError after launcher exited 0",
        )

    @unittest.skipUnless(os.name == "posix", "POSIX pipe EIO regression")
    def test_posix_stdout_eio_after_init_fails_closed_in_main_and_drain_loops(self) -> None:
        import errno as _errno

        eio_script = self.root / "emit_init_then_chunk.py"
        eio_script.write_text(
            "import json, sys, time\n"
            "sys.stdin.read()\n"
            f"sys.stdout.write(json.dumps({{'event': 'init', 'conversation_id': '{SESSION}'}}) + '\\n')\n"
            "sys.stdout.flush()\n"
            "time.sleep(0.08)\n"
            "sys.stdout.write('{\"event\":\"step_update\"}\\n')\n"
            "sys.stdout.flush()\n"
            "time.sleep(5)\n",
            encoding="utf-8",
        )
        real_popen = subprocess.Popen
        real_os_read = os.read
        stdout_fd_box = {"fd": None, "saw_init": False, "injected": False}

        def tracking_popen(*a, **kw):
            proc = real_popen(*a, **kw)
            if proc.stdout is not None:
                stdout_fd_box["fd"] = proc.stdout.fileno()
            return proc

        def failing_stdout_read(fd, n):
            if fd == stdout_fd_box["fd"]:
                if not stdout_fd_box["saw_init"]:
                    data = real_os_read(fd, n)
                    if SESSION.encode("utf-8") in data:
                        stdout_fd_box["saw_init"] = True
                    return data
                stdout_fd_box["injected"] = True
                raise OSError(_errno.EIO, "Input/output error")
            return real_os_read(fd, n)

        eio_marker = self.root / "eio-rounds.json"
        with mock.patch.object(to_agy.subprocess, "Popen", side_effect=tracking_popen), \
                mock.patch.object(to_agy.os, "read", side_effect=failing_stdout_read), \
                mock.patch.object(to_agy.shutil, "which", return_value=sys.executable), \
                mock.patch.object(to_agy, "build_agy_command", return_value=[sys.executable, str(eio_script)]), \
                contextlib.redirect_stderr(io.StringIO()):
            eio_res = to_agy.agy_review_gate(
                request_prompt="Review.",
                cd=str(self.root),
                handoff_dir=str(self.root / "handoffs"),
                marker_path=str(eio_marker),
                gate_id="gate-posix-eio",
                artifact_key="art-posix-eio",
                cost_log_path=str(self.root / "cost-eio.jsonl"),
                settings_path=str(self.root / "absent"),
                timeout_seconds=2.0,
                artifact_paths=[str(self.artifact)],
                agy_home=str(self.agy_home),
            )
        self.assertTrue(stdout_fd_box["saw_init"], "test must read valid init before injecting EIO")
        self.assertTrue(stdout_fd_box["injected"], "test must actually inject EIO on child stdout FD")
        self.assertEqual("other_error", eio_res.status)
        self.assertFalse(eio_res.envelope.get("resumable", False))
        eio_state = json.loads(Path(eio_res.envelope["continuation_state_path"]).read_text(encoding="utf-8"))
        self.assertEqual("failed", eio_state["state"])

        # 6b) Hard POSIX stdout read EIO during timeout drain strictly AFTER valid init + killpg.
        drain_eio_script = self.root / "emit_init_then_sleep_drain.py"
        drain_eio_script.write_text(
            "import json, sys, time\n"
            "sys.stdin.read()\n"
            f"sys.stdout.write(json.dumps({{'event': 'init', 'conversation_id': '{SESSION}'}}) + '\\n')\n"
            "sys.stdout.flush()\n"
            "time.sleep(5)\n",
            encoding="utf-8",
        )
        drain_box = {"fd": None, "saw_init": False, "killed": False, "injected": False}
        real_killpg = os.killpg

        def tracking_popen_drain(*a, **kw):
            proc = real_popen(*a, **kw)
            if proc.stdout is not None:
                drain_box["fd"] = proc.stdout.fileno()
            return proc

        def tracking_killpg(pgid, sig):
            drain_box["killed"] = True
            return real_killpg(pgid, sig)

        def failing_drain_read(fd, n):
            if fd == drain_box["fd"]:
                if not drain_box["saw_init"]:
                    data = real_os_read(fd, n)
                    if SESSION.encode("utf-8") in data:
                        drain_box["saw_init"] = True
                    return data
                if drain_box["killed"]:
                    drain_box["injected"] = True
                    raise OSError(_errno.EIO, "Input/output error")
            return real_os_read(fd, n)

        with mock.patch.object(to_agy.subprocess, "Popen", side_effect=tracking_popen_drain), \
                mock.patch.object(to_agy.os, "killpg", side_effect=tracking_killpg), \
                mock.patch.object(to_agy.os, "read", side_effect=failing_drain_read), \
                mock.patch.object(to_agy.shutil, "which", return_value=sys.executable), \
                mock.patch.object(to_agy, "build_agy_command", return_value=[sys.executable, str(drain_eio_script)]), \
                contextlib.redirect_stderr(io.StringIO()):
            drain_res = to_agy.agy_review_gate(
                request_prompt="Review.",
                cd=str(self.root),
                handoff_dir=str(self.root / "handoffs"),
                marker_path=str(self.root / "eio-drain-rounds.json"),
                gate_id="gate-posix-drain-eio",
                artifact_key="art-posix-drain-eio",
                cost_log_path=str(self.root / "cost-drain-eio.jsonl"),
                settings_path=str(self.root / "absent"),
                timeout_seconds=0.25,
                artifact_paths=[str(self.artifact)],
                agy_home=str(self.agy_home),
            )
        self.assertTrue(drain_box["saw_init"])
        self.assertTrue(drain_box["injected"])
        self.assertEqual("other_error", drain_res.status)
        self.assertFalse(drain_res.envelope.get("resumable", False))
        drain_state = json.loads(Path(drain_res.envelope["continuation_state_path"]).read_text(encoding="utf-8"))
        self.assertEqual("failed", drain_state["state"])

    @unittest.skipUnless(os.name == "posix", "POSIX process-group cleanup regression")
    def test_posix_killpg_eperm_fails_closed_non_resumable(self) -> None:
        import errno as _errno

        eperm_pid_file = self.root / "eperm-descendant.pid"
        eperm_script = self.root / "eperm_launcher.py"
        eperm_script.write_text(
            "import json, pathlib, subprocess, sys, time\n"
            "sys.stdin.read()\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(10)'], "
            "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "pathlib.Path(sys.argv[1]).write_text(str(child.pid), encoding='utf-8')\n"
            f"sys.stdout.write(json.dumps({{'event': 'init', 'conversation_id': '{SESSION}'}}) + '\\n')\n"
            "sys.stdout.flush()\n"
            "time.sleep(0.35)\n",
            encoding="utf-8",
        )
        try:
            with mock.patch.object(to_agy.os, "killpg", side_effect=PermissionError(_errno.EPERM, "Operation not permitted")), \
                    mock.patch.object(to_agy.shutil, "which", return_value=sys.executable), \
                    mock.patch.object(to_agy, "build_agy_command", return_value=[sys.executable, str(eperm_script), str(eperm_pid_file)]), \
                    contextlib.redirect_stderr(io.StringIO()):
                eperm_res = to_agy.agy_review_gate(
                    request_prompt="Review.",
                    cd=str(self.root),
                    handoff_dir=str(self.root / "handoffs"),
                    marker_path=str(self.root / "eperm-rounds.json"),
                    gate_id="gate-posix-eperm",
                    artifact_key="art-posix-eperm",
                    cost_log_path=str(self.root / "cost-eperm.jsonl"),
                    settings_path=str(self.root / "absent"),
                    timeout_seconds=0.15,
                    artifact_paths=[str(self.artifact)],
                    agy_home=str(self.agy_home),
                )
        finally:
            if eperm_pid_file.exists():
                try:
                    os.kill(int(eperm_pid_file.read_text(encoding="utf-8").strip()), 9)
                except OSError:
                    pass
        self.assertEqual("other_error", eperm_res.status)
        self.assertFalse(eperm_res.envelope.get("resumable", False))
        eperm_state = json.loads(Path(eperm_res.envelope["continuation_state_path"]).read_text(encoding="utf-8"))
        self.assertEqual("failed", eperm_state["state"])

    @unittest.skipUnless(os.name == "posix", "POSIX stdin write regression")
    def test_posix_stdin_eio_fails_closed_and_early_exit_auth_preserved(self) -> None:
        import errno as _errno

        ok_no_stdin = self.root / "ignore_stdin_ok.py"
        ok_no_stdin.write_text(
            "import json, sys\n"
            f"sys.stdout.write(json.dumps({{'event': 'init', 'conversation_id': '{SESSION}'}}) + '\\n')\n"
            f"sys.stdout.write(json.dumps({{'event': 'result', 'result': {{'conversation_id': '{SESSION}', 'status': 'SUCCESS', 'response': 'APPROVE', 'usage': {{'input_tokens': 1, 'output_tokens': 1}}}}}}) + '\\n')\n"
            "sys.stdout.flush()\n",
            encoding="utf-8",
        )
        real_popen = subprocess.Popen
        real_os_write = os.write
        stdin_fd_box = {"fd": None, "injected": False}

        def tracking_popen_stdin(*a, **kw):
            proc = real_popen(*a, **kw)
            if proc.stdin is not None:
                stdin_fd_box["fd"] = proc.stdin.fileno()
            return proc

        def failing_stdin_write(fd, data):
            if fd == stdin_fd_box["fd"]:
                stdin_fd_box["injected"] = True
                raise OSError(_errno.EIO, "Input/output error")
            return real_os_write(fd, data)

        stdin_out = self.root / "stdin-eio-review.md"
        stdin_marker = self.root / "stdin-eio-rounds.json"
        stdin_cost = self.root / "stdin-eio-cost.jsonl"
        with mock.patch.object(to_agy.subprocess, "Popen", side_effect=tracking_popen_stdin), \
                mock.patch.object(to_agy.os, "write", side_effect=failing_stdin_write), \
                mock.patch.object(to_agy.shutil, "which", return_value=sys.executable), \
                mock.patch.object(to_agy, "build_agy_command", return_value=[sys.executable, str(ok_no_stdin)]), \
                contextlib.redirect_stderr(io.StringIO()):
            stdin_eio_res = to_agy.agy_review_gate(
                request_prompt="Review.",
                cd=str(self.root),
                handoff_dir=str(self.root / "handoffs"),
                marker_path=str(stdin_marker),
                gate_id="gate-posix-stdin-eio",
                artifact_key="art-posix-stdin-eio",
                cost_log_path=str(stdin_cost),
                output_path=str(stdin_out),
                settings_path=str(self.root / "absent"),
                timeout_seconds=2.0,
                artifact_paths=[str(self.artifact)],
                agy_home=str(self.agy_home),
            )
        self.assertTrue(stdin_fd_box["injected"], "test must actually inject EIO on child stdin FD")
        self.assertEqual("other_error", stdin_eio_res.status)
        self.assertIn("stdin pipe write failed", stdin_eio_res.envelope["detail"])
        self.assertFalse(stdin_out.exists())
        self.assertEqual(0, json.loads(stdin_marker.read_text(encoding="utf-8"))["art-posix-stdin-eio"]["successes"])
        self.assertEqual(1, len(stdin_cost.read_text(encoding="utf-8").splitlines()))
        self.assertTrue(Path(stdin_eio_res.envelope["handoff_path"]).is_file())

        # Early-exit non-zero auth error with BrokenPipeError on stdin MUST still report auth_failure.
        early_auth = self.root / "early_auth_err.py"
        early_auth.write_text(
            "import sys\n"
            "sys.stdin.close()\n"
            "sys.stderr.write('authentication required: please login\\n')\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        with mock.patch.object(to_agy.shutil, "which", return_value=sys.executable), \
                mock.patch.object(to_agy, "build_agy_command", return_value=[sys.executable, str(early_auth)]), \
                contextlib.redirect_stderr(io.StringIO()):
            auth_res = to_agy.agy_review_gate(
                request_prompt="Review." + ("x" * 200000),
                cd=str(self.root),
                handoff_dir=str(self.root / "handoffs"),
                marker_path=str(self.root / "early-auth-rounds.json"),
                gate_id="gate-early-auth",
                artifact_key="art-early-auth",
                cost_log_path=str(self.root / "early-auth-cost.jsonl"),
                settings_path=str(self.root / "absent"),
                timeout_seconds=2.0,
                artifact_paths=[str(self.artifact)],
                agy_home=str(self.agy_home),
            )
        self.assertEqual("auth_failure", auth_res.status)

    def test_windows_stdout_read_eio_fails_closed(self) -> None:
        class WindowsOS:
            name = "nt"
            def __getattr__(self, name):
                return getattr(os, name)

        class EioPipe:
            def __init__(self, first: bytes):
                self._first = first
            def read(self, _n=-1):
                if self._first:
                    out, self._first = self._first, b""
                    return out
                raise OSError(5, "Input/output error")
            def close(self):
                pass

        class DonePipe:
            def read(self, _n=-1):
                return b""
            def close(self):
                pass

        class OkStdin:
            def write(self, data):
                return len(data)
            def close(self):
                pass

        killer_proc = mock.MagicMock()
        killer_proc.returncode = 0
        killer_proc.wait.return_value = 0

        eio_proc = mock.MagicMock()
        eio_proc.pid = 777771
        eio_proc.returncode = 1
        eio_proc.stdin = OkStdin()
        eio_proc.stdout = EioPipe(_init_line(SESSION))
        eio_proc.stderr = DonePipe()
        eio_proc.wait.side_effect = [subprocess.TimeoutExpired(["agy"], 1.0), 1]

        with mock.patch.object(to_agy, "os", WindowsOS()), \
                mock.patch.object(to_agy, "CLEANUP_TIMEOUT_SECONDS", 0.2), \
                mock.patch.object(
                    to_agy.subprocess,
                    "Popen",
                    side_effect=lambda argv, **kw: killer_proc if argv and argv[0] == "taskkill" else eio_proc,
                ), \
                mock.patch.object(to_agy.shutil, "which", return_value="/opt/bin/agy"), \
                contextlib.redirect_stderr(io.StringIO()):
            res_a = to_agy.agy_review_gate(
                request_prompt="Review.",
                cd=str(self.root),
                handoff_dir=str(self.root / "handoffs"),
                marker_path=str(self.root / "win-eio-rounds.json"),
                gate_id="gate-win-eio",
                artifact_key="art-win-eio",
                cost_log_path=str(self.root / "cost-win-eio.jsonl"),
                settings_path=str(self.root / "absent"),
                timeout_seconds=1.0,
                artifact_paths=[str(self.artifact)],
                agy_home=str(self.agy_home),
            )
        self.assertEqual("other_error", res_a.status)
        self.assertFalse(res_a.envelope.get("resumable", False))

    def test_windows_thread_start_runtime_error_fails_closed_with_audit(self) -> None:
        class WindowsOS:
            name = "nt"
            def __getattr__(self, name):
                return getattr(os, name)

        class DonePipe:
            def read(self, _n=-1):
                return b""
            def close(self):
                pass

        class OkStdin:
            def write(self, data):
                return len(data)
            def close(self):
                pass

        killer_proc = mock.MagicMock()
        killer_proc.returncode = 0
        killer_proc.wait.return_value = 0

        thr_proc = mock.MagicMock()
        thr_proc.pid = 777772
        thr_proc.returncode = 1
        thr_proc.stdin = OkStdin()
        thr_proc.stdout = DonePipe()
        thr_proc.stderr = DonePipe()
        thr_proc.wait.return_value = 1

        real_thread_cls = threading.Thread
        start_count = {"n": 0}

        class SecondStartFailThread(real_thread_cls):
            def start(self):
                start_count["n"] += 1
                if start_count["n"] == 2:
                    raise RuntimeError("can't start new thread")
                return super().start()

        cost_log_b = self.root / "cost-win-thr.jsonl"
        with mock.patch.object(to_agy, "os", WindowsOS()), \
                mock.patch.object(to_agy, "CLEANUP_TIMEOUT_SECONDS", 0.2), \
                mock.patch.object(
                    to_agy.subprocess,
                    "Popen",
                    side_effect=lambda argv, **kw: killer_proc if argv and argv[0] == "taskkill" else thr_proc,
                ), \
                mock.patch.object(review_subprocess.threading, "Thread", SecondStartFailThread), \
                mock.patch.object(to_agy.shutil, "which", return_value="/opt/bin/agy"), \
                contextlib.redirect_stderr(io.StringIO()):
            res_b = to_agy.agy_review_gate(
                request_prompt="Review.",
                cd=str(self.root),
                handoff_dir=str(self.root / "handoffs"),
                marker_path=str(self.root / "win-thr-rounds.json"),
                gate_id="gate-win-thr",
                artifact_key="art-win-thr",
                cost_log_path=str(cost_log_b),
                settings_path=str(self.root / "absent"),
                timeout_seconds=1.0,
                artifact_paths=[str(self.artifact)],
                agy_home=str(self.agy_home),
            )
        self.assertEqual("other_error", res_b.status)
        self.assertFalse(res_b.envelope.get("resumable", False))
        self.assertTrue(cost_log_b.is_file())
        self.assertEqual(1, len(cost_log_b.read_text(encoding="utf-8").splitlines()))
        self.assertTrue(Path(res_b.envelope["handoff_path"]).is_file())
        state_b = json.loads(Path(res_b.envelope["continuation_state_path"]).read_text(encoding="utf-8"))
        self.assertEqual("failed", state_b["state"])
        self.assertTrue(thr_proc.kill.called)

    def test_windows_stdin_eio_fails_closed_and_einval_preserves_early_auth(self) -> None:
        import errno as _errno

        class WindowsOS:
            name = "nt"
            def __getattr__(self, name):
                return getattr(os, name)

        class ErrorStdin:
            def __init__(self, err: int, msg: str):
                self._err = err
                self._msg = msg
            def write(self, _data):
                raise OSError(self._err, self._msg)
            def close(self):
                pass

        class PayloadPipe:
            def __init__(self, payload: bytes):
                self._buf = payload
            def read(self, _n=-1):
                out, self._buf = self._buf, b""
                return out
            def close(self):
                pass

        killer_proc = mock.MagicMock()
        killer_proc.returncode = 0
        killer_proc.wait.return_value = 0

        # 1) Hard EIO on stdin.write with exit 0 valid JSON -> MUST NOT succeed.
        win_stdin_proc = mock.MagicMock()
        win_stdin_proc.pid = 777773
        win_stdin_proc.returncode = 0
        win_stdin_proc.stdin = ErrorStdin(_errno.EIO, "Input/output error")
        win_stdin_proc.stdout = PayloadPipe(_init_line(SESSION) + _result_line(SESSION))
        win_stdin_proc.stderr = PayloadPipe(b"")
        win_stdin_proc.wait.return_value = 0

        win_stdin_out = self.root / "win-stdin-review.md"
        win_stdin_marker = self.root / "win-stdin-rounds.json"
        win_stdin_cost = self.root / "win-stdin-cost.jsonl"
        with mock.patch.object(to_agy, "os", WindowsOS()), \
                mock.patch.object(to_agy, "CLEANUP_TIMEOUT_SECONDS", 0.2), \
                mock.patch.object(
                    to_agy.subprocess,
                    "Popen",
                    side_effect=lambda argv, **kw: killer_proc if argv and argv[0] == "taskkill" else win_stdin_proc,
                ), \
                mock.patch.object(to_agy.shutil, "which", return_value="/opt/bin/agy"), \
                contextlib.redirect_stderr(io.StringIO()):
            res_c = to_agy.agy_review_gate(
                request_prompt="Review.",
                cd=str(self.root),
                handoff_dir=str(self.root / "handoffs"),
                marker_path=str(win_stdin_marker),
                gate_id="gate-win-stdin-eio",
                artifact_key="art-win-stdin-eio",
                cost_log_path=str(win_stdin_cost),
                output_path=str(win_stdin_out),
                settings_path=str(self.root / "absent"),
                timeout_seconds=1.0,
                artifact_paths=[str(self.artifact)],
                agy_home=str(self.agy_home),
            )
        self.assertEqual("other_error", res_c.status)
        self.assertFalse(win_stdin_out.exists())
        self.assertEqual(0, json.loads(win_stdin_marker.read_text(encoding="utf-8"))["art-win-stdin-eio"]["successes"])
        self.assertEqual(1, len(win_stdin_cost.read_text(encoding="utf-8").splitlines()))
        self.assertTrue(Path(res_c.envelope["handoff_path"]).is_file())

        # 2) Windows EINVAL on early-closed stdin with non-zero exit + auth error MUST preserve auth_failure.
        auth_proc = mock.MagicMock()
        auth_proc.pid = 777774
        auth_proc.returncode = 2
        auth_proc.stdin = ErrorStdin(_errno.EINVAL, "Invalid argument")
        auth_proc.stdout = PayloadPipe(b"")
        auth_proc.stderr = PayloadPipe(b"authentication required: please login\n")
        auth_proc.wait.return_value = 2

        with mock.patch.object(to_agy, "os", WindowsOS()), \
                mock.patch.object(to_agy, "CLEANUP_TIMEOUT_SECONDS", 0.2), \
                mock.patch.object(
                    to_agy.subprocess,
                    "Popen",
                    side_effect=lambda argv, **kw: killer_proc if argv and argv[0] == "taskkill" else auth_proc,
                ), \
                mock.patch.object(to_agy.shutil, "which", return_value="/opt/bin/agy"), \
                contextlib.redirect_stderr(io.StringIO()):
            res_auth = to_agy.agy_review_gate(
                request_prompt="Review.",
                cd=str(self.root),
                handoff_dir=str(self.root / "handoffs"),
                marker_path=str(self.root / "win-einval-auth-rounds.json"),
                gate_id="gate-win-einval-auth",
                artifact_key="art-win-einval-auth",
                cost_log_path=str(self.root / "cost-win-einval-auth.jsonl"),
                settings_path=str(self.root / "absent"),
                timeout_seconds=1.0,
                artifact_paths=[str(self.artifact)],
                agy_home=str(self.agy_home),
            )
        self.assertEqual("auth_failure", res_auth.status)

        # 3) Windows EINVAL on stdin with exit 0 valid JSON MUST still reject incomplete prompt delivery.
        einval_ok_proc = mock.MagicMock()
        einval_ok_proc.pid = 777775
        einval_ok_proc.returncode = 0
        einval_ok_proc.stdin = ErrorStdin(_errno.EINVAL, "Invalid argument")
        einval_ok_proc.stdout = PayloadPipe(_init_line(SESSION) + _result_line(SESSION))
        einval_ok_proc.stderr = PayloadPipe(b"")
        einval_ok_proc.wait.return_value = 0

        with mock.patch.object(to_agy, "os", WindowsOS()), \
                mock.patch.object(to_agy, "CLEANUP_TIMEOUT_SECONDS", 0.2), \
                mock.patch.object(
                    to_agy.subprocess,
                    "Popen",
                    side_effect=lambda argv, **kw: killer_proc if argv and argv[0] == "taskkill" else einval_ok_proc,
                ), \
                mock.patch.object(to_agy.shutil, "which", return_value="/opt/bin/agy"), \
                contextlib.redirect_stderr(io.StringIO()):
            res_einval_ok = to_agy.agy_review_gate(
                request_prompt="Review.",
                cd=str(self.root),
                handoff_dir=str(self.root / "handoffs"),
                marker_path=str(self.root / "win-einval-ok-rounds.json"),
                gate_id="gate-win-einval-ok",
                artifact_key="art-win-einval-ok",
                cost_log_path=str(self.root / "cost-win-einval-ok.jsonl"),
                settings_path=str(self.root / "absent"),
                timeout_seconds=1.0,
                artifact_paths=[str(self.artifact)],
                agy_home=str(self.agy_home),
            )
        self.assertEqual("other_error", res_einval_ok.status)

    def test_windows_help_probe_timeout_is_bounded_without_unbounded_communicate(self) -> None:
        class WindowsOS:
            name = "nt"
            def __getattr__(self, name):
                return getattr(os, name)

        unblock_reader = threading.Event()

        class HungPipe:
            def read(self, _n=-1):
                unblock_reader.wait(timeout=3.0)
                return b""
            def close(self):
                pass

        class DoneStdin:
            def close(self):
                pass

        help_proc = mock.MagicMock()
        help_proc.pid = 777776
        help_proc.returncode = 1
        help_proc.stdin = DoneStdin()
        help_proc.stdout = HungPipe()
        help_proc.stderr = HungPipe()
        help_proc.wait.side_effect = [subprocess.TimeoutExpired(["agy", "--help"], 0.1), 1]
        help_proc.communicate.side_effect = AssertionError("help probe must not call unbounded communicate()")

        killer_proc = mock.MagicMock()
        killer_proc.returncode = 0
        killer_proc.wait.return_value = 0

        try:
            t0 = time.monotonic()
            with mock.patch.object(to_agy, "os", WindowsOS()), \
                    mock.patch.object(to_agy, "CLEANUP_TIMEOUT_SECONDS", 0.1), \
                    mock.patch.object(
                        to_agy.subprocess,
                        "Popen",
                        side_effect=lambda argv, **kw: killer_proc if argv and argv[0] == "taskkill" else help_proc,
                    ):
                probed = to_agy.agy_supported_flags(executable="/opt/bin/agy", timeout_seconds=0.1)
            elapsed = time.monotonic() - t0
        finally:
            unblock_reader.set()

        self.assertIsNone(probed)
        self.assertLess(elapsed, 1.5, f"Windows --help probe blocked for {elapsed:.2f}s")
        self.assertFalse(help_proc.communicate.called)

    def test_resume_refuses_recorded_uuid_matching_current_sensitive_env_before_launch(self) -> None:
        # 1) Establish a legitimate timeout state with SESSION while GEMINI_API_KEY is unset.
        first = self.call()
        self.assertEqual("timeout", first.status)
        self.assertTrue(first.envelope["resumable"])
        state_path = Path(first.envelope["continuation_state_path"])
        before_state_bytes = state_path.read_bytes()
        before_mtime_ns = state_path.stat().st_mtime_ns

        # 2) Now GEMINI_API_KEY matches the previously recorded SESSION UUID.
        #    --resume MUST reject inside the lock BEFORE building --conversation or invoking runner,
        #    and MUST NOT rewrite the state file with the matching value.
        self.calls.clear()
        self.timeout = False
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": SESSION}):
            resumed = self.call(resume=True)

        self.assertEqual("continuation_rejected", resumed.status)
        self.assertFalse(resumed.envelope.get("resumable", False))
        self.assertEqual([], self.calls, "runner must never be invoked with a sensitive UUID in --conversation")
        self.assertEqual(before_state_bytes, state_path.read_bytes())
        self.assertEqual(before_mtime_ns, state_path.stat().st_mtime_ns)
        handoff_text = Path(resumed.envelope["handoff_path"]).read_text(encoding="utf-8")
        self.assertNotIn(SESSION, handoff_text)

    def test_windows_hung_stdin_writer_fails_closed_instead_of_returning_success(self) -> None:
        class WindowsOS:
            name = "nt"
            def __getattr__(self, name):
                return getattr(os, name)

        unblock_writer = threading.Event()

        class HungStdin:
            def write(self, _data):
                unblock_writer.wait(timeout=3.0)
                return 0
            def close(self):
                pass

        class DonePipe:
            def __init__(self, payload: bytes):
                self._buf = payload
            def read(self, _n=-1):
                out, self._buf = self._buf, b""
                return out
            def close(self):
                pass

        main_proc = mock.MagicMock()
        main_proc.pid = 888888
        main_proc.returncode = 0
        main_proc.stdin = HungStdin()
        main_proc.stdout = DonePipe(_init_line(SESSION) + _result_line(SESSION))
        main_proc.stderr = DonePipe(b"")
        main_proc.wait.return_value = 0

        killer_proc = mock.MagicMock()
        killer_proc.returncode = 0
        killer_proc.wait.return_value = 0

        def fake_popen(argv, **kwargs):
            if argv and argv[0] == "taskkill":
                return killer_proc
            return main_proc

        try:
            with mock.patch.object(to_agy, "os", WindowsOS()), \
                    mock.patch.object(to_agy, "POST_EXIT_DRAIN_SECONDS", 0.1), \
                    mock.patch.object(to_agy, "CLEANUP_TIMEOUT_SECONDS", 0.1), \
                    mock.patch.object(to_agy.subprocess, "Popen", side_effect=fake_popen):
                res = to_agy.run_agy_review(
                    ["agy"],
                    runner=to_agy._run_agy_subprocess,
                    timeout_seconds=1.0,
                    prompt="Review.",
                    cwd=str(self.root),
                )
        finally:
            unblock_writer.set()

        self.assertEqual("other_error", res.status)
        self.assertFalse(res.envelope.get("resumable", False))

    def test_windows_cleanup_uses_devnull_taskkill_and_never_blocks_on_hung_reader(self) -> None:
        class WindowsOS:
            name = "nt"
            def __getattr__(self, name):
                return getattr(os, name)

        unblock_reader = threading.Event()

        class HungPipe:
            def __init__(self):
                self.close_called = False
            def read(self, _n=-1):
                unblock_reader.wait(timeout=3.0)
                return b""
            def close(self):
                self.close_called = True

        class DummyStdin:
            def __init__(self):
                self.written = bytearray()
            def write(self, data):
                self.written.extend(data)
                return len(data)
            def close(self):
                pass

        hung_out = HungPipe()
        hung_err = HungPipe()
        dummy_in = DummyStdin()

        main_proc = mock.MagicMock()
        main_proc.pid = 999999
        main_proc.stdin = dummy_in
        main_proc.stdout = hung_out
        main_proc.stderr = hung_err
        main_proc.wait.side_effect = [subprocess.TimeoutExpired(["agy"], 0.1), 1]

        killer_proc = mock.MagicMock()
        killer_proc.wait.side_effect = [subprocess.TimeoutExpired(["taskkill"], 0.1), 0]
        killer_proc.returncode = 1

        popen_calls: list[tuple[list, dict]] = []

        def fake_popen(argv, **kwargs):
            popen_calls.append((list(argv), dict(kwargs)))
            if argv and argv[0] == "taskkill":
                return killer_proc
            return main_proc

        large_prompt = "X" * (300 * 1024)
        t0 = time.monotonic()
        try:
            with mock.patch.object(to_agy, "os", WindowsOS()), \
                    mock.patch.object(to_agy, "CLEANUP_TIMEOUT_SECONDS", 0.1), \
                    mock.patch.object(to_agy, "POST_EXIT_DRAIN_SECONDS", 0.1), \
                    mock.patch.object(to_agy.subprocess, "Popen", side_effect=fake_popen):
                res = to_agy.run_agy_review(
                    ["agy"],
                    runner=to_agy._run_agy_subprocess,
                    timeout_seconds=0.1,
                    prompt=large_prompt,
                    cwd=str(self.root),
                )
        finally:
            unblock_reader.set()

        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 1.5)
        self.assertEqual("other_error", res.status)
        self.assertFalse(res.envelope.get("resumable", False))
        # Verify taskkill used DEVNULL (no capture_output) and main_proc.kill() ran.
        taskkill_calls = [(a, kw) for a, kw in popen_calls if a and a[0] == "taskkill"]
        self.assertEqual(1, len(taskkill_calls))
        self.assertEqual(subprocess.DEVNULL, taskkill_calls[0][1].get("stdout"))
        self.assertEqual(subprocess.DEVNULL, taskkill_calls[0][1].get("stderr"))
        self.assertTrue(main_proc.kill.called)
        self.assertFalse(hung_out.close_called, "must not call blocking close() on hung Windows reader")

    @unittest.skipIf(os.name == "nt", "POSIX executable fixture")
    def test_source_cli_real_subprocess_timeout_resume_and_relative_path_bin(self) -> None:
        # Put fake `agy` in a relative `./relbin` directory inside skills/cross-agent-review?
        # Even cleaner: run python from self.root/work with PYTHONPATH=SKILL_DIR,
        # and PATH="./relbin:<existing>" so shutil.which("agy") returns a relative path!
        work = self.root / "work"
        relbin = work / "relbin"
        relbin.mkdir(parents=True)
        repo_dir = self.root / "target-repo"
        repo_dir.mkdir()
        art = repo_dir / "code.py"
        art.write_text("print('hi')\n", encoding="utf-8")

        fake_home = self.root / "fake-home"
        fake_home.mkdir()

        executable = relbin / "agy"
        executable.write_text(
            "#!" + sys.executable + "\n"
            "import json, os, pathlib, sys, time\n"
            "args = sys.argv[1:]\n"
            "if '--help' in args:\n"
            "    print('Usage of agy:')\n"
            "    print('  --add-dir  Add dir')\n"
            "    print('  --conversation  Resume by ID')\n"
            "    print('  --dangerously-skip-permissions  Auto approve')\n"
            "    print('  --disable-slash-commands  Disable slash')\n"
            "    print('  --input-format  Input (text, stream-json)')\n"
            "    print('  --model  Model')\n"
            "    print('  --output-format  Output (text, json, stream-json)')\n"
            "    sys.exit(0)\n"
            "line = sys.stdin.readline()\n"
            "msg = json.loads(line)\n"
            "prompt = msg['message']['content']\n"
            "assert 'Review code.py' in prompt\n"
            f"sid = '{SESSION}'\n"
            "db = pathlib.Path.home() / '.gemini' / 'antigravity-cli' / 'conversations' / (sid + '.db')\n"
            "db.parent.mkdir(parents=True, exist_ok=True)\n"
            "if not any(a.startswith('--conversation=') for a in args):\n"
            "    db.write_bytes(b'SQLite format 3\\x00fake')\n"
            "    print(json.dumps({'event': 'init', 'conversation_id': sid}), flush=True)\n"
            "    time.sleep(10)\n"
            "else:\n"
            "    assert f'--conversation={sid}' in args\n"
            "    assert 'SAME unfinished review' in prompt\n"
            "    assert db.is_file() and db.stat().st_size > 0\n"
            "    print(json.dumps({'event': 'init', 'conversation_id': sid}), flush=True)\n"
            "    print(json.dumps({'event': 'result', 'result': {'conversation_id': sid, 'status': 'SUCCESS', 'response': 'APPROVE\\nFixture checked.', 'num_turns': 2, 'usage': {'input_tokens': 5, 'output_tokens': 4}}}), flush=True)\n",
            encoding="utf-8",
        )
        executable.chmod(0o755)

        request = self.root / "request.md"
        request.write_text("Review code.py; do not edit it.", encoding="utf-8")

        base_args = [
            sys.executable, "-B", "-m", "scripts.to_agy",
            "--request-file", str(request),
            "--cd", str(repo_dir),
            "--handoff-dir", str(self.root / "handoffs"),
            "--marker-path", str(self.marker),
            "--gate-id", "gate-cli-1",
            "--artifact-key", "artifact-a",
            "--cost-log", str(self.root / "cost.jsonl"),
            "--output", str(self.root / "review.md"),
            "--settings", str(self.root / "absent-settings"),
            "--artifact-path", "code.py",
            "--timeout-seconds", "0.35",
        ]
        env = {
            **os.environ,
            "HOME": str(fake_home),
            "PYTHONPATH": str(SKILL_DIR),
            "PATH": "./relbin" + os.pathsep + os.environ.get("PATH", ""),
        }
        first = subprocess.run(base_args, cwd=str(work), env=env, capture_output=True, text=True, timeout=10)
        first_payload = json.loads(first.stdout)
        self.assertEqual("timeout", first_payload["status"], first.stderr)
        self.assertEqual(SESSION, first_payload["session_id"])
        self.assertTrue(first_payload["resumable"])

        resume_args = list(base_args)
        resume_args[-1] = "5"
        resume_args.append("--resume")
        second = subprocess.run(resume_args, cwd=str(work), env=env, capture_output=True, text=True, timeout=10)
        second_payload = json.loads(second.stdout)
        self.assertEqual("success", second_payload["status"], second.stderr)
        self.assertEqual({"attempts": 1, "successes": 1}, self.counts())

        third = subprocess.run(resume_args, cwd=str(work), env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual("continuation_rejected", json.loads(third.stdout)["status"])
        self.assertNotIn("review_started", third.stderr)
        self.assertEqual({"attempts": 1, "successes": 1}, self.counts())

    @unittest.skipUnless(os.name == "posix", "POSIX real-subprocess stream progress regression")
    def test_live_stream_emits_redacted_progress_and_heartbeat_without_polluting_stdout(self) -> None:
        secret = "AIzaSyLiveProgressSecret000111222"
        script = self.root / "stream_progress_child.py"
        script.write_text(
            "import json, sys, time\n"
            "sys.stdin.read()\n"
            f"print(json.dumps({{'event': 'init', 'conversation_id': '{SESSION}'}}), flush=True)\n"
            "time.sleep(0.22)\n"
            "print(json.dumps({'event': 'step_update', 'step_update': {'step_index': 1, 'state': 'ACTIVE', 'step_type': 'tool', 'tool_name': 'read_file'}}), flush=True)\n"
            "print(json.dumps({'event': 'step_update', 'step_update': {'step_index': 1, 'state': 'DONE', 'step_type': 'tool', 'tool_name': 'read_file'}}), flush=True)\n"
            "for i in range(5):\n"
            "    print(json.dumps({'event': 'step_update', 'step_update': {'step_index': 2, 'state': 'ACTIVE', 'step_type': 'agent_response', 'text_delta': f'chunk-{i}'}}), flush=True)\n"
            "print(json.dumps({'event': 'step_update', 'step_update': {'step_index': 2, 'state': 'DONE', 'step_type': 'agent_response', 'text_delta': '\\n'}}), flush=True)\n"
            f"print(json.dumps({{'event': 'result', 'result': {{'conversation_id': '{SESSION}', 'status': 'SUCCESS', 'response': 'APPROVE\\nClean.', 'usage': {{'input_tokens': 10, 'output_tokens': 5}}}}}}), flush=True)\n",
            encoding="utf-8",
        )
        stderr_buf = io.StringIO()
        out_path = self.root / "progress-review.md"
        with mock.patch.dict(os.environ, {"GOOGLE_API_KEY": secret}), \
                mock.patch.object(to_agy, "HEARTBEAT_INTERVAL_SECONDS", 0.08), \
                mock.patch.object(to_agy.shutil, "which", return_value=sys.executable), \
                mock.patch.object(to_agy, "build_agy_command", return_value=[sys.executable, str(script)]), \
                contextlib.redirect_stderr(stderr_buf):
            res = to_agy.agy_review_gate(
                request_prompt="Review.",
                cd=str(self.root),
                handoff_dir=str(self.root / "handoffs"),
                marker_path=str(self.root / "prog-rounds.json"),
                gate_id=f"gate-prog-{secret}",
                artifact_key="art-prog",
                cost_log_path=str(self.root / "prog-cost.jsonl"),
                output_path=str(out_path),
                settings_path=str(self.root / "absent"),
                timeout_seconds=5.0,
                artifact_paths=[str(self.artifact)],
                agy_home=str(self.agy_home),
            )
        self.assertEqual("success", res.status)
        raw_stderr = stderr_buf.getvalue()
        self.assertNotIn(secret, raw_stderr)
        self.assertNotIn("chunk-0", raw_stderr)
        events = [json.loads(line) for line in raw_stderr.splitlines() if line.strip()]
        self.assertEqual("review_started", events[0]["status"])
        progress = [e for e in events if e.get("status") == "review_progress"]
        ev_names = [e["event"] for e in progress]
        self.assertIn("init", ev_names)
        self.assertIn("heartbeat", ev_names)
        self.assertIn("step_update", ev_names)
        self.assertIn("result", ev_names)
        # Heartbeat during initial silence must report step_count == 0 (distinguishes startup/MCP stall).
        hb_before_step = [e for e in progress if e["event"] == "heartbeat"][0]
        self.assertEqual(0, hb_before_step["step_count"])
        # Rapid identical ACTIVE text_delta chunks must be deduplicated (not 5 separate events).
        active_resp_events = [
            e for e in progress
            if e["event"] == "step_update"
            and e.get("last_step_type") == "agent_response"
            and e.get("last_step_state") == "ACTIVE"
        ]
        self.assertEqual(1, len(active_resp_events))
        self.assertNotIn("last_tool_name", active_resp_events[0])

    def test_first_empty_step_update_is_emitted_and_duplicates_are_throttled(self):
        stderr = io.StringIO()
        with mock.patch.object(to_agy.time, "monotonic", return_value=1.0), contextlib.redirect_stderr(stderr):
            tracker = to_agy._AgyProgressTracker(gate_id="gate", artifact_key="artifact", attempt=1)
            try:
                tracker.feed_chunk(b'{"event":"step_update","step_update":{}}\n' * 2)
            finally:
                tracker.close()
        events = [json.loads(line) for line in stderr.getvalue().splitlines()]
        self.assertEqual(["step_update"], [event["event"] for event in events])
        self.assertEqual(1, events[0]["step_count"])

    def test_sparse_step_updates_only_inherit_fields_from_the_same_step(self):
        steps = [
            {"step_index": 2, "state": "ACTIVE", "tool_name": "read_file"},
            {"step_index": 2, "step_type": "tool"},
            {"step_type": "agent_response"},
        ]
        raw = _init_line()
        for index, step in enumerate(steps):
            raw += (json.dumps({"event": "step_update", "step_update": step}) + "\n").encode()
            if index == 1:
                parsed = to_agy.parse_agy_stream(raw)
                self.assertEqual("ACTIVE", parsed["last_step_state"])
                self.assertEqual("read_file", parsed["last_tool_name"])
        parsed = to_agy.parse_agy_stream(raw)
        self.assertEqual("agent_response", parsed["last_step_type"])
        self.assertIsNone(parsed["last_step_index"])
        self.assertIsNone(parsed["last_step_state"])
        self.assertIsNone(parsed["last_tool_name"])

    @unittest.skipUnless(os.name == "posix", "POSIX post-exit pipe retention regression")
    def test_failed_pipe_cleanup_retains_terminal_result_and_structured_stderr(self):
        terminal = {"event": "result", "result": {
            "status": "INTERRUPTED", "finished_reason": "interrupted"
        }}
        agy_error = {"status": "CANCELED", "reason": "interrupted", "retryable": False}
        payload = _init_line() + (json.dumps(terminal) + "\n").encode()
        script = self.root / "interrupted_child.py"
        script.write_text(
            "import subprocess, sys\n"
            "sys.stdin.buffer.read()\n"
            f"sys.stdout.buffer.write({payload!r}); sys.stdout.flush()\n"
            f"print({'AGY_ERROR: ' + json.dumps(agy_error)!r}, file=sys.stderr, flush=True)\n"
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(5)'])\n"
        )
        with mock.patch.object(to_agy, "POST_EXIT_DRAIN_SECONDS", 0.2):
            result = to_agy.run_agy_review([sys.executable, str(script)], timeout_seconds=2)
        self.assertEqual("other_error", result.status)
        self.assertIn("post-exit pipe drain timed out", result.envelope["detail"])
        diag = result.envelope["diagnostics"]
        self.assertEqual("after_terminal_result", diag["phase"])
        self.assertTrue(diag["interrupted"])
        self.assertEqual("interrupted", diag["finished_reason"])
        self.assertEqual(agy_error, diag["agy_error"])

    def test_timeout_and_interrupted_handoffs_record_phase_diagnostics_and_log_file(self) -> None:
        # 1) Timeout with init + 0 step_update -> phase="waiting_first_step" + agy_log_path recorded in handoff.
        log_file_1 = self.root / "agy-r1.cli.log"
        seen_argv: list[list[str]] = []

        def timeout_no_steps(argv, **kwargs):
            seen_argv.append(list(argv))
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"], output=_init_line(SESSION), stderr=b"")

        res1 = self.call(runner=timeout_no_steps, log_file=str(log_file_1))
        self.assertEqual("timeout", res1.status)
        self.assertTrue(res1.envelope["resumable"])
        self.assertIn(f"--log-file={os.path.realpath(str(log_file_1))}", seen_argv[-1])
        diag1 = res1.envelope["diagnostics"]
        self.assertEqual("waiting_first_step", diag1["phase"])
        self.assertTrue(diag1["init_received"])
        self.assertEqual(0, diag1["step_update_count"])
        self.assertEqual(os.path.realpath(str(log_file_1)), diag1["agy_log_path"])
        handoff1 = Path(res1.envelope["handoff_path"]).read_text(encoding="utf-8")
        self.assertIn("## Execution diagnostics", handoff1)
        self.assertIn("waiting_first_step", handoff1)
        self.assertIn(os.path.realpath(str(log_file_1)), handoff1)

        # Resume with a DIFFERENT --log-file MUST succeed (log_file is per-run, not continuation-bound).
        self.history.parent.mkdir(parents=True, exist_ok=True)
        self.history.write_bytes(b"SQLite format 3\x00dummy-session-data")
        log_file_resume = self.root / "agy-r1-resume.cli.log"
        step_bytes = (
            _init_line(SESSION)
            + (json.dumps({"event": "step_update", "step_update": {"step_index": 1, "state": "DONE", "step_type": "tool", "tool_name": "read_file"}}) + "\n").encode()
            + (json.dumps({"event": "step_update", "step_update": {"step_index": 2, "state": "ACTIVE", "step_type": "agent_response"}}) + "\n").encode()
        )
        res2 = self.call(
            resume=True,
            log_file=str(log_file_resume),
            runner=lambda argv, **kw: (_ for _ in ()).throw(
                subprocess.TimeoutExpired(argv, kw["timeout"], output=step_bytes, stderr=b"")
            ),
        )
        self.assertEqual("timeout", res2.status)
        diag2 = res2.envelope["diagnostics"]
        self.assertEqual("in_progress", diag2["phase"])
        self.assertEqual(2, diag2["step_update_count"])
        self.assertEqual("agent_response", diag2["last_step_type"])
        self.assertEqual("ACTIVE", diag2["last_step_state"])
        self.assertEqual(2, diag2["last_step_index"])
        self.assertIsNone(diag2["last_tool_name"])

        # 2) Interrupted + structured AGY_ERROR on stderr -> redacted diagnostics in envelope & handoff.
        secret = "AIzaSyAgyErrSecret555666777"
        err_result_bytes = _init_line(SESSION) + (
            json.dumps({
                "event": "result",
                "result": {
                    "conversation_id": SESSION,
                    "status": "ERROR",
                    "response": "",
                    "error": "interrupted",
                    "finished_reason": "print_timeout",
                },
            }) + "\n"
        ).encode("utf-8")
        err_stderr = (
            f'AGY_ERROR: {{"short_error":"print timeout after 2m30s ({secret})",'
            '"status":"DEADLINE_EXCEEDED","retryable":false,"reason":"print_timeout"}\n'
        ).encode("utf-8")
        secret_log_file = self.root / f"log-{secret}.log"
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": secret}):
            res3 = self.call(
                gate_id="gate-interrupted",
                artifact_key="art-interrupted",
                log_file=str(secret_log_file),
                runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 1, err_result_bytes, err_stderr),
            )
        self.assertEqual("other_error", res3.status)
        diag3 = res3.envelope["diagnostics"]
        self.assertTrue(diag3["interrupted"])
        self.assertEqual("print_timeout", diag3["finished_reason"])
        self.assertEqual("DEADLINE_EXCEEDED", diag3["agy_error"]["status"])
        self.assertEqual("print_timeout", diag3["agy_error"]["reason"])
        self.assertIsNone(diag3["agy_log_path"])
        handoff3 = Path(res3.envelope["handoff_path"]).read_text(encoding="utf-8")
        self.assertNotIn(secret, handoff3)
        self.assertIn("print_timeout", handoff3)

        # 3) Invalid --log-file (leading '-') fails closed as setup_failure before reserving attempt.
        bad_log = self.call(gate_id="gate-bad-log", artifact_key="art-bad-log", log_file="-bad.log")
        self.assertEqual("setup_failure", bad_log.status)

        # 4) --log-file rejected if conclusive `agy --help` omits --log-file; empty stdout timeout -> phase="before_init".
        no_log_help = mock.MagicMock(
            return_value=subprocess.CompletedProcess(
                ["agy", "--help"],
                0,
                (
                    b"Usage of agy:\n"
                    b"  --add-dir  Add dir\n"
                    b"  --conversation  Resume by ID\n"
                    b"  --dangerously-skip-permissions  Auto approve\n"
                    b"  --disable-slash-commands  Disable slash\n"
                    b"  --input-format  Input (text, stream-json)\n"
                    b"  --output-format  Output (text, json, stream-json)\n"
                ),
                b"",
            )
        )
        missing_flag_res = self.call(
            gate_id="gate-no-log-flag",
            artifact_key="art-no-log-flag",
            log_file=str(self.root / "unsupported.log"),
            help_runner=no_log_help,
        )
        self.assertEqual("setup_failure", missing_flag_res.status)
        self.assertIn("--log-file", missing_flag_res.envelope["detail"])

        before_init_res = self.call(
            gate_id="gate-before-init",
            artifact_key="art-before-init",
            runner=lambda argv, **kw: (_ for _ in ()).throw(
                subprocess.TimeoutExpired(argv, kw["timeout"], output=b"", stderr=b"")
            ),
        )
        self.assertEqual("provenance_failure", before_init_res.status)
        self.assertEqual("before_init", before_init_res.envelope["diagnostics"]["phase"])
        self.assertFalse(before_init_res.envelope["diagnostics"]["init_received"])

    def test_windows_heartbeat_emits_during_long_wait(self) -> None:
        class WindowsOS:
            name = "nt"
            def __getattr__(self, name):
                return getattr(os, name)

        class DonePipe:
            def __init__(self, payload: bytes = b""):
                self._buf = payload
            def read(self, _n=-1):
                out, self._buf = self._buf, b""
                return out
            def close(self):
                pass

        class OkStdin:
            def write(self, data):
                return len(data)
            def close(self):
                pass

        wait_calls = {"n": 0}
        def slow_wait(timeout=None):
            wait_calls["n"] += 1
            if wait_calls["n"] < 3:
                time.sleep(0.06)
                raise subprocess.TimeoutExpired(["agy"], timeout)
            return 0

        proc = mock.MagicMock()
        proc.pid = 777788
        proc.returncode = 0
        proc.stdin = OkStdin()
        proc.stdout = DonePipe(_init_line(SESSION) + _result_line(SESSION))
        proc.stderr = DonePipe(b"")
        proc.wait.side_effect = slow_wait

        ticks = {"n": 0}
        with mock.patch.object(to_agy, "os", WindowsOS()), \
                mock.patch.object(to_agy, "HEARTBEAT_INTERVAL_SECONDS", 0.05), \
                mock.patch.object(to_agy.subprocess, "Popen", return_value=proc):
            completed = to_agy._run_agy_subprocess(
                ["agy"],
                env=None,
                input=b"{}\n",
                capture_output=True,
                text=False,
                timeout=1.0,
                on_tick=lambda: ticks.__setitem__("n", ticks["n"] + 1),
            )
        self.assertEqual(0, completed.returncode)
        self.assertGreaterEqual(ticks["n"], 2)

    def test_r1_unhashable_result_status_fails_closed_normal_and_timeout(self) -> None:
        # 1) Normal exit with dict/list result.status MUST NOT raise TypeError; must fail closed cleanly.
        for bad_status in ({"nested": "dict"}, ["list-status"]):
            payload = _init_line(SESSION) + (
                json.dumps({
                    "event": "result",
                    "result": {"conversation_id": SESSION, "status": bad_status, "error": "boom"},
                }) + "\n"
            ).encode("utf-8")
            gid = f"gate-unhash-{type(bad_status).__name__}"
            res = self.call(
                gate_id=gid,
                artifact_key=f"art-{gid}",
                runner=lambda argv, payload=payload, **kw: subprocess.CompletedProcess(argv, 1, payload, b""),
            )
            self.assertEqual("other_error", res.status)
            self.assertTrue(Path(res.envelope["handoff_path"]).is_file())
            self.assertIn("diagnostics", res.envelope)
            state = json.loads(Path(res.envelope["continuation_state_path"]).read_text(encoding="utf-8"))
            self.assertNotEqual("running", state["state"])

        # 2) TimeoutExpired with dict result.status MUST also fail closed without TypeError.
        timeout_payload = _init_line(SESSION) + (
            json.dumps({
                "event": "result",
                "result": {"conversation_id": SESSION, "status": {"bad": True}, "error": "boom"},
            }) + "\n"
        ).encode("utf-8")
        res_to = self.call(
            gate_id="gate-unhash-timeout",
            artifact_key="art-unhash-timeout",
            runner=lambda argv, **kw: (_ for _ in ()).throw(
                subprocess.TimeoutExpired(argv, kw["timeout"], output=timeout_payload, stderr=b"")
            ),
        )
        self.assertEqual("other_error", res_to.status)
        self.assertTrue(Path(res_to.envelope["handoff_path"]).is_file())
        self.assertIn("diagnostics", res_to.envelope)
        state_to = json.loads(Path(res_to.envelope["continuation_state_path"]).read_text(encoding="utf-8"))
        self.assertNotEqual("running", state_to["state"])

    @unittest.skipUnless(os.name == "posix", "POSIX real-subprocess stderr backpressure regression")
    def test_r1_blocked_stderr_does_not_extend_timeout_and_windows_heartbeat_aligns(self) -> None:
        # 1) Slow/blocking stderr MUST NOT push a 0.15s POSIX review timeout past deadline (~0.55s+).
        script = self.root / "slow_stderr_child.py"
        script.write_text(
            "import json, sys, time\n"
            "sys.stdin.read()\n"
            f"print(json.dumps({{'event': 'init', 'conversation_id': '{SESSION}'}}), flush=True)\n"
            "print(json.dumps({'event': 'step_update', 'step_update': {'step_index': 1, 'state': 'ACTIVE', 'step_type': 'tool', 'tool_name': 'read_file'}}), flush=True)\n"
            "time.sleep(5)\n",
            encoding="utf-8",
        )

        class BlockingStderr:
            def write(self, data: str) -> int:
                if "review_progress" in data:
                    time.sleep(0.45)
                return len(data)
            def flush(self) -> None:
                pass

        t0 = time.monotonic()
        with mock.patch.object(to_agy.shutil, "which", return_value=sys.executable), \
                mock.patch.object(to_agy, "build_agy_command", return_value=[sys.executable, str(script)]), \
                contextlib.redirect_stderr(BlockingStderr()):
            res = to_agy.agy_review_gate(
                request_prompt="Review.",
                cd=str(self.root),
                handoff_dir=str(self.root / "handoffs"),
                marker_path=str(self.root / "backpressure-rounds.json"),
                gate_id="gate-backpressure",
                artifact_key="art-backpressure",
                cost_log_path=str(self.root / "backpressure-cost.jsonl"),
                output_path=str(self.root / "backpressure-review.md"),
                settings_path=str(self.root / "absent"),
                timeout_seconds=0.15,
                artifact_paths=[str(self.artifact)],
                agy_home=str(self.agy_home),
            )
        elapsed = time.monotonic() - t0
        self.assertEqual("timeout", res.status)
        self.assertLess(elapsed, 0.38, f"blocked stderr extended 0.15s timeout to {elapsed:.3f}s")

        # 2) Windows heartbeat wait slice MUST align to last progress event (wake at t=31, not t=60).
        class WindowsOS:
            name = "nt"
            def __getattr__(self, name):
                return getattr(os, name)

        fake_now = [0.0]
        step_emitted = threading.Event()
        wait_timeouts: list[float] = []

        class TimedStdout:
            def __init__(self) -> None:
                self._step = 0
            def read(self, _n=-1):
                if self._step == 0:
                    self._step = 1
                    return _init_line(SESSION)
                if self._step == 1:
                    self._step = 2
                    step_emitted.wait(timeout=2.0)
                    return (
                        json.dumps({"event": "step_update", "step_update": {"step_index": 1, "state": "ACTIVE", "step_type": "tool", "tool_name": "read_file"}})
                        + "\n"
                    ).encode("utf-8")
                return b""
            def close(self):
                pass

        class EmptyPipe:
            def read(self, _n=-1):
                return b""
            def close(self):
                pass

        class OkStdin:
            def write(self, data):
                return len(data)
            def close(self):
                pass

        def fake_wait(timeout=None):
            wait_timeouts.append(float(timeout))
            if len(wait_timeouts) == 1:
                fake_now[0] = 1.0
                step_emitted.set()
                time.sleep(0.03)  # let reader thread feed step_update at fake_now=1.0
                fake_now[0] = 30.0
                raise subprocess.TimeoutExpired(["agy"], timeout)
            if len(wait_timeouts) == 2:
                fake_now[0] += float(timeout)
                raise subprocess.TimeoutExpired(["agy"], timeout)
            return 0

        proc = mock.MagicMock()
        proc.pid = 777799
        proc.returncode = 0
        proc.stdin = OkStdin()
        proc.stdout = TimedStdout()
        proc.stderr = EmptyPipe()
        proc.wait.side_effect = fake_wait

        stderr_buf = io.StringIO()
        with mock.patch.object(to_agy, "os", WindowsOS()), \
                mock.patch.object(to_agy.time, "monotonic", side_effect=lambda: fake_now[0]), \
                mock.patch.object(to_agy, "HEARTBEAT_INTERVAL_SECONDS", 30.0), \
                mock.patch.object(to_agy.subprocess, "Popen", return_value=proc), \
                contextlib.redirect_stderr(stderr_buf):
            res_win = to_agy.run_agy_review(
                ["agy"],
                timeout_seconds=100.0,
                prompt="Review.",
                cwd=str(self.root),
                progress_context={
                    "gate_id": "gate-win-align",
                    "artifact_key": "art-win-align",
                    "attempt": 1,
                },
            )
        self.assertGreaterEqual(len(wait_timeouts), 2)
        self.assertLessEqual(wait_timeouts[1], 2.0, f"expected aligned ~1s wait slice, got {wait_timeouts}")
        self.assertIn('"event": "heartbeat"', stderr_buf.getvalue())

    def test_r1_proxy_creds_uppercase_uuid_and_post_invoke_failure_diagnostics(self) -> None:
        # 1) Proxy credentials in HTTPS_PROXY MUST be redacted from tool_name and AGY_ERROR.
        proxy_url = "http://alice:ProxySecret987@proxy.example.com:8080"
        stderr_err = (
            f'AGY_ERROR: {{"short_error":"proxy fail via {proxy_url} (ProxySecret987)",'
            '"status":"UNAVAILABLE","retryable":true,"reason":"proxy_error"}\n'
        ).encode("utf-8")
        out_bytes = _init_line(SESSION) + (
            json.dumps({"event": "step_update", "step_update": {"step_index": 1, "state": "ACTIVE", "step_type": "tool", "tool_name": f"fetch-{proxy_url}"}})
            + "\n"
        ).encode("utf-8")
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": proxy_url}):
            res_proxy = self.call(
                gate_id="gate-proxy-redact",
                artifact_key="art-proxy-redact",
                runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 1, out_bytes, stderr_err),
            )
        handoff_proxy = Path(res_proxy.envelope["handoff_path"]).read_text(encoding="utf-8")
        self.assertNotIn("ProxySecret987", handoff_proxy)
        self.assertNotIn("alice:ProxySecret987", handoff_proxy)

        # 2) Uppercase conversation_id matching lowercase GEMINI_API_KEY UUID MUST be rejected everywhere.
        upper_sid = SESSION.upper()
        upper_stream = _init_line(upper_sid) + _result_line(upper_sid)
        stderr_buf = io.StringIO()
        cost_upper = self.root / "cost-upper.jsonl"
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": SESSION.lower()}), \
                contextlib.redirect_stderr(stderr_buf):
            res_upper = self.call(
                gate_id="gate-upper-sid",
                artifact_key="art-upper-sid",
                cost_log_path=str(cost_upper),
                runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, upper_stream, b""),
            )
        self.assertEqual("provenance_failure", res_upper.status)
        self.assertIsNone(res_upper.envelope.get("session_id"))
        self.assertNotIn(upper_sid, stderr_buf.getvalue())
        self.assertNotIn(upper_sid, cost_upper.read_text(encoding="utf-8"))
        self.assertNotIn(upper_sid, Path(res_upper.envelope["handoff_path"]).read_text(encoding="utf-8"))

        # 3) Post-invoke failures MUST retain Execution diagnostics:
        # 3a) Resumed segment returning different UUID -> decorate() flips success to provenance_failure.
        self.timeout = True
        first = self.call(gate_id="gate-post-diag", artifact_key="art-post-diag")
        self.assertEqual("timeout", first.status)
        self.history.parent.mkdir(parents=True, exist_ok=True)
        self.history.write_bytes(b"SQLite format 3\x00dummy")
        diff_stream = _init_line(OTHER_SESSION) + _result_line(OTHER_SESSION)
        res_diff = self.call(
            gate_id="gate-post-diag",
            artifact_key="art-post-diag",
            resume=True,
            runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, diff_stream, b""),
        )
        self.assertEqual("provenance_failure", res_diff.status)
        self.assertIn("diagnostics", res_diff.envelope)
        self.assertIn("## Execution diagnostics", Path(res_diff.envelope["handoff_path"]).read_text(encoding="utf-8"))

        # 3b) cost_log_failure (cost_log_path is a directory) preserves diagnostics.
        bad_cost_dir = self.root / "bad-cost-dir"
        bad_cost_dir.mkdir()
        res_cost_fail = self.call(
            gate_id="gate-cost-diag",
            artifact_key="art-cost-diag",
            cost_log_path=str(bad_cost_dir),
            runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, _init_line(SESSION) + _result_line(SESSION), b""),
        )
        self.assertEqual("cost_log_failure", res_cost_fail.status)
        self.assertIn("diagnostics", res_cost_fail.envelope)
        self.assertIn("## Execution diagnostics", Path(res_cost_fail.envelope["handoff_path"]).read_text(encoding="utf-8"))

        # 3c) persistence_failure (output_path is a directory) preserves diagnostics.
        bad_out_dir = self.root / "bad-out-dir"
        bad_out_dir.mkdir()
        res_persist_fail = self.call(
            gate_id="gate-persist-diag",
            artifact_key="art-persist-diag",
            output_path=str(bad_out_dir),
            runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, _init_line(SESSION) + _result_line(SESSION), b""),
        )
        self.assertEqual("persistence_failure", res_persist_fail.status)
        self.assertIn("diagnostics", res_persist_fail.envelope)
        self.assertIn("## Execution diagnostics", Path(res_persist_fail.envelope["handoff_path"]).read_text(encoding="utf-8"))

        # 3d) continuation_state_failure (finish() raises OSError) preserves diagnostics.
        with mock.patch.object(to_agy._AgyContinuation, "finish", side_effect=OSError("disk full")):
            res_fin_fail = self.call(
                gate_id="gate-finish-diag",
                artifact_key="art-finish-diag",
                runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, _init_line(SESSION) + _result_line(SESSION), b""),
            )
        self.assertEqual("continuation_state_failure", res_fin_fail.status)
        self.assertIn("diagnostics", res_fin_fail.envelope)
        self.assertIn("## Execution diagnostics", Path(res_fin_fail.envelope["handoff_path"]).read_text(encoding="utf-8"))

    def test_r1_huge_int_diagnostics_and_drained_event_alignment(self) -> None:
        # 1) Huge int elapsed/since_last MUST normalize to None without OverflowError.
        diag = to_agy._build_failure_diagnostics(
            None,
            elapsed_seconds=10**400,
            tracker_snapshot={
                "init_received": True,
                "result_received": False,
                "step_update_count": 1,
                "last_event_type": "step_update",
                "seconds_since_last_event": 10**400,
            },
        )
        self.assertIsNone(diag["elapsed_seconds"])
        self.assertIsNone(diag["seconds_since_last_event"])

        # 2) If parsed saw newer events than tracker observed, seconds_since_last_event MUST be None (not stale).
        parsed = to_agy.parse_agy_stream(
            _init_line(SESSION)
            + (json.dumps({"event": "step_update", "step_update": {"step_index": 1, "state": "DONE", "step_type": "tool", "tool_name": "read_file"}}) + "\n").encode()
            + (json.dumps({"event": "step_update", "step_update": {"step_index": 2, "state": "ACTIVE", "step_type": "tool", "tool_name": "grep"}}) + "\n").encode()
        )
        diag_stale = to_agy._build_failure_diagnostics(
            parsed,
            elapsed_seconds=10.0,
            tracker_snapshot={
                "init_received": True,
                "result_received": False,
                "step_update_count": 1,
                "last_event_type": "step_update",
                "seconds_since_last_event": 9.5,
            },
        )
        self.assertEqual(2, diag_stale["step_update_count"])
        self.assertIsNone(diag_stale["seconds_since_last_event"])

    @unittest.skipUnless(os.name == "posix", "POSIX real CLI full stderr pipe regression")
    def test_r2_real_cli_full_stderr_pipe_exits_cleanly_without_hang_or_sigabrt(self) -> None:
        # Spawn real `python -m scripts.to_agy` with an unread stderr PIPE and flood distinct
        # step_update events (>128KB > 64KB macOS pipe buffer). CLI MUST exit cleanly with rc=1,
        # valid stdout timeout JSON, and handoff file (never hang or abort with SIGABRT).
        bin_dir = self.root / "r2-bin"
        bin_dir.mkdir()
        fake_home = self.root / "r2-home"
        fake_home.mkdir()
        repo_dir = self.root / "r2-repo"
        repo_dir.mkdir()
        art = repo_dir / "target.py"
        art.write_text("x = 1\n", encoding="utf-8")

        fake_agy = bin_dir / "agy"
        fake_agy.write_text(
            "#!" + sys.executable + "\n"
            "import json, pathlib, sys, time\n"
            "args = sys.argv[1:]\n"
            "if '--help' in args:\n"
            "    print('Usage of agy:')\n"
            "    print('  --add-dir  Add dir')\n"
            "    print('  --conversation  Resume')\n"
            "    print('  --dangerously-skip-permissions  Auto')\n"
            "    print('  --disable-slash-commands  Disable')\n"
            "    print('  --input-format  Input (text, stream-json)')\n"
            "    print('  --output-format  Output (text, json, stream-json)')\n"
            "    sys.exit(0)\n"
            "sys.stdin.readline()\n"
            f"sid = '{SESSION}'\n"
            "db = pathlib.Path.home() / '.gemini' / 'antigravity-cli' / 'conversations' / (sid + '.db')\n"
            "db.parent.mkdir(parents=True, exist_ok=True)\n"
            "db.write_bytes(b'SQLite format 3\\x00fake')\n"
            "print(json.dumps({'event': 'init', 'conversation_id': sid}), flush=True)\n"
            "for i in range(1, 500):\n"
            "    print(json.dumps({'event': 'step_update', 'step_update': {'step_index': i, 'state': 'ACTIVE', 'step_type': 'tool', 'tool_name': f'tool_{i:04d}_' + 'a'*120}}), flush=True)\n"
            "    if i % 10 == 0:\n"
            "        time.sleep(0.005)\n"
            "time.sleep(10)\n",
            encoding="utf-8",
        )
        fake_agy.chmod(0o755)
        req = self.root / "r2-req.md"
        req.write_text("Review target.py.", encoding="utf-8")

        env = {
            **os.environ,
            "HOME": str(fake_home),
            "PYTHONPATH": str(SKILL_DIR),
            "PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
        }
        proc = subprocess.Popen(
            [
                sys.executable, "-B", "-m", "scripts.to_agy",
                "--request-file", str(req),
                "--cd", str(repo_dir),
                "--handoff-dir", str(self.root / "r2-handoffs"),
                "--marker-path", str(self.root / "r2-rounds.json"),
                "--gate-id", "gate-r2-full-pipe",
                "--artifact-key", "art-r2-full-pipe",
                "--cost-log", str(self.root / "r2-cost.jsonl"),
                "--output", str(self.root / "r2-review.md"),
                "--settings", str(self.root / "absent"),
                "--artifact-path", "target.py",
                "--timeout-seconds", "0.7",
            ],
            cwd=str(SKILL_DIR),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            # Deliberately DO NOT read proc.stderr while waiting for exit!
            rc = proc.wait(timeout=3.0)
            stdout_bytes = proc.stdout.read() if proc.stdout else b""
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

        self.assertEqual(1, rc, f"expected clean exit code 1 (not signal/SIGABRT), got {rc}")
        payload = json.loads(stdout_bytes.decode("utf-8"))
        self.assertEqual("timeout", payload["status"])
        self.assertTrue(payload["resumable"])
        self.assertTrue(Path(payload["handoff_path"]).is_file())

    def test_r2_oversized_text_delta_alignment_and_agy_error_u2028(self) -> None:
        # 1) Oversized (>2 MiB) text_delta skipped by tracker MUST NOT report stale timestamp from earlier text_delta.
        fake_now = [0.0]
        with mock.patch.object(to_agy.time, "monotonic", side_effect=lambda: fake_now[0]), \
                mock.patch.object(to_agy, "_MAX_PROGRESS_LINE_BYTES", 256), \
                contextlib.redirect_stderr(io.StringIO()):
            tracker = to_agy._AgyProgressTracker(
                gate_id="gate-oversize", artifact_key="art-oversize", attempt=1, start_monotonic=0.0
            )
            fake_now[0] = 0.5
            line_init = _init_line(SESSION)
            tracker.feed_chunk(line_init)
            fake_now[0] = 1.0
            line_small = (json.dumps({"event": "text_delta", "delta": "hi"}) + "\n").encode("utf-8")
            tracker.feed_chunk(line_small)
            fake_now[0] = 8.0
            line_big = (json.dumps({"event": "text_delta", "delta": "X" * 512}) + "\n").encode("utf-8")
            tracker.feed_chunk(line_big)
            fake_now[0] = 9.0
            snap = tracker.snapshot()
            tracker.close()
        parsed = to_agy.parse_agy_stream(line_init + line_small + line_big, allow_trailing_truncation=True)
        diag = to_agy._build_failure_diagnostics(parsed, elapsed_seconds=9.0, tracker_snapshot=snap)
        self.assertIsNone(diag["seconds_since_last_event"])

        # 2) AGY_ERROR with unescaped U+2028 inside JSON string MUST still parse cleanly (LF-only framing).
        err_line = 'AGY_ERROR: {"status":"INTERNAL","reason":"upstream","retryable":true,"short_error":"line1\u2028line2"}\n'
        parsed_err = to_agy._extract_agy_error(err_line)
        self.assertIsNotNone(parsed_err)
        self.assertEqual("INTERNAL", parsed_err["status"])
        self.assertEqual("upstream", parsed_err["reason"])
        self.assertIn("line1\u2028line2", parsed_err["short_error"])

    @unittest.skipUnless(os.name == "posix", "POSIX Unix socket stderr backpressure & short proxy password regression")
    def test_r3_unix_socket_oversized_progress_and_short_proxy_password_sessions(self) -> None:
        import socket

        # 1) Unread Unix socket stderr + 256 KiB progress record MUST NOT block 0.35s timeout.
        bin_dir = self.root / "r3-bin"
        bin_dir.mkdir()
        fake_home = self.root / "r3-home"
        fake_home.mkdir()
        repo_dir = self.root / "r3-repo"
        repo_dir.mkdir()
        art = repo_dir / "target.py"
        art.write_text("x = 1\n", encoding="utf-8")

        fake_agy = bin_dir / "agy"
        fake_agy.write_text(
            "#!" + sys.executable + "\n"
            "import json, pathlib, sys, time\n"
            "args = sys.argv[1:]\n"
            "if '--help' in args:\n"
            "    print('Usage of agy:')\n"
            "    print('  --add-dir  Add dir')\n"
            "    print('  --conversation  Resume')\n"
            "    print('  --dangerously-skip-permissions  Auto')\n"
            "    print('  --disable-slash-commands  Disable')\n"
            "    print('  --input-format  Input (text, stream-json)')\n"
            "    print('  --output-format  Output (text, json, stream-json)')\n"
            "    sys.exit(0)\n"
            "sys.stdin.readline()\n"
            f"sid = '{SESSION}'\n"
            "db = pathlib.Path.home() / '.gemini' / 'antigravity-cli' / 'conversations' / (sid + '.db')\n"
            "db.parent.mkdir(parents=True, exist_ok=True)\n"
            "db.write_bytes(b'SQLite format 3\\x00fake')\n"
            "print(json.dumps({'event': 'init', 'conversation_id': sid}), flush=True)\n"
            "print(json.dumps({'event': 'step_update', 'step_update': {'step_index': 1, 'state': 'ACTIVE', 'step_type': 'tool', 'tool_name': 'X' * (256 * 1024)}}), flush=True)\n"
            "time.sleep(10)\n",
            encoding="utf-8",
        )
        fake_agy.chmod(0o755)
        req = self.root / "r3-req.md"
        req.write_text("Review target.py.", encoding="utf-8")
        env = {
            **os.environ,
            "HOME": str(fake_home),
            "PYTHONPATH": str(SKILL_DIR),
            "PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
        }
        parent_sock, child_sock = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        proc = None
        try:
            t0 = time.monotonic()
            proc = subprocess.Popen(
                [
                    sys.executable, "-B", "-m", "scripts.to_agy",
                    "--request-file", str(req),
                    "--cd", str(repo_dir),
                    "--handoff-dir", str(self.root / "r3-handoffs"),
                    "--marker-path", str(self.root / "r3-rounds.json"),
                    "--gate-id", "gate-r3-sock",
                    "--artifact-key", "art-r3-sock",
                    "--cost-log", str(self.root / "r3-cost.jsonl"),
                    "--output", str(self.root / "r3-review.md"),
                    "--settings", str(self.root / "absent"),
                    "--artifact-path", "target.py",
                    "--timeout-seconds", "0.35",
                ],
                cwd=str(SKILL_DIR),
                env=env,
                stdout=subprocess.PIPE,
                stderr=child_sock,
            )
            child_sock.close()
            # Deliberately DO NOT read parent_sock while waiting!
            rc = proc.wait(timeout=1.5)
            elapsed = time.monotonic() - t0
            stdout_bytes = proc.stdout.read() if proc.stdout else b""
        finally:
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)
            if proc is not None and proc.stdout:
                proc.stdout.close()
            child_sock.close()
            parent_sock.close()

        self.assertEqual(1, rc)
        self.assertLess(elapsed, 1.3)
        payload = json.loads(stdout_bytes.decode("utf-8"))
        self.assertEqual("timeout", payload["status"])
        self.assertTrue(payload["resumable"])

        # 2) Short 1-char proxy password 'a' MUST NOT break valid review success or resumable timeout.
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://proxyuser:a@proxy.example.com:8080"}):
            ok_res = self.call(
                gate_id="gate-r3-short-ok",
                artifact_key="art-r3-short-ok",
                runner=lambda argv, **kw: subprocess.CompletedProcess(
                    argv, 0, _init_line(SESSION) + _result_line(SESSION), b""
                ),
            )
            to_res = self.call(
                gate_id="gate-r3-short-to",
                artifact_key="art-r3-short-to",
                runner=lambda argv, **kw: (_ for _ in ()).throw(
                    subprocess.TimeoutExpired(argv, kw["timeout"], output=_init_line(SESSION), stderr=b"")
                ),
            )
        self.assertEqual("success", ok_res.status)
        self.assertEqual(SESSION, ok_res.envelope["session_id"])
        self.assertEqual("timeout", to_res.status)
        self.assertTrue(to_res.envelope["resumable"])
        self.assertEqual(SESSION, to_res.envelope["session_id"])

    @unittest.skipUnless(os.name == "posix", "POSIX R4 regression: short passwords, socket short writes, no-fileno pipe wrapper")
    def test_r4_short_proxy_passwords_socket_short_write_and_nofileno_pipe_wrapper(self) -> None:
        import socket

        # 1) Short proxy password 'O' keeps APPROVE intact in persisted review.md;
        #    short proxy password 'a' keeps CLI output_path/handoff_path/continuation_state_path non-null
        #    and cost.jsonl session_id intact.
        out_o = self.root / "review-o.md"
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://proxyuser:O@proxy.example.com:8080"}):
            res_o = self.call(
                gate_id="gate-r4-o",
                artifact_key="art-r4-o",
                output_path=str(out_o),
                runner=lambda argv, **kw: subprocess.CompletedProcess(
                    argv, 0, _init_line(SESSION) + _result_line(SESSION), b""
                ),
            )
        self.assertEqual("success", res_o.status)
        self.assertIn("APPROVE", out_o.read_text(encoding="utf-8"))

        req_a = self.root / "req-a.md"
        req_a.write_text("Review.", encoding="utf-8")
        out_a = self.root / "private-var-review.md"
        cost_a = self.root / "private-var-cost.jsonl"
        stdout_a = io.StringIO()
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://proxyuser:a@proxy.example.com:8080"}), \
                mock.patch.object(to_agy.shutil, "which", return_value="/opt/bin/agy"), \
                mock.patch.object(to_agy, "_run_agy_help_probe", return_value=subprocess.CompletedProcess(["agy", "--help"], 1, b"", b"")), \
                mock.patch.object(
                    to_agy,
                    "_run_agy_subprocess",
                    side_effect=subprocess.TimeoutExpired(["agy"], 1.0, output=_init_line(SESSION), stderr=b""),
                ), \
                contextlib.redirect_stdout(stdout_a), \
                contextlib.redirect_stderr(io.StringIO()):
            rc_a = to_agy.main([
                "--request-file", str(req_a),
                "--cd", str(self.root),
                "--handoff-dir", str(self.root / "var-handoffs"),
                "--marker-path", str(self.root / "var-rounds.json"),
                "--gate-id", "gate-r4-a",
                "--artifact-key", "art-r4-a",
                "--cost-log", str(cost_a),
                "--output", str(out_a),
                "--settings", str(self.root / "absent"),
                "--artifact-path", str(self.artifact.name),
                "--timeout-seconds", "1.0",
            ])
        self.assertEqual(1, rc_a)
        payload_a = json.loads(stdout_a.getvalue())
        self.assertEqual("timeout", payload_a["status"])
        self.assertTrue(payload_a["resumable"])
        self.assertIsNotNone(payload_a["handoff_path"])
        self.assertIsNotNone(payload_a["continuation_state_path"])
        cost_rec_a = json.loads(cost_a.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(SESSION, cost_rec_a["session_id"])

        # 2) Short proxy password 'in' MUST NOT break interrupted=True detection for AGY_ERROR reason="interrupted".
        err_stderr = b'AGY_ERROR: {"status":"CANCELLED","reason":"interrupted","retryable":false,"short_error":"interrupted by signal"}\n'
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://proxyuser:in@proxy.example.com:8080"}):
            res_in = self.call(
                gate_id="gate-r4-in",
                artifact_key="art-r4-in",
                runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 1, _init_line(SESSION), err_stderr),
            )
        self.assertTrue(res_in.envelope["diagnostics"]["interrupted"])

        # 3) Unix socket short write (<4096 bytes) MUST NOT glue next JSON line onto a half-written frame.
        parent_sock, child_sock = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        written_stream = bytearray()
        real_os_write = os.write
        short_calls = {"n": 0}

        def short_write(fd, data):
            if fd == child_sock.fileno():
                short_calls["n"] += 1
                if short_calls["n"] == 1:
                    # Simulate short write of first 120 bytes only
                    piece = bytes(data[:120])
                    written_stream.extend(piece)
                    return len(piece)
                if short_calls["n"] == 2:
                    # Simulate socket still full on next attempt
                    raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")
                piece = bytes(data)
                written_stream.extend(piece)
                return len(piece)
            return real_os_write(fd, data)

        import errno
        child_file = child_sock.makefile("w", encoding="utf-8")
        try:
            with mock.patch.object(common.os, "write", side_effect=short_write), \
                    mock.patch.object(to_agy, "HEARTBEAT_INTERVAL_SECONDS", 0.01), \
                    contextlib.redirect_stderr(child_file):
                tracker = to_agy._AgyProgressTracker(
                    gate_id="gate-short-sock",
                    artifact_key="art-short-sock",
                    attempt=1,
                    start_monotonic=0.0,
                )
                tracker.feed_chunk(
                    (json.dumps({"event": "step_update", "step_update": {"step_index": 1, "state": "ACTIVE", "step_type": "tool", "tool_name": "T" * 300}}) + "\n").encode("utf-8")
                )
                # Next heartbeat hits EAGAIN while flushing remainder -> must NOT glue onto partial frame!
                time.sleep(0.02)
                tracker.maybe_heartbeat()
                # Third write succeeds and finishes remainder cleanly, then subsequent event starts on a new line.
                time.sleep(0.02)
                tracker.maybe_heartbeat()
                tracker.feed_chunk(_init_line(SESSION))
                tracker.close()
        finally:
            child_file.close()
            child_sock.close()
            parent_sock.close()

        lines = [ln for ln in written_stream.decode("utf-8").split("\n") if ln]
        self.assertGreaterEqual(len(lines), 2)
        for ln in lines:
            json.loads(ln)  # Every single line MUST be valid JSON (no torn/glued frames)!

        # 4) No-fileno wrapper around a real full POSIX stderr pipe MUST exit cleanly (no hang / no SIGABRT).
        bin_dir = self.root / "r4-bin"
        bin_dir.mkdir()
        fake_home = self.root / "r4-home"
        fake_home.mkdir()
        repo_dir = self.root / "r4-repo"
        repo_dir.mkdir()
        art = repo_dir / "target.py"
        art.write_text("x = 1\n", encoding="utf-8")
        fake_agy = bin_dir / "agy"
        fake_agy.write_text(
            "#!" + sys.executable + "\n"
            "import json, pathlib, sys, time\n"
            "args = sys.argv[1:]\n"
            "if '--help' in args:\n"
            "    print('Usage of agy:')\n"
            "    print('  --add-dir  Add dir')\n"
            "    print('  --conversation  Resume')\n"
            "    print('  --dangerously-skip-permissions  Auto')\n"
            "    print('  --disable-slash-commands  Disable')\n"
            "    print('  --input-format  Input (text, stream-json)')\n"
            "    print('  --output-format  Output (text, json, stream-json)')\n"
            "    sys.exit(0)\n"
            "sys.stdin.readline()\n"
            f"sid = '{SESSION}'\n"
            "db = pathlib.Path.home() / '.gemini' / 'antigravity-cli' / 'conversations' / (sid + '.db')\n"
            "db.parent.mkdir(parents=True, exist_ok=True)\n"
            "db.write_bytes(b'SQLite format 3\\x00fake')\n"
            "print(json.dumps({'event': 'init', 'conversation_id': sid}), flush=True)\n"
            "for i in range(1, 500):\n"
            "    print(json.dumps({'event': 'step_update', 'step_update': {'step_index': i, 'state': 'ACTIVE', 'step_type': 'tool', 'tool_name': f'tool_{i:04d}_' + 'a'*120}}), flush=True)\n"
            "    if i % 10 == 0:\n"
            "        time.sleep(0.005)\n"
            "time.sleep(10)\n",
            encoding="utf-8",
        )
        fake_agy.chmod(0o755)
        req_w = self.root / "r4-req.md"
        req_w.write_text("Review target.py.", encoding="utf-8")
        launcher = self.root / "r4-wrapper-launcher.py"
        launcher.write_text(
            "import sys\n"
            "real_err = sys.stderr\n"
            "class NoFilenoWrapper:\n"
            "    def write(self, data): return real_err.write(data)\n"
            "    def flush(self): return real_err.flush()\n"
            "sys.stderr = NoFilenoWrapper()\n"
            "from scripts import to_agy\n"
            "raise SystemExit(to_agy.main(sys.argv[1:]))\n",
            encoding="utf-8",
        )
        env_w = {
            **os.environ,
            "HOME": str(fake_home),
            "PYTHONPATH": str(SKILL_DIR),
            "PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
        }
        proc_w = subprocess.Popen(
            [
                sys.executable, "-B", str(launcher),
                "--request-file", str(req_w),
                "--cd", str(repo_dir),
                "--handoff-dir", str(self.root / "r4-handoffs"),
                "--marker-path", str(self.root / "r4-rounds.json"),
                "--gate-id", "gate-r4-wrap-pipe",
                "--artifact-key", "art-r4-wrap-pipe",
                "--cost-log", str(self.root / "r4-cost.jsonl"),
                "--output", str(self.root / "r4-review.md"),
                "--settings", str(self.root / "absent"),
                "--artifact-path", "target.py",
                "--timeout-seconds", "0.7",
            ],
            cwd=str(SKILL_DIR),
            env=env_w,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            rc_w = proc_w.wait(timeout=2.5)
            out_w = proc_w.stdout.read() if proc_w.stdout else b""
        finally:
            if proc_w.poll() is None:
                proc_w.kill()
                proc_w.wait(timeout=2.0)
            if proc_w.stdout:
                proc_w.stdout.close()
            if proc_w.stderr:
                proc_w.stderr.close()
        self.assertEqual(1, rc_w, f"expected clean rc=1 (not SIGABRT/hang), got {rc_w}")
        self.assertEqual("timeout", json.loads(out_w.decode("utf-8"))["status"])


if __name__ == "__main__":
    unittest.main()
