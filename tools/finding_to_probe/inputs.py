"""Freeze a complete, independently registered review and one additive test overlay."""
from __future__ import annotations

import re
import tempfile
from pathlib import Path

from jsonschema import Draft202012Validator

from . import pytest_adapter
from .files import (DOCS, REPO, absolute, canonical, decode, digest, distinct, git_tree,
                    load, read, relative, require, runner_hash, separate, sha, snapshot, write)


def schema(name, value):
    validator = Draft202012Validator(load(DOCS / f"gate_{name}.schema.json"))
    require(validator.is_valid(value), f"invalid_{name}")


SKIPS = ("documentation", "no_required_fix", "unsupported_project", "simple_change")
BLOCKS = ("missing_inputs", "untrusted", "approval_required")


def _successful(summary):
    require(isinstance(summary, dict) and summary.get("status") == "success"
            and type(summary.get("exit_code")) is int and summary["exit_code"] == 0
            and summary.get("resumable") is False and summary.get("handoff_path") is None
            and isinstance(summary.get("output_path"), str), "summary_identity")


def route(work, source, reason):
    """Record the primary's pre-fix decision once. Never infer trust from review prose."""
    raw = read(source)
    summary = decode(raw, allow_metrics=True)
    _successful(summary)
    require(summary.get("probe") == {"status": "PENDING"} and "fix" not in summary, "not_pending")
    report = absolute(summary["output_path"])
    separate(work, source, report)
    report_hash = sha(read(report))
    require(summary.get("review_sha256") == report_hash, "report_changed")
    require(reason in ("eligible", *SKIPS, *BLOCKS), "unknown_reason")
    status = "SKIPPED" if reason in SKIPS else "BLOCKED"
    if reason == "eligible":
        status = "SELECTED"
    event = dict(status=status, reason=reason, review_sha256=report_hash, summary_sha256=sha(raw))
    path = work / "car.json"
    if path.exists():
        require(load(path) == event, "route_changed")
    else:
        require(not (work / "frozen").exists() and not (work / "runs").exists(), "already_started")
        write(path, canonical(event))
    return event


def _review(spec, take, work):
    review = spec["review"]
    report = take("review.md", review["review_path"], review["review_sha256"]).decode()
    register = decode(take("register.json", **review["register"]))
    keys = ("review_sha256", "gate_id", "artifact_key")
    require(isinstance(register, dict) and set(register) == {*keys, "entries"} and all(register[k] == review[k] for k in keys),
            "register_identity")
    route_path = work / "car.json"
    bound = route_path.exists()
    if bound:
        require(review["summary"] is not None, "missing_summary")
    if review["summary"]:
        raw = take("summary.json", **review["summary"])
        summary = decode(raw, allow_metrics=True)
        _successful(summary)
        require(summary["output_path"] == review["review_path"]
                and all(summary[k] == review[k] for k in keys if k in summary), "summary_identity")
        if bound or "probe" in summary:
            require(bound and summary.get("probe") == {"status": "PENDING"} and "fix" not in summary
                    and summary.get("review_sha256") == review["review_sha256"]
                    and load(route_path) == dict(status="SELECTED", reason="eligible",
                                                review_sha256=review["review_sha256"],
                                                summary_sha256=sha(raw)), "route_mismatch")

    entries = register["entries"]
    findings = spec["findings"]
    require(isinstance(entries, list) and len(entries) == len(findings), "missing_finding")
    expected = [{key: f[key] for key in ("id", "severity", "source_line")} for f in findings]
    require(len({f["id"] for f in findings}) == len(findings)
            and len({f["source_line"] for f in findings}) == len(findings)
            and sorted(map(canonical, entries)) == sorted(map(canonical, expected)), "register_mismatch")
    lines = report.split("\n")
    titles = []
    for number, line in enumerate(lines, 1):
        match = re.match(r"^ {0,3}#{1,6}\s+([\w.-]+)\s+\[(P[0-3])(?:\s|\])", line)
        if match:
            titles.append((match[1], match[2], number))
        elif re.match(r"^ {0,3}#{1,6}\s+[A-Za-z]+-\d+\b", line):
            require(number in {f["source_line"] for f in findings}, "unknown_heading")
    if titles:
        require(sorted(titles) == sorted((f["id"], f["severity"], f["source_line"]) for f in findings),
                "report_mismatch")

    required = set()
    for index, finding in enumerate(findings):
        pos = finding["source_line"]
        require(pos <= len(lines) and all(re.search(r"(?<![\w-])" + re.escape(finding[k]) + r"(?![\w-])",
                                                     lines[pos - 1]) for k in ("id", "severity")), "source_line")
        disposition = finding["disposition"]
        if disposition == "required_fix":
            required.add(finding["id"])
        waived = (disposition == "false_positive" or
                  (finding["severity"] in ("P0", "P1") and disposition != "required_fix"))
        fields = ("waiver_owner", "waiver_reason", "approval")
        if waived:
            require(all(finding[k] for k in fields), "waiver_missing")
            approval = decode(take(f"approval/{index}.json", **finding["approval"]))
            require(approval == dict(review_sha256=review["review_sha256"],
                                     **{k: finding[k] for k in ("id", "severity", "disposition", *fields[:2])}),
                    "waiver_mismatch")
        else:
            require(all(finding[k] is None for k in fields), "unexpected_waiver")

    adapter = spec["adapter"]
    probes = adapter["probes"]
    require(required == {p["finding_id"] for p in probes}, "unbound_finding")
    require(len({p["id"] for p in probes}) == len(probes), "duplicate_probe")
    nodes = [p["nodeid"] for p in probes] + adapter["positive_controls"] + adapter["regression_nodes"]
    require(len(set(nodes)) == len(nodes), "duplicate_node")
    tests = {f["destination"] for f in spec["test_files"]}
    require(all(p["nodeid"].split("::")[0] in tests for p in probes), "probe_origin")


