"""Bind supervised verification to frozen inputs, with one terminal receipt per run."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import os
from pathlib import Path
import subprocess
import tempfile
import uuid
from xml.etree.ElementTree import ParseError

from . import inputs, pytest_adapter
from .files import (Blocked, REPO, absolute, canonical, decode, digest, git_tree, load,
                    read, require, runner_hash, separate, sha, snapshot, write)


@contextmanager
def locked(work):
    separate(work, REPO)
    work.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = work / ".gate.lock"
    with os.fdopen(os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "rb+") as lock:
        require(os.fstat(lock.fileno()).st_nlink == 1, "unsafe_lock")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Blocked("busy") from None
        yield


def utc():
    return datetime.now(timezone.utc).isoformat()


def _rows(spec, phase, status, reasons):
    result = []
    for finding in spec["findings"]:
        row = {k: finding[k] for k in ("id", "severity", "source_line", "disposition")}
        probes = [p["id"] for p in spec["adapter"]["probes"] if p["finding_id"] == row["id"]]
        state = "WAIVED" if row["disposition"] == "false_positive" else "OPEN"
        if probes:
            state = status if status != "PASS" else ("RED_CONFIRMED" if phase == "red" else "VERIFIED")
        result.append(dict(row, status=state, probe_ids=probes, reasons=reasons if probes else []))
    return result


def _markdown(spec, receipt, prior):
    def cell(value):
        return " ".join(str(value).split()).replace("|", "&#124;").replace("<", "&lt;")

    def outcomes(run):
        if not run:
            return {}
        return {e["nodeid"]: e["outcome"] + (" ✓" if e["matched"] else " ✗")
                for e in run["observations"] if e["when"] == "call"}

    phase = receipt["phase"]
    old = outcomes(prior or receipt)
    new = outcomes(receipt if phase == "green" else None)
    lines = [f"# {phase.upper()} · {receipt['status']}", "",
             f"运行 `{receipt['run_id']}` · `same_uid_best_effort`",
             f"原评审 `{receipt['review_sha256']}`",
             f"RED 树 `{receipt['red_tree_sha256']}`",
             f"候选树 `{receipt['candidate_tree_sha256'] or '—'}`",
             f"RED 回执 `{receipt['red_receipt_sha256'] or '—'}`",
             f"测试进程退出码 {receipt['pytest_exit']}。完整观测见 gate_receipt.json。仅覆盖本次受验范围。",
             "✓ 表示实际结果符合预期。RED 的 failed ✓ 表示复现成功。",
             "原因 " + (", ".join(receipt["reasons"]) or "无"), "",
             "| 意见 | 等级 | 处置 | 探针 | RED | GREEN | 状态 | 豁免人及依据 |",
             "|---|---|---|---|---|---|---|---|"]
    nodes = {p["id"]: p["nodeid"] for p in spec["adapter"]["probes"]}
    for row, item in zip(receipt["findings"], spec["findings"]):
        approval = item["approval"]
        waiver = (f"{item['waiver_owner']} / {item['waiver_reason']} / {approval['sha256']}"
                  if approval else "—")
        for probe in row["probe_ids"] or ["—"]:
            node = nodes.get(probe)
            fields = [row["id"], row["severity"], row["disposition"], f"{probe} · {node}" if node else "—",
                      old.get(node, "—"), new.get(node, "—"), row["status"], waiver]
            lines.append("| " + " | ".join(map(cell, fields)) + " |")
    return ("\n".join(lines) + "\n").encode()


def _identity(spec, spec_hash, red_hash, green_hash=None, parent=None):
    phase = "green" if green_hash else "red"
    runner, env = spec["runner_sha256"], spec["adapter"]["env_sha256"]
    key = digest([phase, spec_hash, green_hash or red_hash, runner, env, parent])
    return dict(version=1, phase=phase, isolation="same_uid_best_effort",
                spec_sha256=spec_hash, review_sha256=spec["review"]["review_sha256"],
                runner_sha256=runner, env_sha256=env, execution_key=key,
                base_tree_sha256=spec["base_tree_sha256"], red_tree_sha256=red_hash,
                candidate_tree_sha256=green_hash, red_receipt_sha256=parent)


def _result(spec, identity, evidence, blocked=None):
    code, events, reasons = None, [], []
    if "collection.json" in evidence:
        code, events, reasons = pytest_adapter.evaluate(spec["adapter"], identity["phase"], evidence)
        # A duplicate event is a failed check, never a duplicate row in a schema-valid receipt.
        events = list({canonical(event): event for event in events}.values())
    status = "FAIL" if reasons else "PASS"
    if blocked:
        reasons.append(blocked)
        if status != "FAIL":
            status = "BLOCKED"
    if any(item["disposition"] == "manual_only" for item in spec["findings"]):
        reasons.append("manual_only")
        if status != "FAIL":
            status = "BLOCKED"
    require(status != "PASS" or events, "missing_evidence")
    return dict(pytest_exit=code, observations=events, status=status, reasons=reasons,
                findings=_rows(spec, identity["phase"], status, reasons))


def _artifacts(spec, receipt, prior, evidence):
    data = {k: canonical(v) for k, v in evidence.items()}
    data["report.md"] = _markdown(spec, receipt, prior)
    return data


def _publish(folder, spec, receipt, prior, evidence):
    files = _artifacts(spec, receipt, prior, evidence)
    receipt["artifacts"] = [dict(path=n, sha256=sha(files[n])) for n in sorted(files)]
    inputs.schema("receipt", receipt)
    for name, data in files.items():
        write(folder / name, data)
    temp = folder / "pending.json"
    write(temp, canonical(receipt))
    temp.rename(folder / "gate_receipt.json")


def _restore(folder, spec, identity, prior=None, pin=None):
    require(not folder.is_symlink() and folder.is_dir(), "no_run")
    receipt_file = folder / "gate_receipt.json"
    require(receipt_file.exists(), "unknown_outcome")
    raw = read(receipt_file)
    require(pin is None or sha(raw) == pin, "stale_red")
    receipt = decode(raw)
    inputs.schema("receipt", receipt)
    require(all(receipt[key] == value for key, value in identity.items()), "stale_receipt")
    initial = load(folder / "started.json")
    require(initial == {**identity, "run_id": receipt["run_id"], "started_utc": receipt["started_utc"]},
            "wrong_run")
    evidence = {}
    allowed = {"report.md", "collection.json", "observer.json", "junit.json", "commands.json", "blocked.json"}
    for item in receipt["artifacts"]:
        name = item["path"]
        require(name in allowed, "unknown_artifact")
        data = read(folder / name)
        require(sha(data) == item["sha256"], "artifact_changed")
        if name != "report.md":
            evidence[name] = decode(data)
    require(evidence.get("commands.json") == pytest_adapter.commands(spec["adapter"]), "command_mismatch")
    result = _result(spec, identity, evidence, evidence.get("blocked.json"))
    require(all(result[k] == receipt[k] for k in result), "verdict_mismatch")
    files = _artifacts(spec, receipt, prior, evidence)
    require(receipt["artifacts"] == [dict(path=k, sha256=sha(files[k])) for k in sorted(files)],
            "artifact_mismatch")
    return receipt


def _summary(folder, receipt):
    path = folder / "gate_receipt.json"
    return dict(status=receipt["status"], reasons=receipt["reasons"], receipt=str(path),
                receipt_sha256=sha(read(path)))


def verify(work, spec_hash, freeze_hash, candidate=None, parent=None):
    frozen = work / "frozen"
    require(digest(snapshot(frozen)) == freeze_hash, "freeze_changed")
    raw = read(frozen / "spec.json")
    require(sha(raw) == spec_hash, "spec_changed")
    spec = decode(raw)
    red, assets = inputs.materialize(spec, work, candidate=candidate)
    require(snapshot(frozen / "red") == red, "red_changed")
    red_identity = _identity(spec, spec_hash, digest(red))
    identity = red_identity
    runs = absolute(str(work / "runs"))
    prior = None
    tree = red
    if candidate:
        require(parent, "missing_red")
        prior = _restore(runs / identity["execution_key"], spec, identity, pin=parent)
        require(prior["status"] == "PASS", "invalid_red")
        tree = inputs.candidate_tree(spec, red, candidate)
        identity = _identity(spec, spec_hash, digest(red), digest(tree), parent)
    folder = runs / identity["execution_key"]
    if folder.exists():
        return _summary(folder, _restore(folder, spec, identity, prior))

    folder.mkdir(parents=True, mode=0o700)
    start = dict(identity, run_id=uuid.uuid4().hex, started_utc=utc())
    write(folder / "started.json", canonical(start))
    evidence = {"commands.json": pytest_adapter.commands(spec["adapter"])}
    blocked = None
    try:
        with tempfile.TemporaryDirectory(dir=work) as temp:
            root = Path(temp) / "copy"
            if candidate:
                inputs.candidate_tree(spec, red, candidate, root)
                for test in spec["test_files"]:
                    name = test["destination"]
                    if not (root / name).exists():
                        write(root / name, read(frozen / "red" / name))
                        (root / name).chmod(test["mode"])
            else:
                snapshot(frozen / "red", root)
            require(snapshot(root) == tree, "copy_changed")
            evidence.update(pytest_adapter.run(spec["adapter"], root, Path(temp), spec["timeout_s"], tree))
            require(snapshot(root) == tree, "copy_changed")
            require(digest(snapshot(frozen)) == freeze_hash
                    and inputs.materialize(spec, work, candidate=candidate) == (red, assets), "input_changed")
            if candidate:
                require(inputs.candidate_tree(spec, red, candidate) == tree, "candidate_changed")
                _restore(runs / red_identity["execution_key"], spec, red_identity, pin=parent)
    except Blocked as exc:
        blocked = str(exc)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, ParseError):
        blocked = "incomplete_run"
    if blocked:
        evidence["blocked.json"] = blocked
    result = _result(spec, identity, evidence, blocked)
    receipt = dict(start, finished_utc=utc(), **result)
    _publish(folder, spec, receipt, prior, evidence)
    return _summary(folder, _restore(folder, spec, identity, prior))
