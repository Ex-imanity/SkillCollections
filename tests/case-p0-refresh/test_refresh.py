import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "skills/case-p0-refresh/scripts"))

from publish import build_plan, next_action
from trees import check_mapping, check_readback, extract_points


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
        self.assertEqual({"candidates": 2, "testPoints": 1, "excluded": 1},
                         check_mapping(candidates, desired, dispositions))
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


class PublishTest(unittest.TestCase):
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
