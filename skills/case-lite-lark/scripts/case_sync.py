#!/usr/bin/env python3
"""Synchronize case-lite Markdown and Banshan without sending the tree to an agent."""

from __future__ import annotations

import argparse
import copy
import fcntl
import hashlib
import json
import os
import re
import sys
import tempfile
from contextlib import nullcontext
from pathlib import Path
from urllib.parse import urlsplit

import writeback


VERSION = 1
KINDS = {"场景", "测试点", "执行步骤", "预期结果"}
LIST_ITEM = re.compile(r"^(?:[0-9]+\.|- )")
SEPARATOR = re.compile(r"^[-*_]{3,}$")


def fingerprint(data) -> str:
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def tool_data(method, arguments, endpoint):
    response = writeback.mcp_call(method, arguments, endpoint=endpoint)
    result = response.get("result", {})
    if response.get("error") or result.get("isError"):
        raise ValueError(f"{method} 请求失败或状态未知")
    content = result.get("content", [])
    if len(content) != 1 or content[0].get("type", "text") != "text":
        raise ValueError(f"{method} 响应缺少业务结果")
    payload = json.loads(content[0]["text"])
    if payload.get("code") not in (0, 200, "0", "200") or payload.get("success") is False or payload.get("error"):
        raise ValueError(f"{method} 返回业务错误或状态未知")
    return payload.get("data")


def read_case(case_id, endpoint):
    data = tool_data("testCaseDetail", {"caseId": str(case_id)}, endpoint)
    if str(data["caseId"]) != str(case_id):
        raise ValueError("搬山响应的 caseId 与同步目标不一致")
    content = data["caseContent"]
    if content in (None, ""):
        return []
    detail = json.loads(content) if isinstance(content, str) else content
    children = detail["root"]["children"]
    if not isinstance(children, list):
        raise ValueError("用例详情缺少有效的 root.children")
    return children


def role(node):
    labels = node["data"].get("resource") or []
    if not isinstance(labels, list) or any(not isinstance(label, str) for label in labels):
        raise ValueError("节点标签格式无效")
    matches = KINDS.intersection(labels)
    if len(matches) > 1:
        raise ValueError("节点具有多个用例类型标签")
    return next(iter(matches), None)


def point_shape(children):
    if len(children) != 1 or role(children[0]) not in (None, "执行步骤"):
        return False
    results = children[0].get("children", [])
    return len(results) == 1 and role(results[0]) in (None, "预期结果") and not results[0].get("children")


def project(nodes, parent=None, depth=0):
    """Keep the ordered content representable by full.md, independent of platform metadata."""
    if not isinstance(nodes, list) or depth > writeback.MAX_HARD_DEPTH + 4:
        raise ValueError("节点子树格式不支持")
    result = []
    for node in nodes:
        data = node["data"]
        children = node.get("children", [])
        kind = role(node)
        if "前置条件" in (data.get("resource") or []):
            raise ValueError("full.md 无法表示独立的前置条件节点")
        if kind is None:
            kind = {None: "场景", "测试点": "执行步骤", "执行步骤": "预期结果"}.get(parent)
            if parent == "场景":
                # Full.md points have one step and one expected-result descendant.
                if point_shape(children):
                    kind = "测试点"
                elif children and all(role(child) in (None, "场景", "测试点") for child in children):
                    kind = "场景"
        text = data["text"]
        if kind is None:
            raise ValueError("存在无法推断类型的节点，请补齐场景、测试点或步骤标签")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("节点文本为空或无效")
        if kind in {"执行步骤", "预期结果"}:
            # Make plain portal text representable without changing its wording.
            text = "\n".join(line if LIST_ITEM.match(line) else f"- {line}" for line in text.splitlines())
        result.append({"text": text, "kind": kind, "children": project(children, kind, depth + 1)})
    return result


