"""Run a fixed pytest command and reconcile collection, hooks and JUnit."""
from __future__ import annotations

from collections import Counter
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time
from xml.etree import ElementTree as ET

from .files import Blocked, PACKAGE, canonical, decode, digest, load, read, require, sha, snapshot

WORKER = PACKAGE / "worker.py"
ARGS = ["-q", "-p", "no:cacheprovider", "tests"]
METADATA = """
import importlib.metadata as m, json, platform, sys
print(json.dumps([sys.version,platform.platform(),m.version('pytest'),
                  sorted((d.name,d.version) for d in m.distributions() if d.name)]))
"""


def environment(tmp):
    return {"HOME": str(tmp), "TMPDIR": str(tmp), "PATH": os.defpath, "LANG": "en_US.UTF-8",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTHONDONTWRITEBYTECODE": "1"}


def interpreter(python):
    path = Path(python)
    require(path.is_absolute() and path.is_file(), "python_missing")
    with tempfile.TemporaryDirectory() as tmp:
        meta = decode(subprocess.check_output(
            [python, "-I", "-B", "-c", METADATA], cwd=tmp, env=environment(tmp),
            stderr=subprocess.DEVNULL, timeout=20))
    return dict(python=python, python_sha256=sha(path.read_bytes()), pytest_version=meta[2],
                env_sha256=digest([str(path.resolve()), meta, "isolated-v1"]))


def validate(config):
    require(config["pytest_args"] == ARGS and not config["extra_commands"], "unsafe_command")
    path = Path(config["python"])
    require(path.is_absolute() and path.resolve().name.casefold() != "rounds.json"
            and path.is_file() and sha(path.read_bytes()) == config["python_sha256"], "python_changed")
    require(interpreter(str(path)).items() <= config.items(), "environment_changed")


def _invoke(config, root, tmp, phase, deadline):
    output = tmp / (phase + ".json")
    cmd = [config["python"], "-I", "-B", str(WORKER), phase, str(output)]
    with subprocess.Popen(cmd, cwd=root, env=environment(tmp), stdin=subprocess.PIPE,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          start_new_session=True) as proc:
        try:
            proc.communicate(canonical(config), timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            raise Blocked("timeout") from None
    require(output.is_file(), "observer_missing")
    result = load(output)
    require(result["exit"] == proc.returncode, "exit_mismatch")
    return result


def _junit(xml):
    raw = read(xml)
    root = ET.fromstring(raw)
    rows = []
    for case in root.iter("testcase"):
        outcomes = [tag for tag in ("failure", "error", "skipped") if case.find(tag) is not None]
        rows.append([case.get("classname"), case.get("name"), "+".join(outcomes) or "passed"])
    counts = [sum(int(s.get(k, "0")) for s in root.iter("testsuite"))
              for k in ("tests", "failures", "errors", "skipped")]
    return dict(rows=rows, counts=counts, sha256=sha(raw))


def run(config, root, tmp, timeout, expected_tree):
    deadline = time.monotonic() + timeout
    collection = _invoke(config, root, tmp, "collect", deadline)
    require(snapshot(root) == expected_tree, "copy_changed")
    evidence = {"collection.json": collection}
    if not collection["exit"] and not collection["collection_errors"]:
        result = _invoke(config, root, tmp, "tests", deadline)
        evidence["observer.json"] = result
        if (tmp / "tests.xml").is_file():
            evidence["junit.json"] = _junit(tmp / "tests.xml")
    return evidence


def evaluate(config, phase, evidence):
    """Repeat the same checks when recovering an existing terminal receipt."""
    red = phase == "red"
    invalid = "invalid_red" if red else "regression"
    collection = evidence["collection.json"]
    if collection["exit"] or collection["collection_errors"]:
        return None, [], [invalid, "collection"]
    tests = evidence["observer.json"]
    events = tests["events"]
    probes = {p["nodeid"]: p["expected_red"] for p in config["probes"]}
    expected = set(probes) | set(config["positive_controls"]) | set(config["regression_nodes"])
    labels = {node: (cls, name) for node, cls, name in collection["nodes"]}
    errors = set()
    if set(labels) != expected or len(set(labels.values())) != len(expected):
        errors.add("node_mismatch")
    for record in (collection, tests):
        if (record["deselected"] or record["collection_errors"] or not record["origin_ok"]
                or Counter(map(tuple, record["nodes"])) != Counter((k, *v) for k, v in labels.items())):
            errors.add("collection_mismatch")
    if collection["events"] or collection["reports"]:
        errors.add("unexpected_execution")
    reports = Counter((e["nodeid"], e["when"], e["outcome"]) for e in events)
    wanted = Counter((n, step, "failed" if red and n in probes and step == "call" else "passed")
                     for n in expected for step in ("setup", "call", "teardown"))
    if reports != wanted or reports != Counter(map(tuple, tests["reports"])):
        errors.add("outcome")
    events = [dict(event) for event in events]
    for event in events:
        exp = probes.get(event["nodeid"])
        expect_failure = red and exp is not None and event["when"] == "call"
        match = (expect_failure and event["outcome"] == "failed"
                 and event["exc_type"] in exp["allowed_exc_types"] and event["test_line"] == exp["test_line"]
                 and event["message_sha256"] is not None and event["matched"] is True)
        clean = (not expect_failure and event["outcome"] == "passed" and event["exc_type"] is None
                 and event["test_line"] is None and event["message_sha256"] is None)
        event["matched"] = not event["wasxfail"] and (match or clean)
        if not event["matched"]:
            errors.add("exception_mismatch")
    junit = evidence.get("junit.json")
    failures = len(probes) if red else 0
    if (not junit or junit["counts"] != [len(expected), failures, 0, 0]
            or Counter(map(tuple, junit["rows"])) != Counter(
                (*v, "failure" if red and n in probes else "passed") for n, v in labels.items())):
        errors.add("junit_mismatch")
    if tests["exit"] != int(red):
        errors.add("exit_mismatch")
    return tests["exit"], events, [invalid, *sorted(errors)] if errors else []


def commands(config):
    return [{"argv": [config["python"], "-I", "-B", str(WORKER), stage, f"<tmp>/{stage}.json"],
             "pytest_main": [*ARGS, *extra]} for stage, extra in
            [("collect", ["--collect-only"]), ("tests", ["--junitxml", "<tmp>/tests.xml"])]]
