# Changelog — cross-agent-review

本文件记录该 skill 的版本变更。版本号的唯一真相是 `SKILL.md` frontmatter 的 `version` 字段，
本文件顶部条目必须与之一致（由 `tests/test_repo_conventions.py` 校验）。

版本语义按**对使用者坏了什么**判定：

- **MAJOR** — 已有产物或用法失效，需要迁移
- **MINOR** — 新增能力，向后兼容
- **PATCH** — 修 bug、改文档、调措辞，行为不变

规则：不是每个 commit 都要升版本，但每次升版本必须在此留下条目。

## 2.8.0 - 2026-12-30

- 四个入口在成功保存报告后附加脱敏报告的 SHA-256 和复验提示。主 Agent 在修复前判断是否交给独立的离线 pytest 工具，保留跳过、阻断和逐项回执。审核并修复模式标记为跳过。无新增互审、模型调用或默认项目代码执行。

## 2.7.0 - 2026-12-04

- 四个 reviewer 适配器支持 `--mode review-and-fix`，在调用方准备的专用 Git worktree 内先审后改。默认 `--mode review`。修复模式核对授权文件、HEAD 和 index，交回实际变更摘要，并在失败时保留 worktree 供主 agent 检查。

## 2.6.0 - 2026-12-01

- Codex 在运行中通过 stderr 输出脱敏 JSONL 进展。线程建立、回合或条目活动、静默 heartbeat 和回合终态沿用共享事件格式。失败交接文件记录最后观察到的阶段、事件、活动计数、时间及可用的退出码。原会话续跑适用于尚无终态的超时。
- Antigravity 的步骤编号或类型切换时同步更新步骤字段。子进程清理失败时，交接诊断保留已读到的完整终态、`finished_reason` 和脱敏后的 `AGY_ERROR`。
- Codex、ClaudeCode、Antigravity 和 Grok 共用有界子进程读取、进程组清理和进展传输。Windows 的退出后管道排空受评审时限约束，后台 stderr 写入对真实文件描述符使用原始 I/O。最终 stdout 继续返回单条结果 JSON。
- 固定 Codex 事件与步骤枚举在进展和交接中保持原值。agy 在首条步骤更新缺少可显示字段时仍发出进展。Codex 子进程包装器按 `text` 返回字符串或字节。
- Grok 使用 `--output-format streaming-json` 在运行中输出脱敏进展。首条原生事件映射为 `init`，工具、思考、文本、计划和 usage 边界映射为活动，`end` / `error` 映射为终态。成功判定仍使用归约后的 `text`、`sessionId`、`usage` 和 `stopReason`。失败交接记录最后观察到的阶段。静默期间输出 heartbeat。
- ClaudeCode 改用 `--output-format stream-json --verbose`，在运行中输出脱敏进展。`init` 前的 hook 事件只计为事件；`system`/`init` 映射为 `init`，仅当会话 ID 等于适配器指定的 UUID 时才写入进展；`assistant`/`user` 消息中的工具调用、工具结果、思考和文本块各计一次活动，只记录工具名。最后一条 `result` 事件作为分类信封，字段与 `--output-format json` 一致。失败交接记录最后观察到的阶段和 `init` 时未连接的 MCP 服务（`name:status`，名称不是 `[A-Za-z0-9_.-]` 或状态未知时记为 `?`）；看到 `result` 后才超时不提供续跑；没有 `result` 时以脱敏后的 CLI stderr 作为失败详情。子进程改由共享有界读取运行，超时在 POSIX 上清理进程组，在 Windows 上清理进程树。help 预检要求支持 `stream-json`，否则在预约 attempt 前失败。
- 共享观察基类 `ReviewObservation`、步骤节流、静默时长匹配和 `run_tracked_subprocess` 收进 `review_progress.py` / `review_subprocess.py`，Codex 与 Grok 改为复用。Codex 失败诊断新增恒为空的 `last_tool_name` 字段。

## 2.5.1 - 2026-11-30