def parse_local(markdown):
    if markdown is None:
        return []
    parsed, errors = writeback.parse_full_md_with_errors(markdown)
    if errors or not parsed or writeback.validate_full_md(markdown, parsed, allow_empty_scenes=True):
        raise ValueError("full.md 未通过格式检查，请先运行 writeback.py --dry-run 定位问题")
    for node, _ in writeback.iter_nodes(parsed):
        if role(node) == "测试点" and not point_shape(node["children"]):
            raise ValueError("测试点需要一组执行步骤和预期结果")
    active = False
    section = False
    for line in markdown.splitlines():
        line = line.strip()
        heading = writeback.SCENE_RE.match(line) or writeback.POINT_RE.match(line)
        if heading:
            title = heading.group(2)
            if title != writeback._clean_title(title):
                raise ValueError("标题含会被写回解析器移除的优先级标记，请将优先级留在搬山字段中")
            active, section = True, False
        elif active and (writeback.STEPS_RE.match(line) or writeback.RESULTS_RE.match(line)):
            section = True
        elif active and line and not SEPARATOR.match(line) and not (section and LIST_ITEM.match(line)):
            raise ValueError("full.md 的场景正文中存在无法同步的行")
    return writeback.strip_internal_keys(parsed)


def render(nodes, current):
    if not nodes:
        raise ValueError("搬山当前为空，请先在平台重新打开用例核对")
    preamble = []
    for line in (current or "# 完整用例\n").splitlines():
        if writeback.SCENE_RE.match(line.strip()):
            break
        preamble.append(line)
    lines = ["\n".join(preamble).rstrip()]

    def add_outline(siblings, parent, path):
        for index, node in enumerate(siblings, 1):
            number = (*path, index)
            kind = node["kind"]
            if kind != "场景" and (kind != "测试点" or parent != "场景"):
                raise ValueError("搬山层级与 full.md 格式不兼容")
            heading = "#" * min(len(number) + 1, 6)
            lines.append(f"{heading} {kind}{'.'.join(map(str, number))}：{node['text']}")
            if kind == "场景":
                add_outline(node["children"], kind, number)
                continue
            steps = node["children"]
            if len(steps) != 1 or steps[0]["kind"] != "执行步骤":
                raise ValueError("测试点需要一个执行步骤节点")
            results = steps[0]["children"]
            if len(results) != 1 or results[0]["kind"] != "预期结果" or results[0]["children"]:
                raise ValueError("执行步骤需要一个叶子预期结果节点")
            lines.append(f"**执行步骤**\n{steps[0]['text']}")
            lines.append(f"**预期结果**\n{results[0]['text']}")

    add_outline(nodes, None, ())
    markdown = "\n\n".join(filter(None, lines)) + "\n"
    if project(parse_local(markdown)) != nodes:
        raise ValueError("搬山内容无法无损转换成 full.md")
    return markdown


def outline(nodes):
    return [(node["kind"], node["text"], outline(node["children"]))
            for node in nodes if node["kind"] in {"场景", "测试点"}]


def node_count(nodes):
    return sum(1 + node_count(node["children"]) for node in nodes)


def changes(local, remote):
    """Positional differences for preview. Reorders may touch several positions."""
    changed = 0
    for left, right in zip(local, remote):
        changed += (left["text"], left["kind"]) != (right["text"], right["kind"])
        changed += changes(left["children"], right["children"])
    return changed + node_count(local[len(remote):]) + node_count(remote[len(local):])


def children_at(tree, path):
    for index in path:
        tree = tree[index]["children"]
    return tree


def additions(local, remote, path=()):
    if len(local) < len(remote):
        raise ValueError("本地删除了现有节点，需要在搬山编辑后回拉")
    for index, (left, right) in enumerate(zip(local, remote)):
        if (left["kind"], left["text"]) != (right["kind"], right["text"]):
            raise ValueError("本地修改、插入或移动了现有节点，需要在搬山编辑后回拉")
        yield from additions(left["children"], right["children"], (*path, index))
    if len(local) > len(remote):
        yield path, len(remote)


