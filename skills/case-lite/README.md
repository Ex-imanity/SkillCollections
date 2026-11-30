# case-lite：小需求测试用例生成

面向单一功能点的小需求，从飞书文档到搬山用例的一站式生成工具。

核心理念：**精准输入** —— 你选章节，AI 写用例。

## 安装

### 1. 安装 skill

```bash
# 方式一：通过 skill-install（推荐）
/skill-install https://github.com/Ex-imanity/SkillCollections

# 方式二：手动复制
git clone https://github.com/Ex-imanity/SkillCollections.git
cp -r SkillCollections/case-lite ~/.cc-switch/skills/case-lite
```

### 2. 配置依赖 MCP（首次使用）

case-lite 依赖两个 MCP：

- `feishu-docx-blocks`：读取飞书 Docx、云空间原生 Markdown、图片和 wiki 子文档
- `Banshan`：通过 caseId 获取参考用例

首次使用时，建议先让 Agent 运行依赖诊断：

```bash
python case-lite/scripts/setup_mcp.py --agent claude-code
python case-lite/scripts/setup_mcp.py --agent codex
```

如果诊断报告显示依赖缺失，在你同意后可自动写入 Claude Code / Codex 的全局 MCP 配置：

```bash
python case-lite/scripts/setup_mcp.py --agent <claude-code|codex> --fix
```

脚本会备份并 merge 现有配置，不覆盖其他 MCP。写入后需要重启 Agent / MCP 会话。

`FEISHU_APP_ID` / `FEISHU_APP_SECRET` 不随 skill 分发。请从公司内部文档获取默认值，并通过环境变量或脚本交互输入提供：

https://gaotuedu.feishu.cn/wiki/CNBZwz8rwiew8dkXHt1cRIAAn8g#share-DrNhdQPiToYWMXxyC6nciHlknJh

手动配置细节见 [references/install-mcp.md](references/install-mcp.md)。

## 使用流程

### 第一步：告诉 AI 你的需求

对话中说 **"case-lite"** 或 **"小需求用例"**，然后提供：

- 需求名称
- 迭代名称（可选，一个迭代可包含多个需求）
- 飞书文档链接（支持 docx、wiki 和云空间原生 Markdown 的 `/file/TOKEN` 链接，可多个）
- 文档类型（可选，如后端技术方案、需求文档等）

**不带迭代**（产物平铺在 `case-lite-output/` 下）：

```
case-lite

需求名称：用户自助重置密码
后端技术方案：https://xxx.feishu.cn/docx/TOKEN1
前端交互文档：https://xxx.feishu.cn/wiki/TOKEN2
接口草稿：https://xxx.feishu.cn/file/TOKEN3
```

→ 产物落在 `case-lite-output/user-self-reset-password/`

**带迭代**（同一迭代的多个需求归到一个目录下）：

```
case-lite

需求名称：用户自助重置密码
迭代名称：AI搜索9月迭代
后端技术方案：https://xxx.feishu.cn/docx/TOKEN1
前端交互文档：https://xxx.feishu.cn/wiki/TOKEN2
```

→ 产物落在 `case-lite-output/ai-search-202609/user-self-reset-password/`

同一迭代的下一个需求，只要迭代名称写成一样，就会自动归到同一个迭代目录下，并追加到该迭代的 `iteration-index.md`：

```
case-lite

需求名称：新用户欢迎引导
迭代名称：AI搜索9月迭代
需求文档：https://xxx.feishu.cn/docx/TOKEN4
```

→ 产物落在 `case-lite-output/ai-search-202609/new-user-welcome-guide/`

迭代名称不填就走平铺结构，AI 不会额外追问。如果指定了迭代、而同名需求的平铺目录已经存在，AI 会先问你「迁移」还是「新建」，不会自动移动已有产物。

### 第二步：浏览章节，选择范围

AI 会先检查你提供的 wiki/docx 链接是否包含知识库子文档；如果发现下级或更下级子文档，会列出来让你确认是否作为同类文档一起读取。云空间原生 Markdown（`/file/TOKEN`，或解析为 file 的 wiki）会直接读取标题目录。确认纳入后，这些子文档会和你原始粘贴的链接一起进入章节选择流程。

AI 会展示每个文档的章节目录：

<!-- 截图占位：章节树展示 -->

你可以通过编号或关键词选择相关章节：

```
选 3, 4.1, 4.2
```

选完后 AI 会询问是否有补充信息（如 TAPD 描述、口头约定的规则等），没有就回复"没有了"。
这些补充信息会落盘到 `corpus/extra-context.md`，即使为空也会保留占位说明。

### 第三步：审核场景结构

AI 生成场景和测试点的骨架（structure.md），你只需关注：

- 场景划分是否合理
- 测试点是否有遗漏
- 优先级标注是否准确

<!-- 截图占位：structure.md 审核 -->

确认或提出修改意见。

**多级场景**：默认是「场景 → 测试点」单层结构。需求复杂时，AI 会拆出子场景，用编号表达层级：

```
场景3：支付
  场景3.1：微信支付
    测试点3.1.1：余额充足时支付成功
    测试点3.1.2：余额不足时支付失败
  场景3.2：支付宝支付
    测试点3.2.1：免密支付直接扣款
```

规则是**同一个场景下不混排**——要么全是子场景，要么全是测试点。嵌套建议不超过 3 层。

AI 在展示结构时会附一张**分层复核表**，逐个场景说明拆了没拆、为什么：