- `scripts/common.py` 新增共享 stderr 进展事件契约 `emit_review_progress(...)`（`status="review_progress"`，支持 `init` / `step_update` / `heartbeat` / `result`，严格脱敏且 `allow_nan=False`，供 `to_agy` 率先启用及 `to_codex`/`to_claude`/`to_grok` 后续复用），补充代理 URL 用户信息与大小写无关敏感 UUID 脱敏；扩展 `fail_closed(...)` / `gate_failure_result(...)` 在失败 handoff 中可选输出单次脱敏、Unicode 安全转义且容错降级的 `## Execution diagnostics` JSON 块（缺省保持原有格式不变），并在 `run_review_gate` 的后置失败路径（续跑状态/成本日志/持久化/计数提交失败）完整保留诊断信息。
- `scripts/to_agy.py` 增量解析 `stream-json` stdout（不改变最终 CLI stdout 固定字段单行 JSON 契约）：对 POSIX 真实文件描述符（管道/socket/设备）通过长度上限检查与内核 `O_NONBLOCK` 直接 `os.write`（满载或超长时静默丢弃，不占用 `sys.stderr` 缓冲锁也不拖延超时或退出），对非 fd 流与 Windows 走有界非阻塞可丢弃队列向 stderr 输出脱敏 `review_progress` 事件（对高频重复 `text_delta` `step_update` 去重节流，绝不输出模型正文），并在静默等待期间按最近进展时间对齐 30 秒 `heartbeat`（POSIX 非阻塞循环 + Windows 对齐分片等待），便于调用方区分启动/MCP 阻塞（`step_count=0`）与正常工具调用或深度思考（`step_count>0`）。
- `scripts/to_agy.py` 在子进程启动后的所有非成功结果与 fail-closed handoff 均记录结构化失败诊断（`phase`: `before_init` / `waiting_first_step` / `in_progress` / `after_terminal_result`、`step_update_count`、`last_step_*`、`last_tool_name`、`elapsed_seconds`、`seconds_since_last_event`、`interrupted`、`finished_reason`、`agy_error`（解析 stderr `AGY_ERROR:` JSON）及 `agy_log_path`；执行前拒绝无执行诊断），并新增可选、按次生效（不绑定续跑指纹）的 `--log-file <path>` 透传参数与 `--help` 预检。

## 2.5.0 - 2026-11-27

- 新增第四方 reviewer 桥 `scripts/to_agy.py`（任意 primary → Antigravity CLI `agy`），打通 Codex / ClaudeCode / Antigravity / Grok 四方双向互审；支持 `--cd` + 可重复 `--add-dir` 多仓范围与可选 `--model`。
- `to_agy` 采用 `--input-format stream-json --output-format stream-json --dangerously-skip-permissions --disable-slash-commands`，经 stdin 传递单行 UTF-8 NDJSON（不落 argv）；按字节 `\n` 严格分帧校验唯一 `init` 先于唯一 `result`、UUID 一致性、`status=SUCCESS`、严格整数 `usage` 与标准 verdict，`total_cost_usd` 记 `null`。
- `to_agy` 支持原 gate 超时续跑：从 `init` 捕获原生 `conversation_id`，要求登记 `--artifact-path`，校验 `~/.gemini/antigravity-cli/conversations/<UUID>.db` 非空普通主库且不逃逸目录，使用原生 `--conversation=<UUID>` 续跑并要求恢复段回执匹配 UUID；配备独立有界进程/管道清理器（POSIX 非阻塞 `selectors` + 进程组强杀；Windows `bufsize=0` 线程 + `DEVNULL` `taskkill`），覆盖 review 与 `--help` 预检，保持 `to_codex._run_codex_subprocess` 原样不动。
- `scripts/common.py` 共享加固：`RESUMABLE_REVIEWERS` 纳入 `Antigravity`，`fail_closed` 遵循显式 `resumable=False`、先脱敏 `gate_id` 并附带短哈希区分同名冲突再生成 handoff 文件名，`gate_failure_result` 与各适配器 CLI（含 `to_codex.py` 两处对齐）统一回传实际 `handoff_path`，`log_cost` 与 `persist_success` 统一将非有限/非法 `total_cost_usd` 规范化为 `null`（`allow_nan=False`，兼容大整数且 `to_grok.py` 复用同一规范化函数）、对字符串值统一脱敏并补充 `GEMINI_API_KEY` / `GOOGLE_API_KEY` / `AIza...` 正则。
- `scripts/runtime_capabilities.py` 注册 `("agy", True, ("to_agy",))`（`agy --version` 走有界探针，`gemini` 仍保持 `detected_not_supported`），并补齐四方回归测试与全套协议/续跑文档；严格区分 `agy 1.5.18` 2 轮 `CLI-path verified (manual probe)` 与待实机验证项（真实超时续跑、adapter end-to-end first-use、Linux/Windows/shim）。

