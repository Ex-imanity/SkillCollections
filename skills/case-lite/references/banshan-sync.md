# 搬山用例同步

`case_sync.py` 用于同一搬山用例集和本地 `full.md` 的后续同步。两套 Skill 各自内置该脚本，可以交替操作同一份产物。

## 何时检查

| 场景 | 动作 |
| --- | --- |
| 首次写回并读回一致 | 同步端点已配置时运行 `bind`，记录双边一致的基线。完成时提示「在搬山改完节点后，可以说『从搬山同步这个用例』，我会先检查差异再更新本地 `full.md`。」 |
| 用户说刚在搬山新增、删除、改名、调整层级或改了步骤 | 运行 `pull` 预览。仅搬山有变化，且用户已指定拉回时，应用预览。交付归档前若用户提到手改，也先检查一次。 |
| 用户要继续改已写回的 `full.md`，或要再次写回 | 编辑前或推送前运行 `check`。仅本地有追加时走 `push`，先预览要新增的节点数和父节点路径。 |
| 两边都有变化，或旧用例未建基线且内容不同 | 报告差异摘要，确认以搬山版本更新本地还是先由用户合并。明确选择搬山时可应用 `pull`，原本地版本有备份。两边已合并一致时运行 `bind`。 |
| 内容一致 | 报告一致即可。若 `baseline_current` 为假，用 `bind` 记录当前的一致版本。 |

同一时段的常规用例生成和审阅可以继续走原流程。同步按需触发，无需轮询搬山。
Agent 读取命令返回的 JSON 摘要即可，具体冲突需要人工查看时只定位有关节点。脚本会请求平台现有的整树接口，并在本地完成解析和对比。

## 命令

运行环境为 macOS 或 Linux 与 Python 3.10+。用 `--endpoint` 或 `BANSHAN_SYNC_ENDPOINT` 显式指定对应环境的搬山 HTTPS MCP 地址。同步首次使用提供正整数 `--case-id`，建立基线后可省略。推送传当前操作者邮箱前缀。

```bash
python3 "$CASE_SKILL/scripts/case_sync.py" check "$CASE_FULL" --case-id "$CASE_ID"
python3 "$CASE_SKILL/scripts/case_sync.py" bind  "$CASE_FULL" --case-id "$CASE_ID"
python3 "$CASE_SKILL/scripts/case_sync.py" pull  "$CASE_FULL" --case-id "$CASE_ID"
python3 "$CASE_SKILL/scripts/case_sync.py" pull  "$CASE_FULL" --case-id "$CASE_ID" --apply "$CASE_PLAN"
python3 "$CASE_SKILL/scripts/case_sync.py" push  "$CASE_FULL" --case-id "$CASE_ID" --modifier "$CASE_MODIFIER"
python3 "$CASE_SKILL/scripts/case_sync.py" push  "$CASE_FULL" --case-id "$CASE_ID" --modifier "$CASE_MODIFIER" --apply "$CASE_PLAN"
```

`CASE_SKILL` 指向任一已更新的 Skill 目录，`CASE_FULL` 指向产物 `full.md`。`CASE_PLAN` 取同方向预览返回的 `plan`，应用前脚本重新读双方并核对预览。预览过期时重新生成。`changed_positions` 按树中位置统计差异，移动可能涉及多个位置。`outline_changed` 为真表示场景或测试点目录有变化。回拉后以刚更新的 `full.md` 为准，需刷新 `structure.md` 时按用户要求更新。

`pull` 支持回拉 `full.md` 可表达的节点正文、层级和顺序，包括标准结构的无标签节点。平台的执行状态、优先级、备注、链接和样式留在搬山。无法无损转换的结构会中止，例如独立前置条件节点或混排子场景与测试点。遇到空树时先到平台重新打开用例核对保存情况。应用回拉时，原 `full.md` 备份到同级 `writeback/` 下。

`push` 支持在原有父节点或根下追加同级末尾的新节点，逐批读回校验。搬山接口支持追加与删除，已有节点改名、改正文、移动和删除在搬山完成，再回拉到本地。推送失败且 `pending_push` 为真时，先用 `check` 核对实际内容和 `verified_batches`（推送返回时可用）。两边已经一致可用 `bind` 收尾，接受搬山当前内容可用 `pull` 并保留本地备份。搬山接口的批量新增未提供条件版本参数，推送前建议完成该用例在网页端的编辑。

`writeback/sync-state.json` 记录绑定的用例、文件、端点指纹和最近一次核对一致的内容指纹。状态文件随 `full.md` 移动和备份。`writeback/sync-pending.json` 记录未核实的推送，完成或对账后由脚本清理。
