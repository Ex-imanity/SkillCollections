# 写回与回读

发布时使用已评审的用例树、准确的目标 caseId 和目标详情快照。`node-tree.json` 的顶层是搬山节点数组。以下命令中的 `$P0_SKILL` 指本技能安装目录。

未配置搬山 MCP 工具（如 `testCaseDetail`、`batchAddNode`、`deleteNode`）时，仅交付本地 `node-tree.json` 与写回计划，不模拟线上写入。所有线上写操作所需的 `modifier` 使用当前操作者经核实的邮箱前缀。

| 模式 | 输入树的边界 | 行为 |
| --- | --- | --- |
| `new` | 整个目标用例集 | 写入空集 |
| `append` | 只包含追加到指定父节点的直接子节点 | 使用 `parentNodeId` 追加 |
| `update` | 目标父节点下期望的完整子树 | 保留可按序匹配的旧节点 ID，仅删未命中旧节点并追加尾部差异 |

用户已提供空集时直接回读该 caseId。有建集授权时，用 `createByMcp` 传经核对的 `creator`、`productLineName`、`title` 和 `channel`。需要先新建空集时显式传 `externalCase` 字符串 `"[]"`。省略该字段会生成默认模板。记录建集返回的 `caseId`、`caseUrl` 与相关任务，再用 `testCaseDetail` 核对根节点的子树确实为空。

`append` 和 `update` 使用 `--parent-id` 指明已核对的场景，或用 `--root` 指明整集。节点 ID 从目标详情读取，即使多个节点同名也按 ID 定位。若只改某个分支，优先传该分支父节点和它的完整期望子树。

```bash
python3 "$P0_SKILL/scripts/p0_refresh.py" plan new target-before.json node-tree.json > writeback-plan.json
python3 "$P0_SKILL/scripts/p0_refresh.py" plan append target-before.json additions.json --parent-id "$P0_PARENT_ID" > writeback-plan.json
python3 "$P0_SKILL/scripts/p0_refresh.py" plan update target-before.json desired-children.json --parent-id "$P0_PARENT_ID" > writeback-plan.json
```

计划列出按顺序执行的变更组。每组包含父节点 ID、追加树、旧子树根节点 ID 和级联节点数。搬山支持按 ID 精准删除中间节点并在同级末尾追加：纯删除中间节点或「删除 + 尾部追加」均会保留后续匹配同级的原节点 ID 与执行进度；仅在中间改名、中间插入或换序时才需要重建受影响的同级节点。预览中列出受影响的子树。构造更新树时，将需要重建的现有子树所需优先级、配置标签、备注和链接一并保留。平台按旧节点 ID 关联的历史记录应纳入影响评估。

用例同名时，通过完整子树内容或目标节点 ID 确定对应关系。计划仍报告歧义时，用回读中实际要保留的节点 ID 填入期望子树的 `data.id`，重新预览。

## 按已确认的计划执行

1. 保存目标快照并生成计划。**执行任何写入或 `deleteNode`（不可逆删除）前，必须向用户展示目标 caseId、模式、父节点、新增数量，以及将被删除或重建的旧节点 ID 和级联节点数，并等待用户明确确认；禁止未经确认直接写回。** 仅当用户已就同一目标、范围和变更预览给出明确授权时沿用授权。保存最终计划和已确认的 `planId`。
2. 用 `testCaseDetail` 获取目标的新快照，保存业务 `data` 后运行下方命令。
3. 返回 `pending` 时，保存这份操作 JSON，再把 `arguments` 交给对应的搬山工具，并加上经核实的 `modifier`。每次调用后重新读取详情，用 `--after-action` 带上刚发送的操作。返回 `awaiting_readback` 表示仍需回读。出现不符合计划的差异时，根据差异路径核对最新快照及实际回执。
4. 返回 `verified` 后，保存结果和最终回读树。交付中标明实际生效的范围。全量 Markdown 一致时可用 case-lite 同步能力绑定本地基线。

```bash
python3 "$P0_SKILL/scripts/p0_refresh.py" next writeback-plan.json target-now.json --approved "$P0_PLAN_ID"
python3 "$P0_SKILL/scripts/p0_refresh.py" next writeback-plan.json target-now.json --approved "$P0_PLAN_ID" --after-action sent-action.json
```

已发送的请求未完全反映在回读中时，`--after-action` 会保留等待状态。若已确认原请求失败或只完成一部分，可用原计划和新快照计算剩余操作。更换计划或修订输入时重新预览。来源字段的变化单独计入回执。

搬山节点详情优先读取编辑房间缓存，有在线用户时，删除可能暂留在缓存中。应用于协同编辑中的用例集时，请协调参与者保存并退出相关编辑页面，再重新打开或回读核对。回执明确记录是节点详情一致，还是额外核对了重新打开后的结果。全量更新到空树时，先协调在线编辑者退出，编辑房间的最后退出保存会跳过空树。

对完整回读或局部更新分支可单独比较预期树与目标内容。普通 `verify` 只比较预期树显式声明的 `progress`。执行 `next` 时，计划中的原节点从无进度变为有进度也属于快照变化，需要重新核对。

```bash
python3 "$P0_SKILL/scripts/p0_refresh.py" verify node-tree.json target-after.json
python3 "$P0_SKILL/scripts/p0_refresh.py" verify branch-children.json target-after.json --parent-id "$P0_PARENT_ID"
```