## 2.4.0 - 2026-10-30

- 三向共用 Review prompt 增加近期实质范例/旧例回退和本地档案时效核对，先审文件/类必要性、目录分层和实际生产用途，再审复用语义与内部表达。
- 范例发现先按注解/接口与发布注册机制跨生产源码检索，避免用同名但不同机制的旧链路决定目录。
- 交接契约补充文件落点、能力/配置所有者和新旧 CR 冲突；代理、异步、事务、失败处理及框架扩展的机制验证与风格结论分开。
- 补充档案不可读时的最小证据摘录、原始 CR 逐项核销及未结项继承；共享 prompt 核对具体复用 API/版本/语义、新增层删除/合并比较、业务说明真实性和交付快照。
- 保持 CLI、超时、额度、continuation 与 verdict 接口；新增要求是评审执行契约，不是机械语义检查器。

## 2.3.1 - 2026-10-28

- 单元测试迁到仓库级 tests/cross-agent-review；自动触发量具及源码验证手册迁到 evals/cross-agent-review，从运行权威入口清单中移除。
- 独立分发包保留三向适配器、共享协议、会话续跑和运行诊断，源码验证统一通过仓库级入口执行。

## 2.3.0 - 2026-10-28

- 三个适配器共用的 reviewer prompt 增加代码风格独立核验：检查实际修改和新增源码、适用规范及同职责历史范例，不能接受实施者的口头背书或以通用最佳实践代替本地证据。
- 代码评审单独报告 Style consistency 状态、双方路径及偏离/缺口；纯计划/文档不要求代码 diff，缺失来源只限制相关审查范围，不把所有风格建议升级为阻断。
- 补齐 primary 交接与闭环要求，可与 repository-code-style 联动但不强制安装该 skill。既有 verdict、CLI 参数、结果 schema、预算、计数、认证及超时续跑机制不变；新增风格字段仍由 primary 核验，不冒充机械校验。
- 扩展真实 runner 入口的受控回归，验证 Claude/Codex 的 stdin 与 Grok prompt 文件均接收到同一套风格要求；行为评估与实际跨 CLI 模型验证分开记录。
- 将基础清单中的本机绝对路径必读指令替换为包内证据规则，作者机器路径仅保留为可选历史出处；修正 ClaudeCode 真实源码审核提出的非阻断可移植性问题。

## 2.2.0 - 2026-10-19

- Codex 新增 `--resume` 与 `--artifact-path`，从超时前的 `thread.started` 保存真实 UUID；续跑使用原生 `codex exec resume <UUID>`，校验本地会话记录并复用原 attempt。无 UUID、会话丢失、内容变化或原生返回其他 UUID 时拒绝续跑；成功只提交一次。
- Codex 超时终止完整启动器进程组（POSIX；Windows 使用 taskkill 进程树），避免 npm Node 启动器退出后原生审核进程继续运行；保留用户原生会话，不清理用户 CODEX_HOME。

- Grok 新审核预先分配并保存会话 UUID；超时返回明确的 `timeout`、会话及可续跑状态。
- 新增原 gate 的显式 `--resume`：恢复相同会话，复用原 attempt，完成时只提交一次 success；新审核与完成后的复审仍受两次上限约束。
- 续跑绑定原请求、artifact key、目录、模型、输出及会话存储；`--artifact-path` 支持被审文件内容校验。已完成、非超时失败、状态损坏或绑定变化时拒绝续跑。
- 每个调用段单独记录时长、费用与续跑序号；保留共享锁、来源与完整结果校验，不自动扩展时限或发起新会话。三向审核均支持原 gate 的超时续跑。
- ClaudeCode 同样支持原 gate 的 `--resume`，新增可选 `--cd` 与实际审核文件登记；续跑绑定读取范围、认证模式、客户端身份及原预算上限。
- Claude 代理模式的隔离会话目录在超时后保留，最终完成或失败后清理；显式代理注入沿用相同隔离，继承 OAuth 的用户目录不受清理影响。Codex 普通审核入口保持兼容。

