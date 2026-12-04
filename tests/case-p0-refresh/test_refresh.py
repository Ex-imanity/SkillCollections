import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "skills/case-p0-refresh/scripts"))

from publish import build_plan, next_action
from trees import build_tree_from_markdown, check_mapping, check_readback, extract_points


def node(text, kind, node_id=None, children=(), **fields):
    data = {"text": text, "resource": [kind], **fields}
    if node_id is not None:
        data["id"] = node_id
    return {"data": data, "children": list(children)}


def point(title, node_id=None, priority=None, tag=False):
    result = node("可观察结果", "预期结果", f"{node_id}-result" if node_id else None)
    if tag:
        result["data"]["resource"].append("参考线上配置")
    step = node("执行操作", "执行步骤", f"{node_id}-step" if node_id else None, [result])
    return node(title, "测试点", node_id, [step], priority=priority)


def scenario(title, node_id=None, *children):
    return node(title, "场景", node_id, children)


def snapshot(*roots, case_id=100):
    return {"caseId": case_id, "root": {"data": {"id": "root", "text": "根"}, "children": list(roots)}}


def assign_ids(nodes, prefix):
    result = copy.deepcopy(nodes)
    for index, item in enumerate(result, 1):
        item["data"]["id"] = f"{prefix}-{index}"
        item["children"] = assign_ids(item["children"], item["data"]["id"])
    return result