def parent_id(raw, path):
    if not path:
        return None
    nodes = children_at(raw, path[:-1])
    node_id = nodes[path[-1]]["data"].get("id")
    if not isinstance(node_id, str) or not node_id:
        raise ValueError("追加目标缺少有效的搬山节点 ID")
    return node_id


def atomic_write(path, text):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as temp:
        temporary_path = Path(temp.name)
        try:
            temp.write(text)
            temp.flush()
            os.fsync(temp.fileno())
            os.replace(temporary_path, path)
        finally:
            temporary_path.unlink(missing_ok=True)


def read_local(path):
    try:
        return path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return None


def read_state(path):
    content = read_local(path)
    if content is None:
        return None
    state = json.loads(content)
    if not isinstance(state, dict) or not state:
        raise ValueError(f"同步状态文件无效，请检查 {path.name}")
    return state


def summarize_state(baseline, local_hash, remote_hash):
    if local_hash == remote_hash:
        return "in_sync"
    if baseline is None:
        return "unbound"
    if baseline == local_hash:
        return "remote_changed"
    if baseline == remote_hash:
        return "local_changed"
    return "both_changed"


def push(local_wire, remote, raw, batches, args, pending_path, plan, summary, current):
    atomic_write(pending_path, json.dumps({"plan": plan, "case_id": args.case_id}) + "\n")
    expected = copy.deepcopy(remote)
    summary["verified_batches"] = 0
    summary["pending_push"] = True
    for path, offset in batches:
        if read_local(args.full_md) != current:
            raise ValueError("推送期间本地文件已变化，请检查已写入的批次")
        target = parent_id(raw, path)
        new_nodes = children_at(local_wire, path)[offset:]
        request = {"caseId": args.case_id, "modifier": args.modifier, "nodeTreeList": new_nodes}
        if target:
            request["parentNodeId"] = target
        tool_data("batchAddNode", request, args.endpoint)
        children_at(expected, path).extend(project(new_nodes, "场景" if path else None))
        raw = read_case(args.case_id, args.endpoint)
        if project(raw) != expected:
            raise ValueError("推送后读回不一致，请检查搬山实际内容")
        summary["verified_batches"] += 1
    if read_local(args.full_md) != current:
        raise ValueError("推送期间本地文件已变化，请检查已写入的批次")


