"""Compare the business fields of exported Banshan node trees."""

import json
from collections.abc import Iterator

WRITE_FIELDS = ("text", "resource", "priority", "note", "hyperLink", "hyperLinkTitle", "progress", "sourceDesc")
CHECK_FIELDS = tuple(field for field in WRITE_FIELDS if field != "sourceDesc")
EXPECTED_RESULT_PLACEHOLDERS = ("按配置验收", "线上实际落位待回读")


def read_snapshot(snapshot: dict) -> tuple[int, dict]:
    if not isinstance(snapshot, dict):
        raise ValueError("expected a case snapshot object")
    case_id = snapshot.get("caseId")
    if isinstance(case_id, str) and case_id.isascii() and case_id.isdecimal():
        case_id = int(case_id)
    if type(case_id) is not int or case_id <= 0:
        raise ValueError("snapshot must identify a valid caseId")
    content = snapshot.get("caseContent", snapshot)
    if isinstance(content, str):
        content = json.loads(content)
    root = content.get("root") if isinstance(content, dict) else None
    if not isinstance(root, dict) or not isinstance(root.get("children"), list):
        raise ValueError("snapshot must contain root.children, including for an empty case")
    return case_id, root


def walk(nodes: list, path: tuple = ()) -> Iterator[tuple[str, dict]]:
    for index, node in enumerate(nodes, 1):
        position = (*path, index)
        label = ".".join(map(str, position))
        if not isinstance(node, dict) or not isinstance(node.get("data"), dict):
            raise ValueError(f"{label}: missing node data")
        children = node.get("children", [])
        if not isinstance(children, list):
            raise ValueError(f"{label}: children must be a list")
        yield label, node
        yield from walk(children, position)


def resources(node: dict) -> list[str]:
    labels = node["data"].get("resource")
    if labels is None:
        return []
    if not isinstance(labels, list) or any(not isinstance(label, str) for label in labels):
        raise ValueError("resource must be an array of labels")
    return labels


def extract_points(snapshot: dict, *, whole_set: bool = False) -> dict:
    case_id, root = read_snapshot(snapshot)
    candidates = {}
    seen_ids = set()
    for path, node in walk(root["children"]):
        data = node["data"]
        node_id = data.get("id")
        if node_id is not None:
            if not isinstance(node_id, str) or not node_id or node_id in seen_ids:
                raise ValueError(f"{case_id}/{path}: invalid or duplicate id")
            seen_ids.add(node_id)
        if "测试点" not in resources(node):
            continue
        priority = data.get("priority")
        explicit_p0 = type(priority) is int and priority == 1
        if not (explicit_p0 or (whole_set and priority is None)):
            continue
        key = f"{case_id}#{node_id}" if node_id else f"{case_id}/path/{path}"
        candidates[key] = {
            "caseId": case_id, "path": path, "nodeId": node_id, "priority": priority,
            "basis": "marked-p0" if explicit_p0 else "whole-set", "node": node,
        }
    return candidates


def check_mapping(candidates: dict, desired: list, dispositions: dict) -> dict:
    missing = candidates.keys() - dispositions.keys()
    extra = dispositions.keys() - candidates.keys()
    if missing or extra:
        raise ValueError(f"source mapping mismatch, missing: {sorted(missing)}, extra: {sorted(extra)}")
    points = set()
    placeholder_issues = {}
    for path, node in walk(desired):
        node_fields(node)
        if "测试点" in resources(node):
            priority = node["data"].get("priority")
            if type(priority) is not int or priority != 1:
                raise ValueError(f"{path}: output test point must have priority=1")
            issues = _check_point(path, node)
            if issues:
                placeholder_issues[path] = issues
            points.add(path)
    if placeholder_issues:
        details = "\n".join(issue for issues in placeholder_issues.values() for issue in issues)
        raise ValueError(f"{len(placeholder_issues)} 个测试点的预期结果含占位断言\n{details}")
    mapped = set()
    excluded = 0
    for key, entry in dispositions.items():
        if isinstance(entry, dict) and entry.keys() == {"target"} and isinstance(entry["target"], str):
            if entry["target"] not in points:
                raise ValueError(f"{key}: unknown target path {entry['target']}")
            mapped.add(entry["target"])
        elif isinstance(entry, dict) and entry.keys() == {"reason"} and isinstance(entry["reason"], str) and entry["reason"].strip():
            excluded += 1
        else:
            raise ValueError(f"{key}: expected a target path or an exclusion reason")
    if points - mapped:
        raise ValueError(f"output test points without sources: {sorted(points - mapped)}")
    return {"candidates": len(candidates), "testPoints": len(points), "excluded": excluded}


def _check_point(path: str, point: dict) -> list[str]:
    steps = []
    issues = []
    for position, branch in walk(point.get("children", [])):
        labels = resources(branch)
        if "测试点" in labels or "场景" in labels:
            raise ValueError(f"{path}: a test point cannot contain a scenario or test point")
        if "执行步骤" in labels:
            steps.append(branch)
        if "预期结果" in labels:
            text = node_fields(branch)["text"]
            for phrase in EXPECTED_RESULT_PLACEHOLDERS:
                if phrase in text:
                    issues.append(f"{path}.{position} «{phrase}»")
    if not steps or any(
        not any("预期结果" in resources(child) for _, child in walk(step.get("children", [])))
        for step in steps
    ):
        raise ValueError(f"{path}: 测试点需要执行步骤以及对应的预期结果")
    return issues


def node_fields(node: dict) -> dict:
    data = node["data"]
    fields = {field: data[field] for field in WRITE_FIELDS if data.get(field) is not None}
    fields["resource"] = resources(node)
    if not isinstance(fields.get("text"), str) or not fields["text"].strip():
        raise ValueError("node text must be nonempty")
    if "priority" in fields and type(fields["priority"]) is not int:
        raise ValueError("priority must be an integer")
    return fields


def difference(expected: list, observed: list, path: str = "", *, original_ids=None) -> tuple[int, str]:
    """Return the number of matching nodes and the first differing path and field."""
    matched = 0
    for index, (left, right) in enumerate(zip(expected, observed), 1):
        position = f"{path}.{index}" if path else str(index)
        left_data, right_data = left["data"], right["data"]
        if original_ids is not None:
            expected_id, actual_id = left_data.get("id"), right_data.get("id")
            if expected_id is not None and actual_id != expected_id:
                return matched, f"{position}: id changed"
            if expected_id is None and actual_id in original_ids:
                return matched, f"{position}: expected a newly assigned id"
        left_fields, right_fields = node_fields(left), node_fields(right)
        for field in CHECK_FIELDS:
            if left_fields.get(field) != right_fields.get(field):
                return matched, f"{position}: {field} differs"
        count, error = difference(left.get("children", []), right.get("children", []), position,
                                  original_ids=original_ids)
        matched += count + 1
        if error:
            return matched, error
    if len(expected) != len(observed):
        return matched, f"{path or 'root'}: expected {len(expected)} children, got {len(observed)}"
    return matched, ""


def check_readback(expected: list, observed: list) -> dict:
    expected_nodes = list(walk(expected))
    observed_nodes = list(walk(observed))
    _, error = difference(expected, observed)
    if error:
        raise ValueError(error)
    return {
        "nodes": len(expected_nodes),
        "testPoints": sum("测试点" in resources(node) for _, node in expected_nodes),
        "sourceDescDifferences": sum(
            left["data"].get("sourceDesc") != right["data"].get("sourceDesc")
            for (_, left), (_, right) in zip(expected_nodes, observed_nodes)
        ),
    }
