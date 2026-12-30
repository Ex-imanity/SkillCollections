# 独立架构复审报告：评审意见逐项复验闸门（Finding-to-Probe Verification Gate）阶段 1A 设计草案

- **评审时间**：2026-12-30
- **评审者**：Antigravity（独立只读架构复审）
- **所审文档**：`LOCAL_EVIDENCE/finding-to-probe-design.md`
  - **SHA-256**：`2a947fc1b65770401941e09669d06908d985a46070e2e5160dd29045f2f346ff`
- **核查对照资产**：
  - 路线设计：`play-book/docs/plans/2026-12-27-autonomy-design.md`（SHA-256 `c6151481c832...`）
  - B3.1/B3.2 样例与脚本：`LOCAL_EVIDENCE/{verify_b32.py,agy-b32/finding-results.json,agy-b32/verification.md,agy-b31/Review/ByAntigravity/2026-12-28-phase95-b31-review.md,agy-b32/Review/ByAntigravity/2026-12-30-phase95-b32-recheck.md}`
  - 复用目标源码：`SkillCollections@433a192` 的 `skills/cross-agent-review/scripts/{common.py,continuation.py,review_fix.py}`
- **说明**：为保持迁移工作树与 Phase 9.5 GREEN 快照（`a6d6476ec8cf`）零漂移，本评审报告保存在验收目录而非迁移工作树内。

---

## 1. 总体裁决

- **裁决**：**REQUEST CHANGES**
- **核心结论**：设计方向正确、边界克制诚实（明确 B3.1→B3.2 为事后回放、保持 `same_uid_best_effort`、不启自动修复循环、不消耗已满 2 轮评审额度、准确锚定 `SkillCollections@433a192` 2.7.0）。但当前 35 行草案仍停留在高层原则，**缺少 4 项阻塞阶段 1A 实施的具体架构契约**；若按现稿直接开工，极易退化为“第二个硬编码 B3.2 的一次性脚本”，或在“假 RED 拦截”和 `cross-agent-review` 复用边界上出现实质实现冲突。
- **放行条件**：完成 **R-F01 至 R-F04** 修订并通过一轮轻量定向复核后，即可进入阶段 1A 实现。

---

## 2. 架构 Findings（按严重度排序）

### G-001 [P1 / Major] 缺少代码归属路径、通用核心与 `pytest` 适配器切分，以及输入/输出 JSON Schema

- **文档位置**：`finding-to-probe-design.md:17,21-27`
- **对照源码**：`verify_b32.py:1-320`、`agy-b32/finding-results.json:1-85`
- **问题描述**：
  1. **代码归属未定义**：草案只写“在外部目录用一个本地 Python 验收入口……先只支持这个 pytest 样例。沿用 `verify_b32.py` 的核对方法”，未明确新工具源码归属哪个仓库/目录（`SkillCollections`？`play-book`？还是继续放在 `~/.local/share/` 临时目录？）。
  2. **与 `verify_b32.py` 硬编码解耦不足**：`verify_b32.py` 硬编码了 `HEAD`、`REPO`、`ALLOW['B32']`、`EXPECTED`、`holdouts`、`lineage_checks.py` 与 `review_checks.py`。若不切分“项目无关的核心核验层”与“可配置的 `pytest` 适配器”，该工具无法用于下一次真实前瞻评审。
  3. **缺少机器可读契约**：`agy-b32/finding-results.json` 仅有 `nodeid -> {finding, red, green}`，不包含预期失败原因、正控清单、未修项处置、双树摘要、命令白名单与阶段子命令接口（`freeze` / `verify-red` / `verify-green`）。