def synchronize(args, summary):
    state_dir = args.full_md.parent / "writeback"
    state_path = state_dir / "sync-state.json"
    pending_path = state_dir / "sync-pending.json"
    state = read_state(state_path)
    pending = read_state(pending_path)
    if args.case_id is None and state:
        args.case_id = state.get("case_id")
    if type(args.case_id) is not int or args.case_id <= 0:
        raise ValueError("首次同步需提供正整数 --case-id")
    summary["case_id"] = args.case_id
    summary["pending_push"] = pending is not None
    binding = {"version": VERSION, "case_id": args.case_id, "endpoint_hash": fingerprint(args.endpoint),
               "file": args.full_md.name}
    if state and (any(state.get(key) != value for key, value in binding.items())
                  or not re.fullmatch(r"[a-f0-9]{64}", state.get("content_hash", ""))):
        raise ValueError("同步基线的版本、用例、端点或文件与本次命令不匹配")
    baseline = state["content_hash"] if state else None
    current = read_local(args.full_md)
    local_wire = parse_local(current)
    local = project(local_wire)
    raw = read_case(args.case_id, args.endpoint)
    remote = project(raw)
    local_hash, remote_hash = fingerprint(local), fingerprint(remote)
    status = summarize_state(baseline, local_hash, remote_hash)
    summary.update(state=status, bound=state is not None, local_nodes=node_count(local),
                   remote_nodes=node_count(remote), changed_positions=changes(local, remote),
                   outline_changed=outline(local) != outline(remote),
                   baseline_current=baseline == local_hash == remote_hash)
    if args.action == "check":
        return
    if args.action == "bind":
        if status != "in_sync" or not local:
            raise ValueError("建立基线要求两边的用例内容已一致")
    elif status != "in_sync":
        plan = fingerprint([args.action, str(args.full_md), binding, baseline, pending,
                            current, raw, args.modifier])
        if args.action == "pull":
            rendered = render(remote, current)
        else:
            if pending is not None:
                raise ValueError("上次推送结果待核对，请先运行 check 检查搬山实际内容")
            if status != "local_changed":
                raise ValueError("推送要求已有基线，且搬山内容仍与基线一致")
            batches = list(additions(local, remote))
            for path, _ in batches:
                parent_id(raw, path)
            summary["added_nodes"] = node_count(local) - node_count(remote)
            summary["batches"] = len(batches)
            summary["parent_paths"] = [".".join(str(index + 1) for index in path) or "root"
                                       for path, _ in batches[:5]]
        summary["plan"] = plan
        if not args.apply:
            summary["result"] = "preview"
            return
        if args.apply != plan or read_local(args.full_md) != current:
            raise ValueError("同步预览已过期，请重新预览")
        if args.action == "pull":
            if current is not None:
                backup = state_dir / f"{args.full_md.stem}.before-pull-{fingerprint(current)}.md"
                if not backup.exists():
                    atomic_write(backup, current)
                summary["backup"] = str(backup)
            atomic_write(args.full_md, rendered)
        else:
            push(local_wire, remote, raw, batches, args, pending_path, plan, summary, current)
            remote_hash = local_hash
    elif not args.apply:
        return
    else:
        raise ValueError("两边已一致，请运行 bind 记录验证结果")
    atomic_write(state_path, json.dumps({**binding, "content_hash": remote_hash}, ensure_ascii=False) + "\n")
    pending_path.unlink(missing_ok=True)
    synchronized_count = summary["remote_nodes"] if args.action == "pull" else summary["local_nodes"]
    summary.update(state="in_sync", bound=True, pending_push=False, result="applied", baseline_current=True,
                   local_nodes=synchronized_count, remote_nodes=synchronized_count)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "bind", "pull", "push"))
    parser.add_argument("full_md", type=Path)
    parser.add_argument("--case-id", type=int)
    parser.add_argument("--endpoint", default=os.environ.get("BANSHAN_SYNC_ENDPOINT"),
                        help="同步用搬山端点，或设置 BANSHAN_SYNC_ENDPOINT")
    parser.add_argument("--modifier", help="推送操作人邮箱前缀")
    parser.add_argument("--apply", metavar="PLAN", help="执行由同一方向预览生成的计划")
    args = parser.parse_args(argv)
    summary = {"action": args.action, "result": "checked"}
    try:
        endpoint = urlsplit(args.endpoint or "")
        if endpoint.scheme != "https" or not endpoint.hostname or endpoint.username or endpoint.query or endpoint.fragment:
            raise ValueError("请配置无凭证、查询参数和片段的 HTTPS 同步端点")
        if args.apply and args.action not in {"pull", "push"}:
            raise ValueError("--apply 仅用于 pull 或 push")
        if args.action == "push" and not (args.modifier or "").strip():
            raise ValueError("push 需要 --modifier（操作者邮箱前缀）")
        args.full_md = args.full_md.resolve()
        mutates = args.action == "bind" or args.apply
        state_dir = args.full_md.parent / "writeback"
        if mutates:
            state_dir.mkdir(exist_ok=True)
        with (state_dir / "sync.lock").open("a") if mutates else nullcontext() as lock:
            if lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            synchronize(args, summary)
    except (ValueError, OSError, AttributeError, KeyError, TypeError) as error:
        # Decode and transport failures may contain service response text. Keep stdout compact.
        detail = str(error) if type(error) is ValueError else "无法读取、解析或写入同步所需数据"
        summary.update(result="blocked", message=detail)
        print(json.dumps(summary, ensure_ascii=False))
        return 1
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