def base_path(spec):
    base = spec["base"]
    return absolute(base.get("repo") or base["base_snapshot_dir"])


def materialize(spec, work, target=None, candidate=None):
    """The same checks guard the initial copy and each subsequent source comparison."""
    schema("spec", spec)
    require(spec["runner_sha256"] == runner_hash(), "runner_changed")
    base = base_path(spec)
    roots = [work, REPO, base]
    if candidate is not None:
        roots.append(candidate)
    separate(*roots)
    assets = {}

    def take(name, path, sha256):
        source = absolute(path)
        separate(*roots, source)
        data = read(source)
        require(sha(data) == sha256, "asset_changed")
        assets[name] = sha256
        if target:
            write(target / "assets" / name, data)
        return data

    _review(spec, take, work)
    dest = target / "red" if target else None
    if "repo" in spec["base"]:
        tree = git_tree(base, spec["base"]["base_ref"], dest)
    else:
        manifest = decode(take("tree.json", **spec["base"]["manifest"]))
        tree = snapshot(base, dest)
        require(canonical(tree) == canonical(manifest), "manifest_mismatch")
    require(digest(tree) == spec["base_tree_sha256"], "base_changed")
    for name in spec["allowed_changes"]:
        path = Path(relative(name))
        require(name in tree and path.suffix == ".py" and path.name != "conftest.py"
                and not path.name.startswith("test_") and not path.name.endswith("_test.py")
                and not set(path.parts).intersection({"test", "tests", "plugins"}), "unsafe_change")
    for index, item in enumerate(spec["test_files"]):
        name = relative(item["destination"])
        require(name.startswith("tests/") and Path(name).name.startswith("test_") and name.endswith(".py")
                and name not in tree, "test_collision")
        data = take(f"tests/{index}", item["source"], item["sha256"])
        if target:
            write(dest / name, data)
            (dest / name).chmod(item["mode"])
        tree[name] = [item["mode"], item["sha256"]]
    distinct(tree)
    pytest_adapter.validate(spec["adapter"])
    return tree, assets


def freeze(work, source, pin):
    data = read(source)
    spec = decode(data)
    schema("spec", spec)
    require(spec["review"]["register"]["sha256"] == pin, "register_pin")
    final = work / "frozen"
    with tempfile.TemporaryDirectory(dir=work) as tmp:
        dest = Path(tmp) / "bundle"
        write(dest / "spec.json", data)
        tree, assets = materialize(spec, work, dest)
        require(snapshot(dest / "red") == tree, "copy_changed")
        require(materialize(spec, work) == (tree, assets) and read(source) == data, "input_changed")
        frozen = snapshot(dest)
        if final.exists():
            require(snapshot(final) == frozen, "already_frozen")
        else:
            require(not (work / "runs").exists(), "missing_freeze")
            dest.rename(final)
    return dict(status="PASS", spec_sha256=sha(data), freeze_sha256=digest(frozen),
                red_tree_sha256=digest(tree))


def candidate_tree(spec, red, candidate, dest=None):
    tests = {item["destination"] for item in spec["test_files"]}
    tree = snapshot(candidate, dest)
    if not tests.intersection(tree):
        tree.update({name: red[name] for name in tests})
    require(set(tree) == set(red), "candidate_files")
    changed = {name for name in tree if tree[name] != red[name]}
    require(changed and changed <= set(spec["allowed_changes"])
            and all(tree[name][0] == red[name][0] for name in changed), "candidate_scope")
    return tree