- **最小反例**：无上下文的新 Agent 读完 35 行草案，无法确定脚本应创建在哪、CLI 接收什么参数、以及 `gate_spec.json` 与 `gate_receipt.json` 的精确字段，只能再次写死一个仅能重放 B3.2 的专有脚本。
- **建议最小修订**：
  - 明确源码落点（经用户确认后归入版本控制仓库，如 `SkillCollections` 开发目录或 `play-book/tools/`，未验证前不改已安装共享 Skill）。
  - 明确两层结构：① **通用核心层**（树快照与白名单校验、双阶段 RED→GREEN 串联、全量 Finding 覆盖判定、统一 `gate_receipt.json` 与 Markdown 表生成，**零项目硬编码**）；② **首个后端适配器：`pytest` adapter**（由 `gate_spec.json` 声明 `python`、`pytest_args`、`probes`、`positive_controls`、`regression_nodes` 和可选 `extra_commands` 白名单）。
  - 在设计中给出最小 `gate_spec.json`、`gate_receipt.json` 字段表及 CLI 入口签名（如 `freeze`、`verify-red`、`verify-green`）。

---

### G-002 [P1 / Major] “有效 RED（命中指定断言和原因）”缺乏机器可判定机制，沿用 `verify_b32.py` 观察器无法拦截“假 RED”

- **文档位置**：`finding-to-probe-design.md:24,27`
- **对照源码**：`verify_b32.py:92-116`、`agy-b32/finding-results.json:1-85`
- **问题描述**：
  - 草案要求“必须命中该项指定的断言和原因，正控全绿。旧版本已绿、导入失败、超时、跳过或缺依赖均不构成有效 RED”，并将“把导入错误当 RED”列为必测负控。
  - 但 `verify_b32.py:92-104` 的 `Observer.pytest_runtest_logreport` **只记录 `[nodeid, when, outcome, wasxfail]`**，完全不采集失败异常类型（`exc_type`）与失败消息（`longrepr` / `reprcrash.message`）；`finding-results.json` 也只存 `"red": "failed"`。
- **最小反例（假 RED 绕过）**：
  - 测试函数体内写错模块名或属性名（如 `from tools.playbook_index import nonexistent` 或 `NameError`/`TypeError`），pytest collection 正常通过，在 `when == "call"` 阶段产出 `outcome == "failed"`。
  - 仅凭 `verify_b32.py` 现有观察数据，该用例会被误判为“有效 RED”；修复者随后只是把测试里的拼写改对（甚至根本没修生产 Bug），就能凑出 RED→GREEN 假闭环。
- **建议最小修订**：
  - 扩展 `Observer` 同时记录每个失败 report 的 `when`、`exc_type`（从 `call.excinfo.typename` 或 `report.longrepr.reprcrash` 提取）与规范化错误消息摘要；
  - 强制规则：**仅 `when == "call"` 允许构成有效 RED**，`setup`/`teardown`/collection 阶段失败一律判无效 RED（`FAIL/invalid_red`）；
  - 每条 probe 在 `gate_spec.json` 中声明 `expected_red` 匹配约束（至少包含 `allowed_exc_types` 如 `["AssertionError", "Failed"]` 及必含错误特征子串/正则，显式拒绝 `ImportError`/`ModuleNotFoundError`/`SyntaxError`/`NameError`/`AttributeError` 除非该 probe 明确指定该异常为预期缺陷现象）。

---

### G-003 [P1 / Major] 与 `cross-agent-review`（`common.py` / `continuation.py`）的“复用”表述与阶段 1A“不启模型、不耗轮次”存在架构冲突

- **文档位置**：`finding-to-probe-design.md:16-18,27`
- **对照源码**：
  - `SkillCollections/skills/cross-agent-review/scripts/common.py:253,1279-1340`
  - `SkillCollections/skills/cross-agent-review/scripts/continuation.py:17-122`
  - `SkillCollections/skills/cross-agent-review/scripts/review_fix.py:42-171`
- **问题描述**：
  - 草案声称复用 `common.py:1279`（`run_review_gate`）的锁、预算、轮次上限以及 `continuation.py:30`（`ReviewContinuation.check`）的超时恢复绑定，同时又声明阶段 1A“不启动模型、不自动修复、不消耗已用完的评审轮次”。
  - 核查源码可见：`run_review_gate` 是**驱动付费/跨模型 reviewer 子进程并消耗 `MAX_REVIEW_ATTEMPTS`/`MAX_SUCCESSFUL_REVIEWS` 计数**的编排器；`ReviewContinuation` 是绑定超时未完成 reviewer `session_id` 的续审器。阶段 1A 的纯本地确定性验证闸门**既不应调用 `run_review_gate`，也不应读写 `cross-agent-review` 的 `rounds.json` 计数器**，否则会误占评审额度或污染其状态文件。