## 2.1.0 - 2026-09-07

- 抽出公共 `common.run_review_gate`：三向 gate 共享 lock → prepare → reserve → invoke → cost → cleanup → persist/commit 编排
- 可失败的 argv/env 构建放在 `prepare`（预留 attempt 之前），避免 setup 错误烧 attempt / 假 `review_started`
- `build_codex_command` 校验非空 `cd`/`last_message_path`（与 Grok cwd 对称，prepare 阶段 fail closed）
- Grok provenance 与 Codex 对称：成功须 `sessionId` **且** `usage.input_tokens/output_tokens` 非负完整对；`usage_is_incomplete` 写入 provenance 诊断
- 文档与回归同步（含 missing usage pair、prepare 失败不烧 attempt）

## 2.0.1 - 2026-09-07

修复 ClaudeCode 互审 finding（F3/F1/F4/F5/F2）：

- `to_grok`：成功须 `stopReason == "end_turn"`，否则 `completion_failure`（防截断带 verdict 伪成功）
- `to_grok`：stdout 从首个 `{` `raw_decode`，容忍 leading banner
- `to_grok`：成本仅接受有限数值；缺省/非数/NaN/Inf 记 `null`（去掉未 empirically 验证的 `cost_is_partial` 分支）
- `to_grok` / `to_codex`：临时文件 cleanup 失败不再丢弃已验证成功的 review（记 `cleanup_warning`）
- `common.fail_closed` / `gate_failure_result`：按 `reviewer=` 标注方向，去掉写死的 Codex→ClaudeCode 文案
- 回归：stopReason、banner JSON、cleanup-on-success、handoff 脱敏与 reviewer 文案

## 2.0.0 - 2026-09-07

MAJOR：统一 reviewer 桥命名（历史模块路径移除），并新增 Grok 第三 peer：

- 适配器统一为 `to_<peer>`：`scripts/to_claude.py`、`scripts/to_codex.py`、`scripts/to_grok.py`
- 共享协议运行时抽到 `scripts/common.py`（caps / redaction / cost / handoff / completion contract）
- 历史名 `codex_to_claude` / `claude_to_codex` 已移除；请改用 `python -m scripts.to_claude` / `to_codex`
- 新适配器 `to_grok`：任意 primary → Grok reviewer（`grok --prompt-file` + `--output-format json` + `--always-approve`）
- Grok headless 不读 stdin：adapter 写临时 prompt 文件，gate 结束后删除
- 成功条件：非空带标准 verdict 的 `text` + 真实 `sessionId`；`total_cost_usd` 缺失/partial 记 `null`，不伪造 0
- `runtime_capabilities`：`claude`→`to_claude`，`codex`→`to_codex`，`grok`→`to_grok`
- 约定 `Review/ForGrok/`、`Review/ByGrok/` 输出目录
- 回归测试覆盖三向命令拼装、started 事件、provenance、attempt cap、model preflight

CLI 参数与 fail-closed 契约不变；调用方必须改用 `python -m scripts.to_claude|to_codex|to_grok`。

## 1.0.0 - 2026-09-03

首个标注版本。此前变更见 git 历史，不追认为 release。

当前能力基线：

- 本机 Codex 与 ClaudeCode 双向只读评审：primary 保连续性与修复责任，reviewer 只返回带证据的 verdict
- 仅依赖本机 `claude` + `codex` CLI，官方 Codex plugin 仅为可选 fallback
- fail-closed、并发安全的固定 round cap（每 artifact 至多 2 次启动 / 2 次成功）、脱敏持久化
- readiness 判定基于真实结果信封，不采信 auth status
- 注：SKILL.md 内另有 `Status:` 成熟度标注，与版本号是两个独立维度