```
| 场景 | 测试点数 | 结论 |
|---|---|---|
| 场景1 登录鉴权 | 4 | 不拆（≤5）|
| 场景4 提交与路由 | 11 | 已拆 → 4.1 提交与路由 / 4.2 SSE 卡片协议 / 4.3 异常与重试 |
| 场景9 详情页渲染 | 7 | 不拆（无正交维度）|
```

这张表必须覆盖全部顶层场景。**如果某个场景没出现在表里，说明 AI 跳过了这一步**，
可以直接要求它补做。如果你觉得拆得不合理（拆太碎、或该拆没拆），在这一步直接说，
AI 会调整 structure.md 后再生成完整用例。

> 分层决策只在这一步做。进入第四步后 AI 不会再私自改结构——
> 它如果在写用例时发现某个场景确实该拆，会停下来先跟你确认 structure.md 的修订。

### 第四步：审核完整用例

AI 基于确认的结构生成完整用例（full.md），包含每个测试点的执行步骤和预期结果。

<!-- 截图占位：full.md 审核 -->

审核后进入自检确认环节。

### 第五步：可选用例自检

写回前，AI 会先问你是否需要做一轮 agent 自检。

- 如果不需要，可以直接进入写回
- 如果需要，可以顺手补充刚想到的边界、异常、权限、历史问题等信息

自检会重点关注边界和异常覆盖，也会检查有没有和现有测试点高度重复的内容。Review 完成后，AI 只会先汇报结果，不会直接改 `full.md`，由你决定是否允许修改。

如果 Review 带来了新增测试点，默认只增量补充这些新增/变更部分到 `full.md`；只有结构变化很大时，才会全量重生成 `full.md`。

### 第六步：写回搬山

提供搬山用例 ID，AI 会自动：

1. 解析 full.md → 构建节点树（不消耗 token）
2. 写入搬山平台
3. 验证写入结果

<!-- 截图占位：搬山平台写入结果 -->

写回后如果在搬山手动改过节点，可以回拉更新 `full.md`。本地新增节点也可以增量推送，见[同步操作指南](references/banshan-sync.md)。


## 产物说明

所有中间产物保存在 `case-lite-output/` 下，目录层级取决于是否提供迭代信息。

**未提供迭代信息（默认）**——按需求平铺：

```
case-lite-output/user-self-reset-password/
├── chapters/            ← 章节目录
├── corpus/              ← 选定章节语料 + 补充信息
│   ├── selected-corpus.md
│   └── extra-context.md
├── structure.md         ← 场景结构（已审核）
├── full.md              ← 完整用例（已审核）
├── review.md            ← 自检结果
└── writeback/           ← 节点树 + 写回日志
```

**提供了迭代信息**——需求按迭代归组，一个迭代可包含多个需求：

```
case-lite-output/ai-search-202609/
├── iteration-index.md              ← 本迭代需求清单、搬山 caseId 与进度
├── user-self-reset-password/       ← 需求目录，内部结构同上
│   ├── chapters/
│   ├── corpus/
│   ├── structure.md
│   ├── full.md
│   ├── review.md
│   └── writeback/
└── new-user-welcome-guide/
    └── ...
```

Step 1 会把迭代名称作为**可选项**一并引导输入，不填就走平铺结构，已有的平铺目录无需迁移。如果指定了迭代、而同名需求的平铺目录已存在，AI 会提示你选择「迁移」还是「新建」，不会自动移动已有产物。

这些产物默认都会保留，不会在任务完成后自动删除，方便后续复盘和继续编辑。

## 常见问题

**Q: 写回后搬山上结构不对？**
先执行 dry-run 检查：`python writeback.py full.md --case-id xxx --dry-run`。它会打印完整的场景/测试点树形概览，逐层核对即可。

**Q: 多级场景怎么写？层级是靠标题的 `#` 数量吗？**
不是。层级**只看编号段数**：`场景3.1` 是 `场景3` 的子场景，`测试点3.1.2` 挂在 `场景3.1` 下。标题的 `#` 级别只影响阅读观感，写错不会导致节点错位；写错**编号**才会。同理 `执行步骤` / `预期结果` 用 `#### ` 还是 `**加粗**`、用几个 `#`，都能被识别。

**Q: dry-run 报「不允许混搭」是什么意思？**
某个场景的直接子节点里同时出现了子场景和测试点，比如 `场景1` 下既有 `测试点1.1` 又有 `场景1.1`。这会让树形变得难读、脚本也难以稳定处理，所以是硬约束。修法二选一：把那几个散落的测试点也下沉到某个子场景里，或者干脆不拆子场景。

**Q: 搬山用例已有内容，写回会覆盖吗？**
首次写回使用追加模式。需要更新已经写回的用例时，先按[同步操作指南](references/banshan-sync.md)检查差异。

**Q: 文档中有流程图/截图，AI 能看到吗？**
Docx 能。AI 会自动下载 Docx 中的图片和画板，用于理解交互逻辑和分支流程。原生 Markdown 文件保留图片和附件引用的原始文本，不下载图片。

**Q: 没有飞书文档，只有 TAPD 描述怎么办？**
选章节步骤后，AI 会询问补充信息，可以直接粘贴 TAPD 内容。

## 开发验证

开发测试与评估保留在源码仓库的 `tests/`、`evals/`，不随本目录分发。维护者在源码
仓库根目录使用 Python 3.11+ 执行 `python tools/run_tests.py`；安装后执行用户任务不依赖
这些开发目录。