- **最小反例**：若 Gate 复用 `common.py` 的同一 `marker_path`（`rounds.json`）加锁和计数，当某工件像 B3.2 一样已经用满 2/2 评审轮次时，Gate 会直接被 `round_cap_reached` 拒绝运行；反之若绕过计数器，则所谓“复用 `common.py:1279` 与 `continuation.py:30`”成为空话。
- **建议最小修订**：
  - 明确**松耦合只读分层**：
    1. `cross-agent-review` 继续独立管理“发起评审 / 超时续审 / 复审”的锁、轮次、预算与续审测试（`test_agy_continuation.py` 归其既有契约验证，不由 Gate 重复实现）；
    2. **Finding-to-Probe Gate（阶段 1A）** 作为独立本地确定性校验层，**仅只读引用**原评审产物元数据（`review_path` + `review_sha256`、`artifact_key`、`gate_id`，以及可选的只读 `summary.json` 校验），使用**自身独立的 `work_dir` 独占锁与 `gate_receipt.json`**（按 `spec_sha256 + tree_sha256` 实现幂等只读回执），绝不写入 `rounds.json`；
    3. 如未来需要复用代码原语，仅复用纯工作树校验逻辑思路（如 `review_fix.py:ReviewFix` 的 `--write-path` 路径规范化与防软链校验），不强绑 `run_review_gate`。

---

### G-004 [P1 / Major] 基线树物化（脏工作树 vs Git commit）与测试补丁施加方式未定义

- **文档位置**：`finding-to-probe-design.md:23-25`
- **对照源码**：`verify_b32.py:59-84,230-245`
- **问题描述**：草案写“冻结基线树、测试补丁……在新目录物化基线加冻结测试”，但真实工作流（包括本轮 B3.1→B3.2）被评审的旧版往往不是干净 commit，而是带有未提交变更的工作树快照；且探针测试既可能是新增测试文件，也可能是修改已有测试文件。草案未定义：① 基线树支持哪些来源（Git commit 或冻结目录快照 + `tree.json`）；② 测试补丁如何施加与防冲突（新增冻结文件列表 vs 严格 `git apply --check` 补丁）；③ 候选修复期间测试文件本身如何锁定禁止被实施者改动。
- **建议最小修订**：
  - 明确阶段 1A 支持两种基线输入：`base_ref`（干净 Git commit）或 `base_snapshot_dir`（已冻结旧版目录 + `tree.json` 哈希）；
  - 明确探针测试采用“冻结新增测试文件列表”（最简、零 merge 冲突）或可选 `unified diff`（通过 `git apply --check` 强校验），在 RED 与 GREEN 两个阶段使用**完全相同的冻结测试文件哈希**，且实施者的 `allowed_changes` 严禁包含冻结探针测试文件。

---

### G-005 [P2 / Medium] 缺少全量 Finding 登记与 P0/P1 豁免守卫，“漏绑 F-02”缺乏程序化抓手

- **文档位置**：`finding-to-probe-design.md:12,23,26-27`
- **问题描述**：草案要求“每项必验意见都要有映射……不能靠删条目通过”，并将“漏绑 F-02”列为负控。但若 `gate_spec.json` 只列“打算修的项”而不登记原评审的**全量 Finding 清单及每项处置态**，程序无法自动发现某条 P0/P1 被静默遗漏。
- **建议最小修订**：
  - `gate_spec.json` 强制包含 `findings` 全量表（B3.1 样例即 `F-01`~`F-06` 全部 6 条），每项含 `id`、`severity`、`source_line`、`disposition`（枚举：`required_fix` / `deferred` / `accepted_risk` / `false_positive` / `manual_only`）；
  - 硬规则：① 任意 `required_fix` 必须绑定 ≥1 条可执行探针（否则 `BLOCKED`）；② 任意 `P0`/`P1` 若 `disposition != "required_fix"`，必须填写非空 `waiver_owner` 与 `waiver_reason`（否则 `BLOCKED`）；③ 交付表原样输出全量 `F-01`~`F-06`，将 `deferred`/`accepted_risk` 显式保留为未关闭项，禁止自动改判已修复。

