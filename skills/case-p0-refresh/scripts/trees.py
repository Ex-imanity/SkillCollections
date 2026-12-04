"""Compare the business fields of exported Banshan node trees."""

import json
import re
from collections.abc import Iterator

WRITE_FIELDS = ("text", "resource", "priority", "note", "hyperLink", "hyperLinkTitle", "progress", "sourceDesc")
CHECK_FIELDS = tuple(field for field in WRITE_FIELDS if field != "sourceDesc")
EXPECTED_RESULT_PLACEHOLDERS = (
    "线上实际落位待回读",
    "以线上配置为准",
    "按配置验收",
    "按实际配置",
    "按后台配置",
    "以线上为准",
    "以实际为准",
)
STATUS_PLACEHOLDERS = ("待回读", "待补充", "待确认", "待核实")
QUOTED_LITERAL_PATTERN = r'(?:「[^」\n]+」|『[^』\n]+』|“[^”\n]+”|"[^"\n]+"|`[^`\n]+`)'
DISPLAY_LITERAL_RE = re.compile(
    rf'(?:(?:显示|展示|呈现|返回|提示|点击|选择|切换[到至]?|进入)为?|文案[为是]|状态[为是])\s*[:：=]?\s*{QUOTED_LITERAL_PATTERN}'
    rf'|{QUOTED_LITERAL_PATTERN}\s*(?:状态|标签页?|tab|Tab|列表|按钮|入口|分组|筛选)'
)
ASCII_PLACEHOLDER_RE = re.compile(r"\b(?:TBD|TODO)\b", re.IGNORECASE)
SCENE_RE = re.compile(r"^#{1,6}\s*场景\s*(\d{1,6}(?:\.\d{1,6})*)\s*[:：]\s*(.+?)\s*$")
POINT_RE = re.compile(r"^#{1,6}\s*测试点\s*(\d{1,6}(?:\.\d{1,6})*)\s*[:：]\s*(.+?)\s*$")
PRECOND_RE = re.compile(r"^(?:#{1,6}\s*)?\*{0,2}\s*前置条件\s*\*{0,2}\s*[:：]?\s*$")
STEPS_RE = re.compile(r"^(?:#{1,6}\s*)?\*{0,2}\s*执行步骤\s*\*{0,2}\s*[:：]?\s*$")
RESULTS_RE = re.compile(r"^(?:#{1,6}\s*)?\*{0,2}\s*预期结果\s*\*{0,2}\s*[:：]?\s*$")
HR_RE = re.compile(r"^[-*_]{3,}$")
TITLE_PRIORITY_RE = re.compile(
    r"(?:[（(]\s*(P[012])\s*[）)]|[\[【]\s*(P[012])\s*[\]】]|\s+(P[012])\s*$)",
    re.IGNORECASE,
)
META_NODE_FIELDS = ("note", "hyperLink", "hyperLinkTitle", "sourceDesc", "priority")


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


def _find_placeholders(text: str) -> list[str]:
    matched = [phrase for phrase in EXPECTED_RESULT_PLACEHOLDERS if phrase in text]
    unquoted = DISPLAY_LITERAL_RE.sub(" ", text)
    for phrase in STATUS_PLACEHOLDERS:
        if phrase in unquoted and not any(phrase in existing for existing in matched):
            matched.append(phrase)
    for hit in ASCII_PLACEHOLDER_RE.finditer(unquoted):
        token = hit.group(0).upper()
        if token not in matched:
            matched.append(token)
    return matched


def _extract_targets(key: str, entry: dict) -> list[str] | None:
    has_target = "target" in entry
    has_targets = "targets" in entry
    if has_target and has_targets:
        raise ValueError(f"{key}: specify either target or targets, not both")
    if has_target:
        target = entry["target"]
        if not isinstance(target, str) or not target.strip():
            raise ValueError(f"{key}: target must be a nonempty path string")
        return [target]
    if has_targets:
        targets = entry["targets"]
        if (not isinstance(targets, list) or not targets
                or any(not isinstance(item, str) or not item.strip() for item in targets)
                or len(set(targets)) != len(targets)):
            raise ValueError(f"{key}: targets must be a nonempty list of unique path strings")
        return targets
    return None


