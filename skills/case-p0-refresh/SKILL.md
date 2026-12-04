---
name: case-p0-refresh
version: 1.2.0
description: >-
  Use when building a dedicated Banshan P0 regression suite from multiple feature
  test sets for the first time, or refreshing an existing P0 baseline with explicit
  P0 increments across iterations (整理 P0 用例、维护/更新 P0 回归用例集、合并多迭代 P0、
  首次建专用 P0 集). Do not use for generating full cases from a new PRD (use case-lite),
  single-set link reorganization without P0 baseline/increment governance (use case-reorganize),
  or ad-hoc single Banshan CRUD actions (use banshan-testcase).
---

# 专用 P0 回归集整理

下文命令中的 `$P0_SKILL` 指本技能安装目录（包含 `SKILL.md` 与 `scripts/p0_refresh.py` 的目录）。

## 适用边界与配套能力

- **本技能负责**：多源集 P0 范围冻结与提取、新旧用例冲突与实现冲突裁决、按用户主链路重排场景、来源追溯与可执行断言校验、以及三种写回模式的差异预览与回读核验。
- **配套边界**：新需求从文档出用例用 `case-lite` / `case-lite-lark`（本技能可复用其搬山 Markdown 同步能力）；无 P0 基线增量治理的单纯链路重构用 `case-reorganize`；线上读写由已配置的搬山 MCP（如 `banshan-testcase`）执行。

## 明确本轮范围

- 已有专用集时，确认基线 caseId 及增量源集清单。基线含逐条优先级时读标记。用户确认旧版沿用整集 P0 时，同时纳入基线中未标优先级的测试点。
- 首次建专用集时，从迭代组的源集清单或有据可核的时间窗口取数。各源集可包含多种优先级，两种模式下的普通源集均只取显式 P0。
- 以搬山回读的正文、层级和优先级为准。结合本地索引定位 `full.md`，按用户范围同步并备份。保留源树，独立前置节点和原始业务标签随源树保留。未绑定、不可读或未分类节点须在范围报告里可见。
- 业务源码是可选证据。用户未提供仓库时，优先查看当前工作区已有的相关仓库或项目说明。源码不可用时，继续按[无源码流程](references/workflow.md#业务源码不可用时)整理。

## 生成评审产物

执行[整理和验收流程](references/workflow.md)与[逻辑评审规则](references/logic-review.md)。先按用户任务和实际操作顺序重编场景目录，再定稿步骤与断言。比对同一入口、状态、观察时机和结果对象的断言，分别核清新旧用例冲突和实现冲突。优先把已发布配置和可观察的结果写进正文，剩余证据缺口登记到审计。

保留 `full.md`、带优先级和资源字段的 `node-tree.json`、来源映射和审计资料。可用内置 `build-tree` 从定稿 `full.md` 生成 `node-tree.json` 并注入元数据。需要跨会话时复用项目现有 MRS，MRS 登记状态与引用，评审资料放项目 `docs/`。

## 发布和回读

发布方式在评审稿定稿后依据实际差异选择。可写到空集、追加到指定父节点，或在原用例集内更新部分或全部分支。用[写回流程](references/publish.md)核对目标、展示差异预览、**获得用户明确确认后**再执行操作并回读。回读通过后记录本轮基线。
