"""Plan Banshan mutations and reconcile one fresh snapshot at a time."""

import hashlib
import json
from copy import deepcopy

if __package__:
    from .trees import CHECK_FIELDS, check_readback, difference, node_fields, read_snapshot, walk
else:
    from trees import CHECK_FIELDS, check_readback, difference, node_fields, read_snapshot, walk


def digest(payload: dict) -> str:
    serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _tree_for_write(nodes: list, *, keep_ids: bool = False) -> list:
    result = []
    for node in nodes:
        data = node_fields(node)
        if keep_ids:
            data["id"] = node["data"]["id"]
        result.append({"data": data, "children": _tree_for_write(node.get("children", []), keep_ids=keep_ids)})
    return result


def _index(nodes: list) -> dict:
    indexed = {}
    for path, node in walk(nodes):
        node_id = node["data"].get("id")
        if not isinstance(node_id, str) or not node_id or node_id in indexed:
            raise ValueError(f"{path}: missing or duplicate live node id")
        indexed[node_id] = node
    return indexed


def _own_match(old: dict, desired: dict) -> bool:
    existing_id = desired["data"].get("id")
    if existing_id is not None and existing_id != old["data"]["id"]:
        return False
    left, right = node_fields(old), node_fields(desired)
    # Execution progress is recorded by Banshan, so an omitted value reuses live state.
    return all(left.get(field) == right.get(field) for field in CHECK_FIELDS
               if field != "progress" or field in right)


def _same_subtree(old: dict, desired: dict) -> bool:
    old_children = old["children"]
    new_children = desired.get("children", [])
    return (_own_match(old, desired) and len(old_children) == len(new_children)
            and all(_same_subtree(left, right) for left, right in zip(old_children, new_children)))


def _matching_sibling(before: list, desired: dict, cursor: int, reserved_ids: set,
                      matched_before: set) -> int | None:
    desired_id = desired["data"].get("id")
    candidates = [
        index for index, old in enumerate(before)
        if index not in matched_before
        and (desired_id is not None or old["data"]["id"] not in reserved_ids)
        and _own_match(old, desired)
    ]
    if not any(index >= cursor for index in candidates):
        return None
    if len(candidates) == 1:
        return candidates[0]

    # Include earlier unmatched siblings so moving a node does not repurpose a later same-title ID.
    exact = [index for index in candidates if _same_subtree(before[index], desired)]
    if len(exact) == 1:
        return exact[0] if exact[0] >= cursor else None
    ids = [before[index]["data"]["id"] for index in candidates]
    raise ValueError(f"ambiguous sibling {desired['data']['text']!r}: supply its target node id from {ids}")


def _change_group(parent_id, before: list, after: list) -> dict:
    removed = [
        {"nodeId": node["data"]["id"], "title": node["data"]["text"], "nodes": sum(1 for _ in walk([node]))}
        for node in before
    ]
    return {"parentNodeId": parent_id, "add": _tree_for_write(after), "remove": removed}


def _changes(parent_id, before: list, desired: list) -> list[dict]:
    if len(before) == len(desired) and all(
        _same_subtree(old, updated) for old, updated in zip(before, desired)
    ):
        return []
    groups = []
    matched_before = set()
    cursor = 0
    matched_desired = 0
    reserved_ids = {node["data"]["id"] for node in desired if node["data"].get("id") is not None}
    for updated in desired:
        found = _matching_sibling(before, updated, cursor, reserved_ids, matched_before)
        if found is None:
            break
        old = before[found]
        matched_before.add(found)
        groups.extend(_changes(old["data"]["id"], old["children"], updated.get("children", [])))
        cursor = found + 1
        matched_desired += 1
    removed = [node for index, node in enumerate(before) if index not in matched_before]
    added = desired[matched_desired:]
    if removed or added:
        groups.append(_change_group(parent_id, removed, added))
    return groups


