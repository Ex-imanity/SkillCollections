# 写回与回读

发布时使用已评审的用例树、准确的目标 caseId 和目标详情快照。`node-tree.json` 的顶层是搬山节点数组。新建用例集通过已配置的搬山工具完成，随后回读空集获得 caseId。

| 模式 | 输入树的边界 | 行为 |
| --- | --- | --- |
| `new` | 整个目标用例集 | 写入空集 |
| `append` | 只包含追加到指定父节点的直接子节点 | 使用 `parentNodeId` 追加 |
| `update` | 目标父节点下期望的完整子树 | 保留匹配分支的 ID，按差异调整 |

`append` 和 `update` 使用 `--parent-id` 指明已核对的场景，或用 `--root` 指明整集。节点 ID 从目标详情读取，即使多个节点同名也按 ID 定位。若只改某个分支，优先传该分支父节点和它的完整期望子树。

```bash
python3 "$P0_SKILL/scripts/p0_refresh.py" plan new target-before.json node-tree.json > writeback-plan.json
python3 "$P0_SKILL/scripts/p0_refresh.py" plan append target-before.json additions.json --parent-id "$P0_PARENT_ID" > writeback-plan.json
python3 "$P0_SKILL/scripts/p0_refresh.py" plan update target-before.json desired-children.json --parent-id "$P0_PARENT_ID" > writeback-plan.json
```

计划列出按顺序执行的变更组。每组包含父节点 ID、追加树、旧子树根节点 ID 和级联节点数。搬山通过同级末尾追加和删除调整结构，中间改名、插入或换序可能重建该同级列表的后缀。预览中列出受影响的子树。构造更新树时，将需要重建的现有子树所需优先级、配置标签、备注和链接一并保留。平台按旧节点 ID 关联的历史记录应纳入影响评估。

## 按已确认的计划执行

1. 保存目标快照。展示目标、模式、父节点、追加数量，以及可能被重建或删除的节点。用户已授权该目标、范围与操作时沿用授权。保存最终计划和已确认的 `planId`。
2. 用 `testCaseDetail` 获取目标的新快照，保存业务 `data` 后运行下方命令。
3. 返回 `pending` 时，把 `arguments` 交给返回的操作名所对应的搬山工具，并加上经核实的 `modifier`。每次调用后重新读取详情再运行同一计划。来源字段的变化单独计入回执。出现不符合计划的差异时检查差异路径与新快照，再决定范围。
4. 返回 `verified` 后，保存结果和最终回读树。交付中标明实际生效的范围。全量 Markdown 一致时可用 case-lite 同步能力绑定本地基线。

```bash
python3 "$P0_SKILL/scripts/p0_refresh.py" next writeback-plan.json target-now.json --approved "$P0_PLAN_ID"
```

计划可识别已写入的有序前缀、已完成的删除和最终状态。更换计划或修订输入时重新预览。写请求超时先查目标的实际内容。结果仍不明时保留计划、最新快照和回执，待平台结果可确认后继续。计划核对以最近一次详细回读为准，写回期间协调同一目标的编辑。

对完整回读可单独比较预期树与目标内容。

```bash
python3 "$P0_SKILL/scripts/p0_refresh.py" verify node-tree.json target-after.json
```