---

### G-006 [P2 / Medium] 前瞻试用的技术栈边界与 Phase 9.5 未提交工作树收敛未明确衔接

- **文档位置**：`finding-to-probe-design.md:5,17,31`
- **现状核实**：迁移工作树当前有 6 个已修改文件 + 13 个未跟踪文件（Phase 9.5 全套变更未提交）；而用户日常高频项目除 `pytest`（`play-book`、`qa-ai-search`）外，还包括 `unittest`（`SkillCollections`）与 Java/Maven（`gaotu-cms` 等）。
- **建议最小修订**：
  - 在设计中显式声明：阶段 1A 前瞻对照限定于 `pytest` 项目（若遇到 `unittest` / Maven 项目再按需新增薄适配器，不阻塞当前 1A）；
  - 建议将审定后的设计文档归档到正式仓库计划目录（而非长期留在 `~/.local/share/`），并由用户确认 Phase 9.5 是否先完成本地提交再启动阶段 1A。

---

## 3. 给 Codex 的最小修订清单

- [ ] **R-F01** / **P1** / 对应 G-001 / `finding-to-probe-design.md` / 明确源码归属目录（待用户确认放 `SkillCollections` 还是 `play-book`）；切分“项目无关核心层”与首个 `pytest` 适配器，明确剥离 `verify_b32.py` 中所有 `play-book`/B3.2 硬编码。 / **验收方式**：设计中核心层无任何项目路径/commit/B3.2 专属逻辑依赖。
- [ ] **R-F02** / **P1** / 对应 G-001、G-004 / `finding-to-probe-design.md` / 补齐最小 `gate_spec.json`、`gate_receipt.json` Schema、CLI 子命令流（`freeze` / `verify-red` / `verify-green`），以及基线树（commit 或冻结目录快照）和探针测试（冻结文件集）的物化规则。 / **验收方式**：无上下文实施者可直接按 Schema 写出解析与校验代码。
- [ ] **R-F03** / **P1** / 对应 G-002 / `finding-to-probe-design.md` / 明确扩展 pytest `Observer` 采集 `when`、`exc_type`、`message`，为每条探针定义 `expected_red` 匹配约束（强制 `when == "call"`，区分预期断言失败与 `ImportError`/`NameError`/setup 错误）。 / **验收方式**：可确定性拦截“测试函数内 `ImportError`/`NameError` 冒充 RED”的反例。
- [ ] **R-F04** / **P1** / 对应 G-003 / `finding-to-probe-design.md` / 修正与 `cross-agent-review` 的集成边界：阶段 1A 不调用 `run_review_gate`、不读写 `rounds.json`、不直接调 `continuation.py`；改为只读引用原评审元数据与哈希，使用 Gate 独立运行锁与幂等回执；“重复续审”归回适配器侧既有测试边界。 / **验收方式**：对已用满 2/2 轮次的 B3.2 工件，Gate 可独立运行且零污染 `rounds.json`。
- [ ] **R-F05** / **P2** / 对应 G-005 / `finding-to-probe-design.md` / 增加全量 `findings` 清单（如 `F-01`~`F-06`）与 `disposition` 枚举；P0/P1 非 `required_fix` 必须带 `waiver_owner` + `waiver_reason`，缺绑或无豁免即 `BLOCKED`。 / **验收方式**：漏绑 F-02 负控可被 Gate 自身程序化拦截。
- [ ] **R-F06** / **P2** / 对应 G-006 / `finding-to-probe-design.md` / 明确阶段 1A 前瞻对照限定 `pytest` 项目（`unittest`/Maven 留后续薄适配器），并注明审定后设计稿归入正式仓库路径。 / **验收方式**：文档范围与前瞻试用条件无落差。