def build_plan(mode: str, snapshot: dict, desired: list, parent_id: str | None = None) -> dict:
    case_id, root = read_snapshot(snapshot)
    if not isinstance(desired, list):
        raise ValueError("desired tree must be a list")
    list(walk(desired))
    nodes = root["children"]
    indexed = _index(nodes)
    before = _tree_for_write(nodes, keep_ids=True)
    root_id = root.get("data", {}).get("id")
    if parent_id == root_id:
        parent_id = None
    if parent_id is not None and parent_id not in indexed:
        raise ValueError(f"unknown parent id: {parent_id}")
    target = nodes if parent_id is None else indexed[parent_id].get("children", [])
    target = _tree_for_write(target, keep_ids=True)
    if mode == "new":
        if parent_id is not None or nodes:
            raise ValueError("new mode requires an empty target case")
        groups = [_change_group(None, [], desired)] if desired else []
    elif mode == "append":
        groups = [_change_group(parent_id, [], desired)] if desired else []
    elif mode == "update":
        groups = _changes(parent_id, target, desired)
    else:
        raise ValueError(f"unknown writeback mode: {mode}")
    payload = {"version": 1, "caseId": case_id, "mode": mode, "parentNodeId": parent_id,
               "before": before, "groups": groups}
    return {**payload, "planId": digest(payload)}


def _batch_arguments(case_id: int, parent_id: str | None, nodes: list) -> dict:
    arguments = {"caseId": case_id, "nodeTreeList": nodes}
    if parent_id is not None:
        arguments["parentNodeId"] = parent_id
    return arguments


def next_action(plan: dict, snapshot: dict, approval: str, *, after_action: dict | None = None) -> dict:
    payload = {key: value for key, value in plan.items() if key != "planId"}
    if payload.get("version") != 1 or approval != plan.get("planId") or approval != digest(payload):
        raise ValueError("approval must match the unchanged writeback plan")
    case_id, root = read_snapshot(snapshot)
    if case_id != plan["caseId"]:
        raise ValueError("snapshot caseId differs from the approved target")

    required_step = 0
    if after_action is not None:
        steps = sum(len(group["add"]) + len(group["remove"]) for group in plan["groups"])
        if not isinstance(after_action, dict):
            raise ValueError("after-action must contain a dispatched action from this plan")
        last_step = after_action.get("step")
        required_step = after_action.get("afterStep")
        if (after_action.get("planId") != approval or after_action.get("status") != "pending"
                or type(last_step) is not int or type(required_step) is not int
                or not 0 <= last_step < required_step <= steps):
            raise ValueError("after-action must contain a dispatched action from this plan")

    observed = root["children"]
    _index(observed)
    expected = deepcopy(plan["before"])
    indexed = _index(expected)
    originals = set(indexed)
    closest = (-1, "")
    step = 0

    def pending(operation: str, arguments: dict, changes: int = 1) -> dict:
        if step < required_step:
            return {"status": "awaiting_readback", "caseId": case_id, "planId": approval,
                    "observedStep": step, "requiredStep": required_step}
        return {"status": "pending", "planId": approval, "step": step,
                "afterStep": step + changes, "operation": operation, "arguments": arguments}

    def matches() -> bool:
        nonlocal closest
        count, error = difference(expected, observed, original_ids=originals)
        if count > closest[0]:
            closest = count, error
        return not error

    for group in plan["groups"]:
        parent_id = group["parentNodeId"]
        children = expected if parent_id is None else indexed[parent_id]["children"]
        additions = group["add"]
        for index, node in enumerate(additions):
            if matches():
                remaining = additions[index:]
                return pending("batchAddNode", _batch_arguments(case_id, parent_id, remaining),
                               len(remaining))
            children.append(node)
            step += 1

        for removed in group["remove"]:
            node_id = removed["nodeId"]
            if matches():
                return pending("deleteNode", {"caseId": case_id, "nodeId": node_id})
            children.remove(indexed[node_id])
            step += 1

    if matches():
        return {"status": "verified", "caseId": case_id, "planId": approval,
                **check_readback(expected, observed)}
    raise ValueError(f"live case differs from every approved writeback state: {closest[1]}")
