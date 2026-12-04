import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_refresh import assign_ids, point, scenario, snapshot

SKILL = Path(__file__).resolve().parents[2] / "skills/case-p0-refresh"


class StandaloneTest(unittest.TestCase):
    def test_commands_run_from_a_copied_skill(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            shutil.copytree(SKILL, target / SKILL.name)
            cli = target / SKILL.name / "scripts/p0_refresh.py"

            def save(name, value):
                (target / name).write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")

            def run(*arguments):
                result = subprocess.run([sys.executable, "-E", "-B", str(cli), *arguments], cwd=target,
                                        text=True, capture_output=True, check=False)
                self.assertEqual(0, result.returncode, result.stderr)
                return json.loads(result.stdout)

            save("mixed.json", snapshot(scenario("任务", "flow", point("可纳入", "old", 1),
                                                 point("未标", "unmarked"), point("普通", "p1", 2)), case_id=101))
            save("baseline.json", snapshot(scenario("历史任务", "baseline", point("旧", "hist")), case_id=99))
            first = run("extract", "mixed.json")
            self.assertEqual(["101#old"], list(first["candidates"]))
            self.assertEqual(3, first["sources"][0]["counts"]["totalTestPoints"])
            self.assertEqual(1, first["sources"][0]["counts"]["unmarkedTestPoints"])
            update = run("extract", "mixed.json", "--baseline", "baseline.json", "--whole-baseline")
            self.assertCountEqual(["101#old", "99#hist"], update["candidates"])

            (target / "full.md").write_text(
                "## 场景1：整理后\n\n### 测试点1.1：可纳入\n\n**执行步骤**\n1. 执行操作\n\n**预期结果**\n1. 可观察结果\n",
                encoding="utf-8",
            )
            save("meta.json", {"1.1": {"expectedResource": ["参考线上配置"]}})
            desired = run("build-tree", "full.md", "--meta", "meta.json")
            save("inventory.json", first)
            save("map.json", {"101#old": {"target": "1.1"}})
            save("tree.json", desired)
            self.assertEqual(1, run("check", "inventory.json", "tree.json", "map.json")["testPoints"])

            save("empty.json", snapshot())
            plan = run("plan", "new", "empty.json", "tree.json")
            save("plan.json", plan)
            action = run("next", "plan.json", "empty.json", "--approved", plan["planId"])
            self.assertEqual("batchAddNode", action["operation"])
            save("sent.json", action)
            self.assertEqual("awaiting_readback", run("next", "plan.json", "empty.json", "--approved",
                                                    plan["planId"], "--after-action", "sent.json")["status"])
            after_nodes = assign_ids(desired, "new")
            after_nodes[0]["children"][0]["data"]["progress"] = 1
            save("after.json", snapshot(*after_nodes))
            self.assertEqual("verified", run("next", "plan.json", "after.json", "--approved",
                                            plan["planId"], "--after-action", "sent.json")["status"])
            self.assertEqual(1, run("verify", "tree.json", "after.json")["testPoints"])
            save("sub-tree.json", desired[0]["children"])
            self.assertEqual(1, run("verify", "sub-tree.json", "after.json",
                                    "--parent-id", after_nodes[0]["data"]["id"])["testPoints"])