def check_mapping(candidates: dict, desired: list, dispositions: dict, *,
                  allow_local_supplements: bool = False) -> dict:
    if not isinstance(dispositions, dict):
        raise ValueError("source mapping must be a JSON object")
    missing = candidates.keys() - dispositions.keys()
    raw_extra = dispositions.keys() - candidates.keys()
    supplements_keys = {key for key in raw_extra if isinstance(key, str) and key.startswith("local:") and key[6:].strip()}
    if supplements_keys and not allow_local_supplements:
        raise ValueError(f"local supplements require explicit scope approval: {sorted(supplements_keys)}")
    extra = raw_extra - supplements_keys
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
    warnings = [issue for issues in placeholder_issues.values() for issue in issues]
    if placeholder_issues:
        details = "\n".join(warnings)
        raise ValueError(f"{len(placeholder_issues)} 个测试点的预期结果含占位断言\n{details}")
    mapped = set()
    excluded = 0
    for key, entry in dispositions.items():
        if not isinstance(entry, dict):
            raise ValueError(f"{key}: expected a mapping object")
        if key in supplements_keys:
            allowed_keys = {"target", "source"} if "target" in entry else {"targets", "source"}
            source = entry.get("source")
            if entry.keys() != allowed_keys or not isinstance(source, str) or not source.strip():
                raise ValueError(f"{key}: local supplement requires source and target/targets")
            targets = _extract_targets(key, entry)
            for target in targets:
                if target not in points:
                    raise ValueError(f"{key}: unknown target path {target}")
                mapped.add(target)
        elif entry.keys() in ({"target"}, {"targets"}):
            targets = _extract_targets(key, entry)
            for target in targets:
                if target not in points:
                    raise ValueError(f"{key}: unknown target path {target}")
                mapped.add(target)
        elif entry.keys() == {"reason"} and isinstance(entry["reason"], str) and entry["reason"].strip():
            excluded += 1
        else:
            raise ValueError(f"{key}: expected a target path, targets list, or an exclusion reason")
    if points - mapped:
        raise ValueError(f"output test points without sources: {sorted(points - mapped)}")
    return {
        "candidates": len(candidates),
        "testPoints": len(points),
        "excluded": excluded,
        "supplements": len(supplements_keys),
    }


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
            for phrase in _find_placeholders(text):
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
            if (field == "progress" and "progress" not in left_fields
                    and (original_ids is None or left_data.get("id") is None)):
                continue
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


def find_children(root: dict, parent_id: str | None = None) -> list:
    if parent_id is None or parent_id == root.get("data", {}).get("id"):
        return root["children"]
    for _, node in walk(root["children"]):
        if node["data"].get("id") == parent_id:
            return node.get("children", [])
    raise ValueError(f"unknown parent id: {parent_id}")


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


def _clean_heading(text: str, *, test_point: str | None = None) -> str:
    if test_point is not None:
        for match in TITLE_PRIORITY_RE.finditer(text):
            priority = next(value for value in match.groups() if value is not None).upper()
            if priority != "P0":
                raise ValueError(f"{test_point}: 显式标为 {priority} 的测试点不能转换为 P0")
    cleaned = TITLE_PRIORITY_RE.sub(" ", text).strip()
    if not cleaned:
        raise ValueError(f"heading title became empty after cleaning: {text!r}")
    return cleaned


def _parse_number_path(raw: str) -> tuple[int, ...]:
    return tuple(int(part) for part in raw.split("."))


def _make_node(text: str, resource: list[str], **fields) -> dict:
    data = {"text": text, "resource": list(resource), "sourceDesc": "ai", **fields}
    return {"data": data, "children": []}


def _append_numbered(siblings: list, node: dict, path: tuple[int, ...], lineno: int) -> None:
    expected = (*path[:-1], len(siblings) + 1)
    if path != expected:
        label = ".".join(map(str, path))
        position = ".".join(map(str, expected))
        raise ValueError(f"第 {lineno} 行: 编号 {label} 与节点位置不一致，期望 {position}")
    siblings.append(node)


