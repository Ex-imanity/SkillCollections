"""Opt-in peer edits in a real, isolated Git worktree."""

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "skills" / "cross-agent-review"))
from scripts import to_agy, to_claude, to_codex, to_grok
from scripts.review_fix import ReviewFix


class ReviewFixTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.primary = self.root / "primary"
        self.primary.mkdir()
        self.peer = self.root / "peer"
        self.git("init", "-q")
        (self.primary / "artifact.md").write_text("original\n")
        (self.primary / "other.md").write_text("other\n")
        self.git("add", ".")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "-c", "commit.gpgsign=false", "commit", "-qm", "fixture")
        self.git("worktree", "add", "-qd", str(self.peer), "HEAD")
        self.request = self.root / "request.md"
        self.request.write_text("Review artifact.md and fix proven findings.\n")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.primary), *args], check=True, capture_output=True)

    def arguments(self, *, cd=None, paths=("artifact.md",)):
        args = [
            "--request-file", str(self.request), "--cd", str(cd or self.peer),
            "--gate-id", "gate", "--artifact-key", "artifact", "--handoff-dir", str(self.root / "handoff"),
            "--marker-path", str(self.root / "rounds.json"), "--cost-log", str(self.root / "cost.jsonl"),
            "--output", str(self.root / "review.md"), "--settings", str(self.root / "absent"),
            "--artifact-path", "artifact.md", "--mode", "review-and-fix",
        ]
        for path in paths:
            args.extend(["--write-path", path])
        return args

    def run_codex(self, path=None, *, timeout=False, cd=None, paths=("artifact.md",), resume=False):
        def runner(argv, **kwargs):
            history = self.root / "codex-home" / "sessions"
            history.mkdir(parents=True, exist_ok=True)
            (history / "rollout-fixture-a2e62970-a22a-4c7e-9f88-35624d0d5a84.jsonl").write_text("{}\n")
            self.assertIn("review-and-fix", kwargs["input"])
            self.assertIn("artifact.md", kwargs["input"])
            if path:
                (self.peer / path).write_text("fixed\n")
            receipt = '{"type":"thread.started","thread_id":"a2e62970-a22a-4c7e-9f88-35624d0d5a84"}\n'
            if timeout:
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"], output=receipt)
            Path(argv[argv.index("--output-last-message") + 1]).write_text("APPROVE\nVerified.\n")
            receipt += '{"type":"turn.completed","usage":{"input_tokens":2,"output_tokens":3}}\n'
            return subprocess.CompletedProcess(argv, 0, receipt, "")

        real_gate = to_codex.codex_review_gate

        def gate(**kwargs):
            return real_gate(**{**kwargs, "runner": runner, "session_help_runner": None})

        stdout = io.StringIO()
        with mock.patch.object(to_codex, "codex_available", return_value=True), \
                mock.patch.object(to_codex, "codex_review_gate", side_effect=gate), \
                mock.patch.dict(os.environ, CODEX_HOME=str(self.root / "codex-home")), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()):
            args = self.arguments(cd=cd, paths=paths)
            if resume:
                args.append("--resume")
            code = to_codex.main(args)
        return code, json.loads(stdout.getvalue())

    def test_four_clis_accept_the_same_mode_and_write_scope(self):
        for adapter in (to_agy, to_claude, to_codex, to_grok):
            with self.subTest(adapter=adapter.__name__):
                args = self.arguments()
                if adapter is to_claude:
                    args.extend(["--max-budget-usd", "1"])
                parsed = adapter._build_parser().parse_args(args)
                self.assertEqual("review-and-fix", parsed.mode)
                self.assertEqual(["artifact.md"], parsed.write_path)

    @unittest.skipIf(os.name == "nt", "POSIX executable fixture")
    def test_all_four_clis_can_return_real_fixture_edits(self):
        folder = self.root / "bin"
        folder.mkdir()
        script = """import json, os, pathlib, sys
args = sys.argv[1:]
name = pathlib.Path(sys.argv[0]).name
if '--help' in args:
    sys.exit(0)
assert 'GIT_WORK_TREE' not in os.environ
def flag(key):
    return args[args.index(key) + 1]
def event(**data):
    print(json.dumps(data), flush=True)
sid = 'a2e62970-a22a-4c7e-9f88-35624d0d5a84'
usage = dict(input_tokens=2, output_tokens=3)
verdict = 'APPROVE'
if name == 'agy':
    target = pathlib.Path.cwd()
    prompt = json.loads(sys.stdin.readline())['message']['content']
elif name == 'grok':
    target = pathlib.Path(flag('--cwd'))
    prompt = pathlib.Path(flag('--prompt-file')).read_text()
elif name == 'codex':
    target = pathlib.Path(flag('-C'))
    prompt = sys.stdin.read()
else:
    target = pathlib.Path.cwd()
    prompt = sys.stdin.read()
assert 'review-and-fix' in prompt and '"artifact.md"' in prompt
(target / 'artifact.md').write_text('fixed by ' + name)
if name == 'agy':
    event(event='init', conversation_id=sid)
    event(event='result', result=dict(conversation_id=sid, status='SUCCESS', response=verdict, usage=usage))
elif name == 'grok':
    sid = next(arg.split('=', 1)[1] for arg in args if arg.startswith('--session-id='))
    event(type='text', data=verdict)
    event(type='end', sessionId=sid, stopReason='end_turn', usage=usage)
elif name == 'codex':
    pathlib.Path(flag('--output-last-message')).write_text(verdict)
    event(type='thread.started', thread_id=sid)
    event(type='turn.completed', usage=usage)
else:
    sid = next(arg.split('=', 1)[1] for arg in args if arg.startswith('--session-id='))
    event(type='system', subtype='init', session_id=sid)
    event(type='result', subtype='success', is_error=False, result=verdict, session_id=sid, total_cost_usd=0.01)
"""
        env = dict(os.environ, PATH=str(folder) + os.pathsep + os.environ["PATH"],
                   GIT_WORK_TREE=str(self.primary))
        skill = Path(__file__).resolve().parents[2] / "skills" / "cross-agent-review"
        for reviewer in ("agy", "claude", "codex", "grok"):
            with self.subTest(reviewer=reviewer):
                executable = folder / reviewer
                executable.write_text("#!" + sys.executable + "\n" + script)
                executable.chmod(0o755)
                args = self.arguments()
                args[args.index("--gate-id") + 1] = reviewer
                args[args.index("--artifact-key") + 1] = reviewer
                args += ["--timeout-seconds", "5"]
                if reviewer == "claude":
                    args += ["--max-budget-usd", "1"]
                completed = subprocess.run(
                    [sys.executable, "-B", "-m", f"scripts.to_{reviewer}", *args],
                    cwd=skill, env=env, capture_output=True, text=True, timeout=15,
                )
                edited = self.peer / "artifact.md"
                try:
                    self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
                    result = json.loads(completed.stdout)
                    self.assertEqual(result["probe"], {"status": "SKIPPED", "reason": "review_and_fix"})
                    self.assertEqual(["artifact.md"], result["fix"]["changed_paths"])
                    self.assertEqual("fixed by " + reviewer, edited.read_text())
                    self.assertEqual("original\n", (self.primary / "artifact.md").read_text())
                finally:
                    edited.write_text("original\n")

    def test_returns_verified_changed_paths_from_isolated_worktree(self):
        code, result = self.run_codex("artifact.md")
        self.assertEqual((0, "success"), (code, result["status"]))
        self.assertEqual(["artifact.md"], result["fix"]["changed_paths"])
        self.assertEqual(self.peer.resolve(), Path(result["fix"]["worktree"]))
        self.assertEqual("original\n", (self.primary / "artifact.md").read_text())

    def test_reports_out_of_scope_edit_and_preserves_worktree(self):
        code, result = self.run_codex("other.md")
        self.assertEqual((1, "fix_scope_violation"), (code, result["status"]))
        self.assertNotIn("probe", result)
        self.assertEqual(["other.md"], result["fix"]["changed_paths"])
        self.assertIn("other.md", Path(result["handoff_path"]).read_text())
        self.assertEqual("fixed\n", (self.peer / "other.md").read_text())

    def test_timeout_with_an_edit_retains_changes_and_cannot_resume(self):
        code, result = self.run_codex("artifact.md", timeout=True)
        self.assertEqual((1, "fix_incomplete"), (code, result["status"]))
        self.assertFalse(result["resumable"])
        self.assertEqual(["artifact.md"], result["fix"]["changed_paths"])

    def test_primary_checkout_cannot_be_used_for_edits(self):
        code, result = self.run_codex(cd=self.primary)
        self.assertEqual((1, "setup_failure"), (code, result["status"]))
        self.assertFalse((self.root / "rounds.json").exists())

    def test_clean_timeout_cannot_resume_with_a_different_write_scope(self):
        _, first = self.run_codex(timeout=True)
        self.assertTrue(first["resumable"])
        _, refused = self.run_codex(paths=("artifact.md", "other.md"), resume=True)
        self.assertEqual("continuation_rejected", refused["status"])
        code, resumed = self.run_codex("artifact.md", resume=True)
        self.assertEqual((0, "success"), (code, resumed["status"]))
        counts = json.loads((self.root / "rounds.json").read_text())["artifact"]
        self.assertEqual({"attempts": 1, "successes": 1}, counts)

    def test_reports_an_authorized_new_file(self):
        code, result = self.run_codex("test.md", paths=("artifact.md", "test.md"))
        self.assertEqual((0, "success"), (code, result["status"]))
        self.assertEqual(["test.md"], result["fix"]["changed_paths"])

    def test_nonclean_worktree_does_not_consume_an_attempt(self):
        (self.peer / "other.md").write_text("existing edit")
        code, result = self.run_codex()
        self.assertEqual((1, "setup_failure"), (code, result["status"]))
        self.assertFalse((self.root / "rounds.json").exists())

    def test_claude_fix_scope_violation_preserves_violation_detail_in_handoff(self):
        def fake_claude(argv, **kwargs):
            (self.peer / "other.md").write_text("out-of-scope edit\n")
            sid = next(a.split("=", 1)[1] for a in argv if a.startswith("--session-id="))
            out = (
                json.dumps({"type": "system", "subtype": "init", "session_id": sid}) + "\n"
                + json.dumps({
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "result": "APPROVE\nFixed cleanly.",
                    "session_id": sid,
                    "total_cost_usd": 0.01,
                }) + "\n"
            )
            return subprocess.CompletedProcess(argv, 0, out, "")

        with mock.patch.object(to_claude, "claude_available", return_value=True), \
                contextlib.redirect_stderr(io.StringIO()):
            res = to_claude.review_gate(
                request_prompt="Review artifact.md and fix proven findings.",
                add_dirs=[],
                handoff_dir=str(self.root / "handoff"),
                marker_path=str(self.root / "rounds.json"),
                gate_id="claude-scope",
                artifact_key="claude-scope",
                cost_log_path=str(self.root / "cost.jsonl"),
                output_path=str(self.root / "review.md"),
                settings_path=str(self.root / "absent"),
                runner=fake_claude,
                max_budget_usd=1.0,
                cd=str(self.peer),
                mode="review-and-fix",
                write_paths=["artifact.md"],
            )
        self.assertEqual("fix_scope_violation", res.status)
        self.assertIn("outside the authorized file scope", res.envelope["detail"])
        self.assertNotIn("APPROVE", res.envelope["detail"])
        handoff = Path(res.envelope["handoff_path"]).read_text()
        self.assertIn("outside the authorized file scope", handoff)
        self.assertNotIn("Detail: APPROVE", handoff)

    def test_resume_prompts_in_fix_mode_do_not_contradict_authorized_edits(self):
        # 1. Claude resume in review-and-fix
        claude_prompts = []

        def fake_claude(argv, **kwargs):
            claude_prompts.append(kwargs["input"])
            if len(claude_prompts) == 1:
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"], output="")
            (self.peer / "artifact.md").write_text("fixed by claude\n")
            sid = next(a.split("=", 1)[1] for a in argv if a.startswith("--resume="))
            out = (
                json.dumps({"type": "system", "subtype": "init", "session_id": sid}) + "\n"
                + json.dumps({
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "result": "APPROVE\nResumed and fixed.",
                    "session_id": sid,
                    "total_cost_usd": 0.01,
                }) + "\n"
            )
            return subprocess.CompletedProcess(argv, 0, out, "")

        claude_common = dict(
            request_prompt="Review artifact.md and fix proven findings.",
            add_dirs=[],
            handoff_dir=str(self.root / "handoff-claude"),
            marker_path=str(self.root / "rounds-claude.json"),
            gate_id="claude-resume",
            artifact_key="claude-resume",
            cost_log_path=str(self.root / "cost-claude.jsonl"),
            output_path=str(self.root / "review-claude.md"),
            settings_path=str(self.root / "absent"),
            runner=fake_claude,
            max_budget_usd=1.0,
            cd=str(self.peer),
            artifact_paths=["artifact.md"],
            mode="review-and-fix",
            write_paths=["artifact.md"],
        )
        with mock.patch.object(to_claude, "claude_available", return_value=True), \
                contextlib.redirect_stderr(io.StringIO()):
            first = to_claude.review_gate(**claude_common, resume=False)
            self.assertEqual("timeout", first.status)
            self.assertTrue(first.envelope["resumable"])
            resumed = to_claude.review_gate(**claude_common, resume=True)
            self.assertEqual("success", resumed.status)
        self.assertNotIn("do not modify primary-owned files", claude_prompts[1].lower())
        self.assertIn("review-and-fix", claude_prompts[1])
        (self.peer / "artifact.md").write_text("original\n")

        # 2. Grok resume in review-and-fix
        grok_prompts = []

        def fake_grok(argv, **kwargs):
            grok_prompts.append(Path(argv[argv.index("--prompt-file") + 1]).read_text())
            if len(grok_prompts) == 1:
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"], output="")
            (self.peer / "artifact.md").write_text("fixed by grok\n")
            sid = next(a.split("=", 1)[1] for a in argv if a.startswith("--resume="))
            out = (
                json.dumps({"type": "text", "data": "APPROVE\nResumed and fixed."}) + "\n"
                + json.dumps({
                    "type": "end",
                    "sessionId": sid,
                    "stopReason": "end_turn",
                    "usage": {"input_tokens": 2, "output_tokens": 3},
                }) + "\n"
            )
            return subprocess.CompletedProcess(argv, 0, out, "")

        grok_common = dict(
            request_prompt="Review artifact.md and fix proven findings.",
            cd=str(self.peer),
            handoff_dir=str(self.root / "handoff-grok"),
            marker_path=str(self.root / "rounds-grok.json"),
            gate_id="grok-resume",
            artifact_key="grok-resume",
            cost_log_path=str(self.root / "cost-grok.jsonl"),
            output_path=str(self.root / "review-grok.md"),
            settings_path=str(self.root / "absent"),
            runner=fake_grok,
            artifact_paths=["artifact.md"],
            mode="review-and-fix",
            write_paths=["artifact.md"],
        )
        with mock.patch.object(to_grok, "grok_available", return_value=True), \
                contextlib.redirect_stderr(io.StringIO()):
            first = to_grok.grok_review_gate(**grok_common, resume=False)
            self.assertEqual("timeout", first.status)
            self.assertTrue(first.envelope["resumable"])
            resumed = to_grok.grok_review_gate(**grok_common, resume=True)
            self.assertEqual("success", resumed.status)
        self.assertNotIn("modify primary-owned files", grok_prompts[1].lower())
        self.assertIn("review-and-fix", grok_prompts[1])
        (self.peer / "artifact.md").write_text("original\n")

        # 3. Antigravity resume in review-and-fix
        agy_prompts = []
        agy_sid = "b2e62970-a22a-4c7e-9f88-35624d0d5a84"
        agy_home = self.root / "agy-home"

        def fake_agy(argv, **kwargs):
            raw_input = kwargs["input"]
            text_input = raw_input.decode("utf-8") if isinstance(raw_input, bytes) else raw_input
            agy_prompts.append(json.loads(text_input.splitlines()[0])["message"]["content"])
            init_line = json.dumps({"event": "init", "conversation_id": agy_sid}) + "\n"
            if len(agy_prompts) == 1:
                conv_dir = agy_home / "conversations"
                conv_dir.mkdir(parents=True, exist_ok=True)
                (conv_dir / f"{agy_sid}.db").write_bytes(b"sqlite-fixture")
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"], output=init_line.encode("utf-8"))
            (self.peer / "artifact.md").write_text("fixed by agy\n")
            res_line = json.dumps({
                "event": "result",
                "result": {
                    "conversation_id": agy_sid,
                    "status": "SUCCESS",
                    "response": "APPROVE\nResumed and fixed.",
                    "usage": {"input_tokens": 2, "output_tokens": 3},
                },
            }) + "\n"
            return subprocess.CompletedProcess(argv, 0, (init_line + res_line).encode("utf-8"), b"")

        agy_common = dict(
            request_prompt="Review artifact.md and fix proven findings.",
            cd=str(self.peer),
            handoff_dir=str(self.root / "handoff-agy"),
            marker_path=str(self.root / "rounds-agy.json"),
            gate_id="agy-resume",
            artifact_key="agy-resume",
            cost_log_path=str(self.root / "cost-agy.jsonl"),
            output_path=str(self.root / "review-agy.md"),
            settings_path=str(self.root / "absent"),
            runner=fake_agy,
            artifact_paths=["artifact.md"],
            agy_home=str(agy_home),
            mode="review-and-fix",
            write_paths=["artifact.md"],
        )
        with mock.patch.object(to_agy, "resolve_agy_executable", return_value="/fake/agy"), \
                contextlib.redirect_stderr(io.StringIO()):
            first = to_agy.agy_review_gate(**agy_common, resume=False)
            self.assertEqual("timeout", first.status)
            self.assertTrue(first.envelope["resumable"])
            resumed = to_agy.agy_review_gate(**agy_common, resume=True)
            self.assertEqual("success", resumed.status)
        self.assertNotIn("modify primary-owned files", agy_prompts[1].lower())
        self.assertIn("review-and-fix", agy_prompts[1])
        (self.peer / "artifact.md").write_text("original\n")

    def test_write_path_rejects_trailing_slash_del_char_non_dir_parent_and_case_mismatch(self):
        for bad in ("artifact.md/", "artifact.md\\", "artifact\x7f.md", "artifact.md/nested.md"):
            with self.subTest(bad=bad):
                code, result = self.run_codex(paths=(bad,))
                self.assertEqual((1, "setup_failure"), (code, result["status"]))
                self.assertFalse((self.root / "rounds.json").exists())
        if (self.peer / "ARTIFACT.MD").exists():
            code, result = self.run_codex(paths=("ARTIFACT.MD",))
            self.assertEqual((1, "setup_failure"), (code, result["status"]))
            self.assertIn("case", result["detail"].lower())
            self.assertFalse((self.root / "rounds.json").exists())

    def test_git_index_mutations_including_intent_to_add_fail_scope_check(self):
        def run_with_action(action, paths=("artifact.md", "new.md")):
            def runner(argv, **kwargs):
                action()
                Path(argv[argv.index("--output-last-message") + 1]).write_text("APPROVE\nDone.\n")
                receipt = (
                    '{"type":"thread.started","thread_id":"a2e62970-a22a-4c7e-9f88-35624d0d5a84"}\n'
                    '{"type":"turn.completed","usage":{"input_tokens":2,"output_tokens":3}}\n'
                )
                return subprocess.CompletedProcess(argv, 0, receipt, "")

            with mock.patch.object(to_codex, "codex_available", return_value=True), \
                    contextlib.redirect_stderr(io.StringIO()):
                return to_codex.codex_review_gate(
                    request_prompt="Review and fix.",
                    cd=str(self.peer),
                    handoff_dir=str(self.root / "handoff-idx"),
                    marker_path=str(self.root / f"rounds-idx-{id(action)}.json"),
                    gate_id=f"idx-{id(action)}",
                    artifact_key=f"idx-{id(action)}",
                    cost_log_path=str(self.root / "cost-idx.jsonl"),
                    output_path=str(self.root / "review-idx.md"),
                    settings_path=str(self.root / "absent"),
                    runner=runner,
                    mode="review-and-fix",
                    write_paths=list(paths),
                )

        def intent_to_add():
            (self.peer / "new.md").write_text("added\n")
            subprocess.run(["git", "-C", str(self.peer), "add", "-N", "new.md"], check=True, capture_output=True)

        res1 = run_with_action(intent_to_add)
        self.assertEqual("fix_scope_violation", res1.status)
        self.assertIn("Git index", res1.envelope["detail"])
        subprocess.run(["git", "-C", str(self.peer), "reset", "-q"], check=True, capture_output=True)
        (self.peer / "new.md").unlink()

        def stage_edit():
            (self.peer / "artifact.md").write_text("staged\n")
            subprocess.run(["git", "-C", str(self.peer), "add", "artifact.md"], check=True, capture_output=True)

        res2 = run_with_action(stage_edit)
        self.assertEqual("fix_scope_violation", res2.status)
        self.assertIn("Git index", res2.envelope["detail"])
        subprocess.run(["git", "-C", str(self.peer), "reset", "--hard", "-q", "HEAD"], check=True, capture_output=True)

        def commit_head():
            (self.peer / "artifact.md").write_text("committed\n")
            subprocess.run(["git", "-C", str(self.peer), "add", "artifact.md"], check=True, capture_output=True)
            subprocess.run(
                ["git", "-C", str(self.peer), "-c", "user.name=F", "-c", "user.email=f@e",
                 "-c", "commit.gpgsign=false", "commit", "-qm", "unexpected"],
                check=True, capture_output=True,
            )

        res3 = run_with_action(commit_head)
        self.assertEqual("fix_scope_violation", res3.status)
        self.assertIn("Git HEAD", res3.envelope["detail"])

    @unittest.skipIf(os.name == "nt", "POSIX symlink fixture")
    def test_symlink_replacement_of_authorized_file_fails_scope_check(self):
        def runner(argv, **kwargs):
            target = self.peer / "artifact.md"
            target.unlink()
            target.symlink_to(self.primary / "artifact.md")
            Path(argv[argv.index("--output-last-message") + 1]).write_text("APPROVE\nDone.\n")
            receipt = (
                '{"type":"thread.started","thread_id":"a2e62970-a22a-4c7e-9f88-35624d0d5a84"}\n'
                '{"type":"turn.completed","usage":{"input_tokens":2,"output_tokens":3}}\n'
            )
            return subprocess.CompletedProcess(argv, 0, receipt, "")

        with mock.patch.object(to_codex, "codex_available", return_value=True), \
                contextlib.redirect_stderr(io.StringIO()):
            res = to_codex.codex_review_gate(
                request_prompt="Review and fix.",
                cd=str(self.peer),
                handoff_dir=str(self.root / "handoff-sym"),
                marker_path=str(self.root / "rounds-sym.json"),
                gate_id="sym",
                artifact_key="sym",
                cost_log_path=str(self.root / "cost-sym.jsonl"),
                output_path=str(self.root / "review-sym.md"),
                settings_path=str(self.root / "absent"),
                runner=runner,
                mode="review-and-fix",
                write_paths=["artifact.md"],
            )
        self.assertEqual("fix_scope_violation", res.status)
        self.assertIn("outside the authorized file scope", res.envelope["detail"])

    def test_gate_paths_through_case_aliases_are_rejected(self):
        peer_alias = self.peer.with_name(self.peer.name.upper())
        if not peer_alias.is_dir() or not peer_alias.samefile(self.peer):
            self.skipTest("case-insensitive worktree filesystem required")

        for path in (
            peer_alias / "new-reports" / "review.md",
            self.primary / ".GIT" / "new-state" / "rounds.json",
        ):
            with self.subTest(path=path):
                with self.assertRaisesRegex(ValueError, "outside the reviewer worktree and Git metadata"):
                    ReviewFix(str(self.peer), ["artifact.md"], [str(path)])

    def test_add_dir_overlapping_worktree_via_case_alias_is_rejected(self):
        primary_alias = self.primary.with_name(self.primary.name.upper())
        if not primary_alias.is_dir() or not primary_alias.samefile(self.primary):
            self.skipTest("case-insensitive worktree filesystem required")

        (self.primary / "docs").mkdir()
        other = self.root / "other-worktree"
        self.git("worktree", "add", "-qd", str(other), "HEAD")
        for directory in (primary_alias / "docs", other.with_name(other.name.upper())):
            with self.subTest(directory=directory):
                with self.assertRaisesRegex(ValueError, "--add-dir must not overlap"):
                    ReviewFix(str(self.peer), ["artifact.md"], [], add_dirs=[str(directory)])

    def test_gate_paths_inside_worktree_or_git_metadata_are_rejected(self):
        for label, bad_kwargs in (
            ("output_in_worktree", {"output_path": str(self.peer / "review.md")}),
            ("handoff_in_worktree", {"handoff_dir": str(self.peer / "handoff")}),
            ("marker_in_git_dir", {"marker_path": str(self.primary / ".git" / "rounds.json")}),
        ):
            with self.subTest(label=label):
                kwargs = dict(
                    request_prompt="Review and fix.",
                    cd=str(self.peer),
                    handoff_dir=str(self.root / "handoff"),
                    marker_path=str(self.root / "rounds.json"),
                    gate_id=label,
                    artifact_key=label,
                    cost_log_path=str(self.root / "cost.jsonl"),
                    output_path=str(self.root / "review.md"),
                    settings_path=str(self.root / "absent"),
                    mode="review-and-fix",
                    write_paths=["artifact.md"],
                )
                kwargs.update(bad_kwargs)
                res = to_codex.codex_review_gate(**kwargs)
                self.assertEqual("setup_failure", res.status)
                self.assertIn("outside the reviewer worktree", res.envelope["detail"])
                self.assertFalse((self.peer / "handoff").exists())

        res_agy = to_agy.agy_review_gate(
            request_prompt="Review and fix.",
            cd=str(self.peer),
            handoff_dir=str(self.root / "handoff"),
            marker_path=str(self.root / "rounds.json"),
            gate_id="agy-log-in-wt",
            artifact_key="agy-log-in-wt",
            cost_log_path=str(self.root / "cost.jsonl"),
            output_path=str(self.root / "review.md"),
            settings_path=str(self.root / "absent"),
            log_file="agy.log",
            mode="review-and-fix",
            write_paths=["artifact.md"],
        )
        self.assertEqual("setup_failure", res_agy.status)
        self.assertIn("outside the reviewer worktree", res_agy.envelope["detail"])

    def test_add_dir_overlapping_primary_or_git_metadata_is_rejected(self):
        primary_sub = self.primary / "sub"
        primary_sub.mkdir()
        external_ref = self.root / "external-docs"
        external_ref.mkdir()
        for bad_dir in (self.primary, primary_sub, self.root, self.primary / ".git"):
            with self.subTest(bad_dir=str(bad_dir)):
                res_claude = to_claude.review_gate(
                    request_prompt="Review and fix.",
                    add_dirs=[str(bad_dir)],
                    handoff_dir=str(self.root / "handoff"),
                    marker_path=str(self.root / "rounds.json"),
                    gate_id="claude-add-dir",
                    artifact_key="claude-add-dir",
                    cost_log_path=str(self.root / "cost.jsonl"),
                    output_path=str(self.root / "review.md"),
                    settings_path=str(self.root / "absent"),
                    max_budget_usd=1.0,
                    cd=str(self.peer),
                    mode="review-and-fix",
                    write_paths=["artifact.md"],
                )
                self.assertEqual("setup_failure", res_claude.status)
                self.assertIn("--add-dir", res_claude.envelope["detail"])

                res_agy = to_agy.agy_review_gate(
                    request_prompt="Review and fix.",
                    cd=str(self.peer),
                    add_dirs=[str(bad_dir)],
                    handoff_dir=str(self.root / "handoff"),
                    marker_path=str(self.root / "rounds.json"),
                    gate_id="agy-add-dir",
                    artifact_key="agy-add-dir",
                    cost_log_path=str(self.root / "cost.jsonl"),
                    output_path=str(self.root / "review.md"),
                    settings_path=str(self.root / "absent"),
                    mode="review-and-fix",
                    write_paths=["artifact.md"],
                )
                self.assertEqual("setup_failure", res_agy.status)
                self.assertIn("--add-dir", res_agy.envelope["detail"])

        # External reference dir outside repo worktrees is allowed.
        def fake_claude(argv, **kwargs):
            (self.peer / "artifact.md").write_text("fixed with ref\n")
            sid = next(a.split("=", 1)[1] for a in argv if a.startswith("--session-id="))
            out = (
                json.dumps({"type": "system", "subtype": "init", "session_id": sid}) + "\n"
                + json.dumps({
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "result": "APPROVE\nFixed.",
                    "session_id": sid,
                    "total_cost_usd": 0.01,
                }) + "\n"
            )
            return subprocess.CompletedProcess(argv, 0, out, "")

        with mock.patch.object(to_claude, "claude_available", return_value=True), \
                contextlib.redirect_stderr(io.StringIO()):
            ok = to_claude.review_gate(
                request_prompt="Review and fix.",
                add_dirs=[str(external_ref)],
                handoff_dir=str(self.root / "handoff-ok"),
                marker_path=str(self.root / "rounds-ok.json"),
                gate_id="claude-add-dir-ok",
                artifact_key="claude-add-dir-ok",
                cost_log_path=str(self.root / "cost-ok.jsonl"),
                output_path=str(self.root / "review-ok.md"),
                settings_path=str(self.root / "absent"),
                runner=fake_claude,
                max_budget_usd=1.0,
                cd=str(self.peer),
                mode="review-and-fix",
                write_paths=["artifact.md"],
            )
        self.assertEqual("success", ok.status)
        self.assertEqual(["artifact.md"], ok.envelope["fix"]["changed_paths"])

    def test_clean_timeout_cannot_resume_across_modes(self):
        _, first = self.run_codex(timeout=True)
        self.assertTrue(first["resumable"])
        # Try resuming in default --mode review (without --write-path)
        stdout = io.StringIO()
        with mock.patch.object(to_codex, "codex_available", return_value=True), \
                mock.patch.dict(os.environ, CODEX_HOME=str(self.root / "codex-home")), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()):
            args = [
                "--request-file", str(self.request), "--cd", str(self.peer),
                "--gate-id", "gate", "--artifact-key", "artifact",
                "--handoff-dir", str(self.root / "handoff"),
                "--marker-path", str(self.root / "rounds.json"),
                "--cost-log", str(self.root / "cost.jsonl"),
                "--output", str(self.root / "review.md"),
                "--settings", str(self.root / "absent"),
                "--artifact-path", "artifact.md", "--resume",
            ]
            code = to_codex.main(args)
        refused = json.loads(stdout.getvalue())
        self.assertEqual((1, "continuation_rejected"), (code, refused["status"]))