class TreeTest(unittest.TestCase):
    def test_first_build_extracts_only_marked_points(self):
        raw = snapshot(scenario("任务", "flow", point("旧", "old"), point("核心", "p0", 1),
                                point("普通", "p1", 2)))
        self.assertEqual(["100#p0"], list(extract_points(raw)))
        self.assertEqual(["100#old", "100#p0"], list(extract_points(raw, whole_set=True)))

    def test_path_fallback_and_independent_precondition_are_preserved(self):
        item = point("独立前置", priority=1)
        item["children"] = [node("已登录", "前置条件", children=item["children"])]
        extracted = extract_points(snapshot(scenario("任务", None, item)))
        self.assertEqual(item, extracted["100/path/1.1"]["node"])

    def test_mapping_requires_one_disposition_per_source_and_a_source_per_point(self):
        raw = snapshot(scenario("任务", "flow", point("核心", "p0", 1), point("旧", "stale", 1)))
        desired = [scenario("任务", None, point("核心", priority=1))]
        candidates = extract_points(raw)
        dispositions = {"100#p0": {"target": "1.1"}, "100#stale": {"reason": "入口已下线"}}
        self.assertEqual(
            {
                "candidates": 2,
                "testPoints": 1,
                "excluded": 1,
                "supplements": 0,
            },
            check_mapping(candidates, desired, dispositions),
        )
        with self.assertRaisesRegex(ValueError, "100#stale"):
            check_mapping(candidates, desired, {"100#p0": {"target": "1.1"}})

    def test_readback_detects_metadata_loss_and_tolerates_source_rewrite(self):
        expected = [scenario("任务", None, point("核心", priority=1, tag=True))]
        observed = assign_ids(expected, "new")
        observed[0]["data"]["sourceDesc"] = "manual"
        self.assertEqual({"nodes": 4, "testPoints": 1, "sourceDescDifferences": 1},
                         check_readback(expected, observed))
        observed[0]["children"][0]["children"][0]["children"][0]["data"]["resource"].pop()
        with self.assertRaisesRegex(ValueError, r"1\.1\.1\.1.*resource"):
            check_readback(expected, observed)

    def test_mapping_checks_steps_and_results_on_each_output_point(self):
        original = point("核心", "p0", 1)
        candidates = extract_points(snapshot(scenario("任务", "flow", original)))
        incomplete = [scenario("重排", None, node("核心", "测试点", priority=1))]
        with self.assertRaisesRegex(ValueError, r"1\.1.*执行步骤.*预期结果"):
            check_mapping(candidates, incomplete, {"100#p0": {"target": "1.1"}})

    def test_mapping_reports_all_output_points_with_known_placeholders(self):
        first = point("入口", "entry", 1)
        second = point("通知", "message", 1)
        first["children"][0]["children"][0]["data"]["text"] = "工具按配置验收"
        second["children"][0]["children"][0]["data"]["text"] = "线上实际落位待回读"
        original = [scenario("任务", "flow", first, second)]
        candidates = extract_points(snapshot(*original))
        mapping = {"100#entry": {"target": "1.1"}, "100#message": {"target": "1.2"}}
        with self.assertRaises(ValueError) as error:
            check_mapping(candidates, original, mapping)
        for value in ("2 个测试点", "1.1.1.1", "1.2.1.1", "按配置验收", "线上实际落位待回读"):
            self.assertIn(value, str(error.exception))

    def test_mapping_accepts_concrete_expected_result_and_configuration_resource(self):
        original = point("入口", "entry", 1, tag=True)
        expected = copy.deepcopy(original)
        expected["children"][0]["children"][0]["data"]["text"] = "按钮显示「开始」，点击进入录入页。"
        expected["data"]["note"] = "原用例写了「按配置验收」，已核对上线文案。"
        candidates = extract_points(snapshot(scenario("任务", "flow", original)))
        tree = [scenario("任务", None, expected)]
        self.assertEqual(1, check_mapping(candidates, tree, {"100#entry": {"target": "1.1"}})["testPoints"])

    def test_mapping_supports_one_to_many_split_and_local_supplements(self):
        raw = snapshot(scenario("任务", "flow", point("综合", "p0", 1)))
        candidates = extract_points(raw)
        desired = [scenario("任务", None, point("拆分子项一", priority=1), point("拆分子项二", priority=1),
                            point("本地补充", priority=1))]
        dispositions = {
            "100#p0": {"targets": ["1.1", "1.2"]},
            "local:combo-1": {"target": "1.3", "source": "本地补充用例：多操作组合"},
        }
        with self.assertRaisesRegex(ValueError, "local:combo-1"):
            check_mapping(candidates, desired, dispositions)
        summary = check_mapping(candidates, desired, dispositions, allow_local_supplements=True)
        self.assertEqual(1, summary["candidates"])
        self.assertEqual(3, summary["testPoints"])
        self.assertEqual(0, summary["excluded"])
        self.assertEqual(1, summary["supplements"])

        with self.assertRaisesRegex(ValueError, "100#typo"):
            check_mapping(candidates, desired, {**dispositions, "100#typo": {"reason": "误拼"}},
                          allow_local_supplements=True)
        with self.assertRaisesRegex(ValueError, "100#p0"):
            check_mapping(candidates, desired, {"100#p0": {"targets": []},
                                                "local:combo-1": {"target": "1.3", "source": "补充"}},
                          allow_local_supplements=True)
        with self.assertRaisesRegex(ValueError, "local:combo-1"):
            check_mapping(candidates, desired, {"100#p0": {"targets": ["1.1", "1.2"]},
                                                "local:combo-1": {"target": "1.3"}},
                          allow_local_supplements=True)

    def test_mapping_detects_general_placeholders(self):
        first = point("配置项", "cfg", 1)
        second = point("待补项", "todo", 1)
        third = point("回读项", "readback", 1)
        first["children"][0]["children"][0]["data"]["text"] = "具体顺序以线上为准，待确认后补充"
        second["children"][0]["children"][0]["data"]["text"] = "文案 TBD（非 TODO_LIST 误匹配）"
        third["children"][0]["children"][0]["data"]["text"] = "线上实际落位待回读"
        tree = [scenario("任务", "flow", first, second, third)]
        candidates = extract_points(snapshot(*tree))
        mapping = {"100#cfg": {"target": "1.1"}, "100#todo": {"target": "1.2"}, "100#readback": {"target": "1.3"}}

        with self.assertRaises(ValueError) as error:
            check_mapping(candidates, tree, mapping)
        message = str(error.exception)
        for token in ("3 个测试点", "以线上为准", "待确认", "TBD", "线上实际落位待回读"):
            self.assertIn(token, message)
        # Should not double-report subsumed "待回读" when "线上实际落位待回读" already matched on the same node.
        self.assertNotIn("«待回读»", message)

    def test_mapping_allows_displayed_pending_status_but_rejects_open_assertion(self):
        expected = point("申请", "p0", 1)
        result = expected["children"][0]["children"][0]["data"]
        result["text"] = "列表显示「待确认」状态，页面显示为「待确认」状态，点击「待确认」标签页可查看详情"
        tree = [scenario("任务", "flow", expected)]
        candidates = extract_points(snapshot(*tree))
        mapping = {"100#p0": {"target": "1.1"}}
        self.assertEqual(1, check_mapping(candidates, tree, mapping)["testPoints"])
        result["text"] += "\n跳转结果「待确认」，最终按配置验收"
        with self.assertRaises(ValueError) as error:
            check_mapping(candidates, tree, mapping)
        self.assertIn("«待确认»", str(error.exception))
        self.assertIn("«按配置验收»", str(error.exception))

    def test_readback_ignores_live_progress_when_expected_omits_it(self):
        expected = [scenario("任务", None, point("核心", priority=1))]
        observed = assign_ids(expected, "live")
        observed[0]["children"][0]["data"]["progress"] = 1
        self.assertEqual(1, check_readback(expected, observed)["testPoints"])

        expected_with_progress = copy.deepcopy(expected)
        expected_with_progress[0]["children"][0]["data"]["progress"] = 5
        with self.assertRaisesRegex(ValueError, r"1\.1.*progress"):
            check_readback(expected_with_progress, observed)

    def test_build_tree_from_markdown_with_nested_scenarios_precond_and_meta(self):
        md = """# 回归稿

## 场景1：主链路
### 场景1.1：子场景

#### 测试点1.1.1：带前置条件
#### 前置条件
已登录目标账号
#### 执行步骤
1. 点击入口
#### 预期结果
1. 展示目标页面

#### 测试点1.1.2：标准加粗写法

**执行步骤**
1. 发送问题

**预期结果**
1. 返回确定答案
"""
        meta = {
            "1.1.1": {"resource": ["测试点", "逻辑"], "note": "已核对源码"},
            "1.1.2": {"expectedResource": ["参考线上配置"]},
        }
        tree = build_tree_from_markdown(md, meta=meta)
        self.assertEqual(1, len(tree))
        sub = tree[0]["children"][0]
        self.assertEqual(["场景"], sub["data"]["resource"])
        first, second = sub["children"]
        self.assertEqual(1, first["data"]["priority"])
        self.assertEqual(["测试点", "逻辑"], first["data"]["resource"])
        self.assertEqual("已核对源码", first["data"]["note"])
        self.assertEqual(["前置条件"], first["children"][0]["data"]["resource"])
        self.assertEqual(["执行步骤"], first["children"][0]["children"][0]["data"]["resource"])
        self.assertEqual(["预期结果", "参考线上配置"],
                         second["children"][0]["children"][0]["data"]["resource"])

        with self.assertRaisesRegex(ValueError, "9.9.9"):
            build_tree_from_markdown(md, meta={"9.9.9": {"note": "不存在"}})

    def test_build_tree_requires_numbering_to_match_node_paths(self):
        step = "\n**执行步骤**\n1. 提交\n**预期结果**\n1. 显示结果\n"
        for md, expected_path in (
            ("## 场景2：订单\n### 测试点2.1：编辑" + step, "1"),
            ("## 场景1：订单\n### 场景1.2：修改\n#### 测试点1.2.1：编辑" + step, "1.1"),
            ("## 场景1：订单\n### 测试点1.2：编辑" + step + "### 测试点1.1：新增" + step, "1.1"),
            ("## 场景1：订单\n### 测试点1.1：编辑" + step + "### 测试点1.3：新增" + step, "1.2"),
        ):
            with self.subTest(md=md), self.assertRaisesRegex(ValueError, f"期望 {expected_path}"):
                build_tree_from_markdown(md)

    def test_build_tree_rejects_explicit_non_p0_heading_or_metadata(self):
        draft = "## 场景1：订单\n### 测试点1.1：{}\n**执行步骤**\n1. 提交\n**预期结果**\n1. 显示结果"
        for title in ("确认 (P1)", "确认 P2", "[P1] 确认", "确认 [P1]", "确认 【P2】"):
            with self.subTest(title=title), self.assertRaisesRegex(ValueError, r"1\.1.*P[12]"):
                build_tree_from_markdown(draft.format(title))
        with self.assertRaisesRegex(ValueError, r"1\.1.*priority"):
            build_tree_from_markdown(draft.format("确认"), meta={"1.1": {"priority": 2}})