def build_tree_from_markdown(text: str, *, meta: dict | None = None) -> list:
    """Parse number-as-path full.md into a Banshan node-tree list with P0 priority."""
    if meta is not None and not isinstance(meta, dict):
        raise ValueError("meta must be a JSON object keyed by test point path")
    tree = []
    scenes = {}
    scene_kinds = {}
    points = {}
    current_point = None
    current_path = None
    section = None
    precond_lines = []
    step_lines = []
    result_lines = []

    def flush():
        nonlocal current_point, current_path, section
        if current_point is None:
            return
        steps_text = "\n".join(step_lines).strip()
        results_text = "\n".join(result_lines).strip()
        precond_text = "\n".join(precond_lines).strip()
        if not steps_text or not results_text:
            raise ValueError(f"{current_path}: 测试点缺少执行步骤或预期结果")
        result_node = _make_node(results_text, ["预期结果"])
        step_node = _make_node(steps_text, ["执行步骤"])
        step_node["children"].append(result_node)
        if precond_text:
            precond_node = _make_node(precond_text, ["前置条件"])
            precond_node["children"].append(step_node)
            current_point["children"].append(precond_node)
        else:
            current_point["children"].append(step_node)
        precond_lines.clear()
        step_lines.clear()
        result_lines.clear()
        current_point = None
        current_path = None
        section = None

    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or HR_RE.match(line):
            continue
        scene_match = SCENE_RE.match(line)
        if scene_match:
            flush()
            path = _parse_number_path(scene_match.group(1))
            label = ".".join(map(str, path))
            if path in scenes:
                raise ValueError(f"第 {lineno} 行: 场景编号 {label} 重复")
            node = _make_node(_clean_heading(scene_match.group(2)), ["场景"])
            if len(path) == 1:
                _append_numbered(tree, node, path, lineno)
            else:
                parent_path = path[:-1]
                parent = scenes.get(parent_path)
                if parent is None:
                    raise ValueError(f"第 {lineno} 行: 场景 {label} 缺少父场景")
                if "测试点" in scene_kinds[parent_path]:
                    raise ValueError(f"第 {lineno} 行: 场景 {'.'.join(map(str, parent_path))} 不能混排子场景和测试点")
                _append_numbered(parent["children"], node, path, lineno)
                scene_kinds[parent_path].add("场景")
            scenes[path] = node
            scene_kinds[path] = set()
            continue

        point_match = POINT_RE.match(line)
        if point_match:
            flush()
            path = _parse_number_path(point_match.group(1))
            label = ".".join(map(str, path))
            if len(path) < 2 or path[:-1] not in scenes:
                raise ValueError(f"第 {lineno} 行: 测试点 {label} 缺少所属场景")
            if path in points:
                raise ValueError(f"第 {lineno} 行: 测试点编号 {label} 重复")
            parent_path = path[:-1]
            if "场景" in scene_kinds[parent_path]:
                raise ValueError(f"第 {lineno} 行: 场景 {'.'.join(map(str, parent_path))} 不能混排子场景和测试点")
            title = _clean_heading(point_match.group(2), test_point=label)
            node = _make_node(title, ["测试点"], priority=1)
            _append_numbered(scenes[parent_path]["children"], node, path, lineno)
            scene_kinds[parent_path].add("测试点")
            points[path] = node
            current_point = node
            current_path = label
            section = None
            continue

        if current_point is None:
            continue
        if PRECOND_RE.match(line):
            section = "precond"
        elif STEPS_RE.match(line):
            section = "steps"
        elif RESULTS_RE.match(line):
            section = "results"
        elif section == "precond":
            precond_lines.append(line)
        elif section == "steps":
            step_lines.append(line)
        elif section == "results":
            result_lines.append(line)

    flush()
    if not tree:
        raise ValueError("markdown did not contain any scenarios")
    if meta:
        point_by_position = {
            position: node for position, node in walk(tree) if "测试点" in resources(node)
        }
        unknown = sorted(set(meta) - set(point_by_position))
        if unknown:
            raise ValueError(f"unknown meta test point paths: {unknown}")
        for position, entry in meta.items():
            if not isinstance(entry, dict):
                raise ValueError(f"meta[{position}] must be an object")
            target = point_by_position[position]
            if "resource" in entry:
                labels = entry["resource"]
                if not isinstance(labels, list) or not all(isinstance(item, str) for item in labels) or "测试点" not in labels:
                    raise ValueError(f"meta[{position}].resource must be a label list containing '测试点'")
                target["data"]["resource"] = list(labels)
            for field in META_NODE_FIELDS:
                if field in entry and entry[field] is not None:
                    target["data"][field] = entry[field]
            priority = target["data"]["priority"]
            if type(priority) is not int or priority != 1:
                raise ValueError(f"meta[{position}].priority must be 1 (P0)")
            if "expectedResource" in entry:
                extra_labels = entry["expectedResource"]
                if not isinstance(extra_labels, list) or not all(isinstance(item, str) for item in extra_labels):
                    raise ValueError(f"meta[{position}].expectedResource must be a list of strings")
                for _, child in walk(target.get("children", [])):
                    if "预期结果" in resources(child):
                        for label in extra_labels:
                            if label not in child["data"]["resource"]:
                                child["data"]["resource"].append(label)
            node_fields(target)
    return tree