class PublishTest(unittest.TestCase):
    def test_writeback_detects_progress_added_after_plan_approval(self):
        old = snapshot(scenario("任务", "flow", point("将被移除", "obsolete", 1)))
        plan = build_plan("update", old, [], "flow")
        self.assertEqual("deleteNode", next_action(plan, old, plan["planId"])["operation"])
        changed = copy.deepcopy(old)
        changed["root"]["children"][0]["children"][0]["data"]["progress"] = 1
        with self.assertRaisesRegex(ValueError, r"1\.1.*progress"):
            next_action(plan, changed, plan["planId"])

    def test_update_with_duplicate_titles_keeps_the_exact_subtree_id(self):
        search = point("打开详情", "search", 1)
        notice = point("打开详情", "notice", 1)
        search["children"][0]["data"]["text"] = "从搜索页打开"
        notice["children"][0]["data"]["text"] = "从通知页打开"
        old = snapshot(scenario("任务", "flow", point("已下线", "obsolete", 1), search, notice))
        desired = point("打开详情", priority=1)
        desired["children"][0]["data"]["text"] = "从通知页打开"
        plan = build_plan("update", old, [desired], "flow")
        self.assertEqual(1, len(plan["groups"]))
        self.assertEqual(["obsolete", "search"], [item["nodeId"] for item in plan["groups"][0]["remove"]])
        self.assertEqual([], plan["groups"][0]["add"])

    def test_update_with_duplicate_titles_edits_second_after_first_matches(self):
        search = point("打开详情", "search", 1)
        notice = point("打开详情", "notice", 1)
        search["children"][0]["data"]["text"] = "从搜索页打开"
        notice["children"][0]["data"]["text"] = "从通知页打开"
        old = snapshot(scenario("任务", "flow", search, notice))

        keep_search = point("打开详情", priority=1)
        keep_search["children"][0]["data"]["text"] = "从搜索页打开"
        edit_notice = point("打开详情", priority=1)
        edit_notice["children"][0]["data"]["text"] = "从通知页进入详情"

        plan = build_plan("update", old, [keep_search, edit_notice], "flow")
        self.assertEqual(1, len(plan["groups"]))
        self.assertEqual("notice", plan["groups"][0]["parentNodeId"])
        self.assertEqual(["notice-step"], [item["nodeId"] for item in plan["groups"][0]["remove"]])
        self.assertEqual(["从通知页进入详情"], [item["data"]["text"] for item in plan["groups"][0]["add"]])

    def test_update_requires_an_id_to_disambiguate_identical_candidates(self):
        old = snapshot(scenario("任务", "flow", point("打开详情", "search", 1),
                                point("打开详情", "notice", 1)))
        desired = point("打开详情", priority=1)
        with self.assertRaisesRegex(ValueError, "ambiguous.*search.*notice"):
            build_plan("update", old, [desired], "flow")
        desired["data"]["id"] = "notice"
        plan = build_plan("update", old, [desired], "flow")
        self.assertEqual(["search"], [item["nodeId"] for item in plan["groups"][0]["remove"]])

    def test_new_rejects_nonempty_target_and_accepts_created_empty_set(self):
        desired = [scenario("任务", None, point("核心", priority=1))]
        with self.assertRaisesRegex(ValueError, "empty"):
            build_plan("new", snapshot(scenario("既有", "existing")), desired)
        plan = build_plan("new", snapshot(), desired)
        action = next_action(plan, snapshot(), plan["planId"])
        self.assertEqual("batchAddNode", action["operation"])
        self.assertNotIn("parentNodeId", action["arguments"])
        observed = snapshot(*assign_ids(desired, "new"))
        self.assertEqual("verified", next_action(plan, observed, plan["planId"])["status"])

    def test_append_resumes_remaining_children_under_the_exact_parent(self):
        old = snapshot(scenario("任务", "flow", point("已整理", "original", 1)),
                       scenario("任务", "other", point("别处", "unrelated", 1)))
        desired = [point("增量一", priority=1), point("增量二", priority=1)]
        plan = build_plan("append", old, desired, "flow")
        observed = copy.deepcopy(old)
        observed["root"]["children"][0]["children"].extend(assign_ids(desired[:1], "new"))
        action = next_action(plan, observed, plan["planId"])
        self.assertEqual("batchAddNode", action["operation"])
        self.assertEqual("flow", action["arguments"]["parentNodeId"])
        self.assertEqual(["增量二"], [n["data"]["text"] for n in action["arguments"]["nodeTreeList"]])
        observed["root"]["children"][0]["children"].extend(assign_ids(desired[1:], "second"))
        self.assertEqual("verified", next_action(plan, observed, plan["planId"])["status"])

    def test_update_keeps_ancestor_and_other_branches_and_previews_suffix_rebuild(self):
        old = snapshot(scenario("任务", "flow", point("保留", "keep", 1),
                                point("待改", "update", 1), point("后续", "after", 1)),
                       scenario("独立任务", "other", point("保留", "unrelated", 1)))
        desired = [scenario("任务", None, point("保留", priority=1), point("已改", priority=1),
                            point("后续", priority=1)),
                   scenario("独立任务", None, point("保留", priority=1))]
        plan = build_plan("update", old, desired)
        self.assertEqual("flow", plan["groups"][0]["parentNodeId"])
        self.assertEqual(["update", "after"], [n["nodeId"] for n in plan["groups"][0]["remove"]])
        addition = next_action(plan, old, plan["planId"])
        observed = copy.deepcopy(old)
        children = observed["root"]["children"][0]["children"]
        children.extend(assign_ids(addition["arguments"]["nodeTreeList"], "new"))
        self.assertEqual("update", next_action(plan, observed, plan["planId"])["arguments"]["nodeId"])
        del children[1]
        self.assertEqual("after", next_action(plan, observed, plan["planId"])["arguments"]["nodeId"])
        del children[1]
        self.assertEqual("verified", next_action(plan, observed, plan["planId"])["status"])
        observed["root"]["children"][1]["data"]["id"] = "replacement"
        with self.assertRaisesRegex(ValueError, "id"):
            next_action(plan, observed, plan["planId"])

    def test_refuses_wrong_case_unexpected_changes_and_stale_approval(self):
        current = snapshot(scenario("任务", "flow"))
        plan = build_plan("append", current, [point("新增", priority=1)], "flow")
        with self.assertRaisesRegex(ValueError, "approval"):
            next_action(plan, current, "invalid")
        with self.assertRaisesRegex(ValueError, "caseId"):
            next_action(plan, snapshot(case_id=200), plan["planId"])
        current["root"]["children"][0]["data"]["text"] = "他人并行修改"
        with self.assertRaisesRegex(ValueError, "1.*text"):
            next_action(plan, current, plan["planId"])

    def test_update_of_identical_tree_is_noop(self):
        current = snapshot(scenario("任务", "flow", point("保留", "keep", 1)))
        desired = [scenario("任务", None, point("保留", priority=1))]
        plan = build_plan("update", current, desired)
        self.assertEqual([], plan["groups"])
        self.assertEqual("verified", next_action(plan, current, plan["planId"])["status"])

    def test_dispatched_append_waits_for_the_whole_batch(self):
        current = snapshot(scenario("任务", "flow"))
        desired = [point("新增一", priority=1), point("新增二", priority=1)]
        plan = build_plan("append", current, desired, "flow")
        approved = plan["planId"]
        sent = next_action(plan, current, approved)
        waiting = next_action(plan, current, approved, after_action=sent)
        self.assertEqual("awaiting_readback", waiting["status"])
        self.assertNotIn("arguments", waiting)
        self.assertEqual("batchAddNode", sent["operation"])

        observed = copy.deepcopy(current)
        children = observed["root"]["children"][0]["children"]
        children.extend(assign_ids(desired[:1], "written"))
        self.assertEqual("awaiting_readback", next_action(plan, observed, approved, after_action=sent)["status"])
        # Resume a confirmed partial write only after the original request is resolved.
        remaining = next_action(plan, observed, approved)
        self.assertEqual("batchAddNode", remaining["operation"])
        self.assertEqual(1, len(remaining["arguments"]["nodeTreeList"]))
        children.extend(assign_ids(desired[1:], "later"))
        self.assertEqual("verified", next_action(plan, observed, approved, after_action=remaining)["status"])

    def test_older_snapshot_cannot_rewind_after_a_dispatched_delete(self):
        before = snapshot(scenario("旧场景", "old", point("原步骤", "p0", 1)))
        desired = [scenario("新场景", None, point("新步骤", priority=1))]
        plan = build_plan("update", before, desired)
        approved = plan["planId"]
        staged = copy.deepcopy(before)
        staged["root"]["children"].extend(assign_ids(desired, "new"))
        sent = next_action(plan, staged, approved)
        self.assertEqual("deleteNode", sent["operation"])
        waiting = next_action(plan, before, approved, after_action=sent)
        self.assertEqual("awaiting_readback", waiting["status"])
        self.assertNotIn("operation", waiting)
        with self.assertRaisesRegex(ValueError, "after-action"):
            next_action(plan, staged, approved, after_action={**sent, "step": 999})

    def test_update_middle_delete_preserves_following_sibling_ids(self):
        old = snapshot(scenario("任务", "flow", point("P1", "p1", 1), point("P2", "p2", 1),
                                point("P3", "p3", 1), point("P4", "p4", 1)))
        desired = [scenario("任务", None, point("P1", priority=1), point("P3", priority=1),
                            point("P4", priority=1))]
        plan = build_plan("update", old, desired)
        self.assertEqual(1, len(plan["groups"]))
        self.assertEqual("flow", plan["groups"][0]["parentNodeId"])
        self.assertEqual([], plan["groups"][0]["add"])
        self.assertEqual(["p2"], [item["nodeId"] for item in plan["groups"][0]["remove"]])

        step1 = next_action(plan, old, plan["planId"])
        self.assertEqual("deleteNode", step1["operation"])
        self.assertEqual("p2", step1["arguments"]["nodeId"])
        after = copy.deepcopy(old)
        del after["root"]["children"][0]["children"][1]
        self.assertEqual("verified", next_action(plan, after, plan["planId"], after_action=step1)["status"])

    def test_update_middle_delete_with_child_edit_and_tail_append_keeps_ids(self):
        p3_old = point("P3", "p3", 1)
        p3_new = copy.deepcopy(p3_old)
        p3_new["children"][0]["children"][0]["data"]["text"] = "更新后的结果"
        old = snapshot(scenario("任务", "flow", point("P1", "p1", 1), point("P2", "p2", 1),
                                p3_old, point("P4", "p4", 1)))
        desired = [scenario("任务", None, point("P1", priority=1), p3_new,
                            point("P4", priority=1), point("P5", priority=1))]
        plan = build_plan("update", old, desired)
        parents = [group["parentNodeId"] for group in plan["groups"]]
        self.assertEqual(["p3-step", "flow"], parents)
        self.assertEqual(["p2"], [item["nodeId"] for item in plan["groups"][1]["remove"]])
        self.assertEqual(["P5"], [item["data"]["text"] for item in plan["groups"][1]["add"]])

        observed = copy.deepcopy(old)
        step1 = next_action(plan, observed, plan["planId"])
        self.assertEqual("batchAddNode", step1["operation"])
        self.assertEqual("p3-step", step1["arguments"]["parentNodeId"])
        observed["root"]["children"][0]["children"][2]["children"][0]["children"].extend(
            assign_ids(step1["arguments"]["nodeTreeList"], "res-new"))

        step2 = next_action(plan, observed, plan["planId"], after_action=step1)
        self.assertEqual("deleteNode", step2["operation"])
        self.assertEqual("p3-result", step2["arguments"]["nodeId"])
        del observed["root"]["children"][0]["children"][2]["children"][0]["children"][0]

        step3 = next_action(plan, observed, plan["planId"], after_action=step2)
        self.assertEqual("batchAddNode", step3["operation"])
        self.assertEqual("flow", step3["arguments"]["parentNodeId"])
        observed["root"]["children"][0]["children"].extend(
            assign_ids(step3["arguments"]["nodeTreeList"], "tail-new"))

        step4 = next_action(plan, observed, plan["planId"], after_action=step3)
        self.assertEqual("deleteNode", step4["operation"])
        self.assertEqual("p2", step4["arguments"]["nodeId"])
        del observed["root"]["children"][0]["children"][1]

        self.assertEqual("verified", next_action(plan, observed, plan["planId"], after_action=step4)["status"])

    def test_update_reorder_preserves_matched_node_id(self):
        old = snapshot(scenario("任务", "flow", point("A", "a", 1), point("B", "b", 1)))
        desired = [scenario("任务", None, point("B", priority=1), point("A", priority=1))]
        plan = build_plan("update", old, desired)
        self.assertEqual(["a"], [item["nodeId"] for item in plan["groups"][0]["remove"]])
        self.assertEqual(["A"], [item["data"]["text"] for item in plan["groups"][0]["add"]])
        observed = copy.deepcopy(old)
        step1 = next_action(plan, observed, plan["planId"])
        observed["root"]["children"][0]["children"].extend(assign_ids(step1["arguments"]["nodeTreeList"], "re"))
        step2 = next_action(plan, observed, plan["planId"], after_action=step1)
        self.assertEqual("a", step2["arguments"]["nodeId"])
        del observed["root"]["children"][0]["children"][0]
        self.assertEqual("verified", next_action(plan, observed, plan["planId"], after_action=step2)["status"])
