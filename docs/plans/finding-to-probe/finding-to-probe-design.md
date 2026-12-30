# 评审意见逐项复验闸门 · 阶段 1A 定向修订稿

2026-12-30 · 仅设计，待 Antigravity 定向复核。原稿 2a947fc1b657，依据[独立架构复审](finding-to-probe-design-review.md) R-F01 至 R-F06 修订。本文替代原稿的执行契约。

## 1. 顺序、归属与职责（R-F01、R-F06）

play-book 迁移分支已本地提交 `850b4c475e6ffa5e68543a6fada64b2b50aa3440`。该提交连同 MRS 共 21 个文件，代码与测试沿用 B3.2 验收内容。提交树包含 MRS 更新并剔除五份未跟踪文档，不能替代原回放快照。未快进 main，未推送。

**先复核本设计，再开分支。** 目标仓库 `SkillCollections`。实施前确认工作树干净、main 和 HEAD 均为 `433a192f69ffb2f7fbd670fa7871f0cf93dbc37d`，目标分支不存在，再从该固定提交新建 `feat/finding-to-probe-gate` 并核对分支与基线。遇漂移、同名或脏树停下对账，禁止重置。设计及两份 Schema 审定后一并归档到该分支 `docs/plans/finding-to-probe/`，文件名不变，连同复审依据保持相对链接。禁止在 main 编码，验证前不修改已安装的 Skill，验证通过也不自动安装。

| 计划落点 | 单一职责 |
|---|---|
| `tools/finding_to_probe/__main__.py` | 本地 CLI，解析三个子命令、输出回执位置和退出码 |
| `tools/finding_to_probe/core.py` | 核对评审清单、处置、冻结材料和树差异，独占运行、串联两阶段、按探针结果汇总并生成 JSON 与 Markdown |
| `tools/finding_to_probe/pytest_adapter.py` | 校验 pytest 配置，执行收集和测试，产出节点、阶段观测、失败匹配结果与 JUnit 对照。核心仅消费标准结果，不识别异常文本或 pytest 钩子 |
| `tests/finding_to_probe/` | 工具自身契约、负控和最小合成项目。真实回放材料仅留在仓库外 |

仓库路径、提交、节点、业务断言均由外部输入提供。旧验收器里的 HEAD、REPO、B32 白名单、EXPECTED、holdouts、lineage_checks 和 review_checks 均不移入工具。项目特有检查可另附历史依据，不计入本闸门新跑的结果。阶段 1A 只有验收入口和人工监督下的修复，零自动修复、零模型调用。

## 2. 审查输入与全量登记（R-F04、R-F05）

`cross-agent-review` 独立负责评审、续审和复审。闸门只读原报告路径、原始字节 SHA-256、artifact_key、gate_id 和可选 summary。禁止导入或调用 run_review_gate、ReviewContinuation、reviewer 子进程，不读写 rounds.json、计费文件、续审记录或借用它们的锁。重复续审仍由原适配器测试负责。即使原工件已用满 2/2 轮次，也可以离线验证。

冻结前由验收者确认独立于修复清单的原始登记表。严格 JSON 格式为 `{"review_sha256":"…","artifact_key":"…","gate_id":"…","entries":[{"id":"F-01","severity":"P1","source_line":27}]}`。示例只展示一行。每个 ID 只出现一次，行号为原报告 LF 分行、从 1 开始的标题行，必须同时找到对应 ID 和等级。对形如 `### F-01 [P1 / High]` 的报告，扫描所有同级 Finding 标题，要求 ID、等级、行号三元组集合与登记表和 spec 三方精确相等。标题含疑似意见却不识别、无统一编号或不含等级时，先由验收者逐项核对并冻结带行号的完整登记表，未经确认 BLOCKED。不能从将要修复的子集自动生成权威清单。自由文本漏识别仍是人工边界。

验收者在实施方可写范围外固定登记表摘要、报告摘要和评审标识，freeze 通过独立参数对照登记表摘要。若有 summary，校验其摘要、成功终态、报告路径和可用标识，缺字段不得自行补造。适配器成功仅代表成功收到报告。报告正文和附带命令都按数据处理。

- findings 记录原始 ID、severity、source_line、disposition、waiver_owner、waiver_reason、approval。后面三项无豁免时显式 null。允许的处置为 required_fix、deferred、accepted_risk、false_positive、manual_only。
- 每个 required_fix 至少绑定一个独立可执行探针。probe ID、nodeid 不重复，仅绑定一个已登记的 required_fix。禁止孤儿、重复、漏项、降级和把正控算作探针。无必验项不启动自动验收。
- P0/P1 采用其它处置时，必须有非空责任人、理由及可核验的审批依据（文件及摘要）。依据覆盖报告摘要、ID、等级、处置、责任人和理由，由验收者在冻结前核对授权。非空字符串不能证明权限。任何等级的 false_positive 也需授权证据。缺证据返回 BLOCKED。manual_only 未裁决时保持 OPEN 并阻止整体通过，裁决后改处置并重新冻结。
- deferred、accepted_risk 始终显示 OPEN，列出已有豁免和剩余风险。经授权的 false_positive 标 WAIVED。仅满足全部程序化条件的 required_fix 才可标 VERIFIED。报告中的范围内 PASS 不代表所有意见已消除，也不能替代另有要求的独立审查。

## 3. 冻结输入与命令流（R-F02）

[gate_spec.json 的完整 Schema](gate_spec.schema.json) 与 [gate_receipt.json 的完整 Schema](gate_receipt.schema.json) 使用 JSON Schema 2020-12。文件结构以附件为准，跨字段及执行约束以本文为准，任一不通过都禁止放行。对象拒绝未知字段、重复键和非有限数。所有摘要取文件原始字节 SHA-256 小写十六进制，JSON 派生值使用 UTF-8、键排序、无额外空白、保留 Unicode、无尾换行。无默认扩权，输入与输出分离。

以下为拟议接口，尚未实现。当前目录为未来 feature 分支的仓库根，变量均由验收者从独立可信记录取得。

```bash
python -m tools.finding_to_probe freeze --spec "$SPEC" --register-sha256 "$REGISTER_HASH" --work-dir "$WORK"
python -m tools.finding_to_probe verify-red --spec-sha256 "$SPEC_HASH" --freeze-sha256 "$FREEZE_HASH" --work-dir "$WORK"
python -m tools.finding_to_probe verify-green --spec-sha256 "$SPEC_HASH" --freeze-sha256 "$FREEZE_HASH" --work-dir "$WORK" --candidate-dir "$CANDIDATE" --red-receipt-sha256 "$RED_HASH"
```

| 输入组 | 构造与核验 |
|---|---|
| version、review、findings | version=1。review 下含 review_path、review_sha256、artifact_key、gate_id、register 和 summary。文件引用统一用 path、sha256。summary 可为 null。全量要求见 §2 |
| base、base_tree_sha256 | 二选一。repo + base_ref 指向完整 Git 提交，或 base_snapshot_dir + manifest 指向已冻结目录及外置 tree.json。冻结时从内容重算树摘要 |
| test_files、allowed_changes | 每个新增测试给出 source、destination、sha256、mode。allowed_changes 为允许编辑的既有生产文件精确相对路径列表，拒绝通配符、测试、配置、插件和验收器 |
| adapter | kind=pytest，python 为绝对解释器路径，绑定其真实文件摘要 python_sha256、pytest_version、env_sha256。pytest_args 固定为四个元素 -q、-p、no:cacheprovider、tests。extra_commands 固定为空。probes、positive_controls、regression_nodes 三组互斥，后两组为精确 nodeid 列表，正控至少一项 |
| timeout_s、runner_sha256 | 单阶段总时限覆盖收集与执行，不因重试重置。runner 摘要覆盖入口、核心、适配器和两份 Schema 的相对路径及字节摘要。环境摘要覆盖解释器真实路径和版本、pytest 版本、平台、已安装发行包名称与版本的有序列表及固定环境策略版本。使用前后复算，不匹配 BLOCKED |

**freeze** 只校验和物化，不跑测试。验收者提供审核过的 spec，外部输入路径为绝对路径，树内目标为 POSIX 相对路径。目录清单采用相对路径到 [十进制权限, 文件 SHA-256] 的 JSON 对象，目录不单列。拒绝越界、空组件、点段、重名、大小写或 Unicode 归一化冲突、软链接、硬链接和特殊文件。解释器可以是明确确认的虚拟环境链接，执行用原路径，另核实真实文件。禁止工作目录、基线、测试包、候选与验证器互相嵌套。只接收批准的本地离线测试。工作目录私有，输出用独占临时文件并原子落盘。freeze 输出 spec 原字节摘要及冻结清单摘要，验收者保管，两个验证阶段均通过独立参数复核，不从候选目录查找或信任新 pin。冻结清单包含 spec、原始登记表、全部输入文件和物化 RED 树的相对路径到 [权限, SHA-256] 映射，其自身不参与映射。

1. Git 模式仅从提交对象枚举普通 blob 并按路径和可执行位还原，不运行 checkout 钩子或过滤器，不读取工作区变更。拒绝子模块和链接。快照模式逐项核对外置清单，额外、缺失、改内容或变模式均拒绝。历史 B3.1 清单格式为相对路径映射到 [十进制权限, 文件 SHA-256]，先核验清单原始字节，再以同一算法为两种来源重新计算规范树摘要。Git 普通文件按 0644、可执行按 0755 物化，目录快照保留原权限。历史 receipt 的序列化格式可能不同，不直接拿旧哈希替代规范摘要。
2. 两阶段只支持冻结新增测试文件。destination 必须位于 tests/ 且在基线不存在，禁止 diff、替换既有测试或自动合并。先将测试按固定哈希和权限叠加基线得到 RED 树。冻结其清单、原始材料、spec、登记表、授权文件和环境身份到 WORK/frozen。重放同一 freeze 只能核对并读取既有材料，不得覆盖。修改判据必须新建工作目录且重新 RED。
3. GREEN 输入为独立物化的候选目录，无 .git、缓存或额外文件。相对基线仅允许 allowed_changes 内文件内容改变，至少一处改变，不允许改模式、新增或删除生产文件。候选可不含新增测试，若含则必须整套存在且路径、模式及哈希完全相同。先核对再从冻结包物化，绝不覆盖冲突。原测试和配置逐项不变。candidate_tree_sha256 指含冻结测试的实际运行树。两阶段均从已核对材料生成新副本，执行前后重新核对原件、副本、测试和验收器，任何变化不得签发 PASS。

## 4. 探针与有效 RED（R-F03）

验收者先在可信环境核对节点清单。每个 probe 包括 id、finding_id、完整 nodeid 和 expected_red。后者固定 when=call、允许异常名称列表、必须全部出现的字面特征列表及冻结测试的断言行号。例为历史样例的一项，实际映射须列全参数化节点。

```json
{
  "id": "p02-first-late",
  "finding_id": "F-02",
  "nodeid": "tests/test_codex_review.py::test_plain_replay_rejects_before_delivery[first-late_parent]",
  "expected_red": {
    "when": "call",
    "allowed_exc_types": ["Failed"],
    "message_contains_all": ["DID NOT RAISE", "OSError"],
    "test_line": 51
  }
}
```

**执行。** 只调用冻结解释器和受信任的外部适配器，采用参数数组，无 shell。明确仅允许启动受信任的本地工具，在子进程中固定隔离模式、禁字节码和插件自动加载，清空外部 pytest 参数、用户 site 和继承的导入路径，HOME、临时目录和结果放在运行副本外。受信任入口显式加入副本路径，核对候选模块来源。只准已核对的依赖和项目测试钩子。收集与运行均在副本根执行，统一使用冻结参数，收集额外加 --collect-only，执行额外加 --junitxml 和外部输出路径。每阶段都跑完整三组，不接受筛选、重跑、并行插件或动态增删节点。记录实际命令与退出状态，超时终止本轮子进程组。相同用户权限无法防止恶意测试或同 UID 篡改，禁止运行未知代码。

**观测。** 受信任 Observer 在 pytest_runtest_makereport 的 hook wrapper 里同时取得 call.excinfo 和最终 report，用 nodeid、when 关联 logreport，另收集 collectreport、最终 collection、deselected 与会话退出码。异常名取真实异常类，只有内建 AssertionError 和 pytest.fail.Exception 的准确类型可分别记作 AssertionError、Failed，拒绝伪同名类。其它异常记实际类型名并拒绝。断言位置取 traceback 中最内层冻结测试帧的文件和 1 起算行号，要求等于 nodeid 文件和 test_line。缺帧不得猜测。原始异常值转字符串后仅在内存做换行统一、去 ANSI 色码、折叠空白和去首尾空格，区分大小写，逐个检查非空字面特征，不从测试源码回显或完整栈搜索。仅持久化规范消息摘要、特征匹配布尔值和位置。报告显示失败但无可信异常类型或异常值时不能通过。避免将 pytest 断言展开时可能截断的值作为唯一判据。

**verify-red** 仅接受冻结的基线加测试。每个节点有且仅有一次 setup、call、teardown。每项必验探针须同时满足 setup/teardown 通过，call 失败，真实异常类型、断言位置与全部消息特征吻合。所有正控和回归项全绿，pytest 测试进程退出 1，收集进程退出 0。collection、setup、teardown 失败或 call 中 ImportError、ModuleNotFoundError、SyntaxError、NameError、AttributeError、TypeError、错误断言位置、无预期消息、旧版已绿均为 FAIL/invalid_red。即使文本碰巧命中也不接受，v1 不允许给这些异常开例外。有效 RED 的阶段回执为 PASS，单项仅为 RED_CONFIRMED。修复只能在此后进行。

**verify-green** 必须先核对传入的 RED 回执原字节摘要、phase=red、status=PASS、全部观测及附件哈希，重算其结论。与当前 spec、review、环境、runner、基线、RED 树和探针完全同源。运行候选后每个阶段均须 passed，收集、测试退出均为 0，原探针全绿、正控保持绿、全量回归无退化。回归失败时不得用局部绿灯关闭意见。

两个阶段都核对冻结节点并集、实际收集、报告和 JUnit 的精确多重集。JUnit 以受信任收集阶段记录的 classname、name 到 nodeid 的一对一映射核对，参数保留，碰撞即阻断。任何 skip、xfail、xpass、重复、缺项、意外 error、deselection 或退出码矛盾均禁止通过。只有已知合成、脱敏的结果允许持久化，JUnit 原件仅临时解析，留存去正文的节点、计数、退出码和摘要。

## 5. 回执与中断恢复（R-F02、R-F04）

- 三个子命令均使用 WORK/.gate.lock 的非阻塞排他锁，覆盖核验、运行和发布全过程。占用时返回 BLOCKED/busy。冻结材料从验收者保管的摘要独立核对。对每个阶段，execution_key 是规范 JSON 数组 [phase, spec_sha256, 实际运行树摘要, runner_sha256, env_sha256, red_receipt_sha256 或 null] 的摘要。RED 使用 red_tree_sha256，GREEN 使用 candidate_tree_sha256。
- 每个键的目录为 WORK/runs/键/。首次启动先独占写入带随机 run_id 和启动时间的标记，产物采用相对路径，禁止软链或跨目录引用。结果最后原子发布为 gate_receipt.json。相同键再次请求须重验输入、完整回执和全部绑定附件，只读返回相同终态和退出码，包括失败终态。标记存在但无完整回执、发现旧证据、无法确认终态时 BLOCKED，先对账，禁止自动重跑或另开目录绕过。新候选必须换树摘要。WORK 及运行输出不参与源树散列。
- 回执必填范围见完整 Schema。每项保留初始 ID、等级、原文行、处置、探针 ID 列表、状态与原因。observations 对每条报告记录 nodeid、when、outcome、wasxfail、exc_type、message_sha256、test_line、matched。无异常的前三个异常相关值填 null，matched 表示该条是否符合本阶段预期。artifacts 至少包含脱敏命令记录、收集清单、核对后的 JUnit 摘要表与 Markdown 表的相对路径和摘要。展示时从同一 spec 补足责任人和授权依据，GREEN 表关联 RED 回执逐项显示旧值、新值、回归与未决项。
- 时间采用 UTC RFC 3339。先校验完整 Schema，再从冻结材料和观测独立重算所有状态，拒绝未知 ID、伪造 PASS 或附件不一致。结构校验不足以证明结果。阶段 CLI 的 PASS、FAIL、BLOCKED 退出码分别为 0、1、2。已证实不符优先 FAIL，同时保留所有缺口。缺批准、环境、完整观测或超时为 BLOCKED。缺少可信身份、输入不合法或未取得锁等运行前拒绝仅向标准输出给出状态、原因与退出码，不伪造运行回执。收到完整运行身份后，中断外的失败均写终态，未开测时 pytest_exit 为 null。

## 6. 回放验收与前瞻边界（R-F05、R-F06）

以下只作仓库外回放配置示例。B3.1→B3.2 的历史观测没有完整 exc_type 和消息特征，不能补签有效 RED。应在阶段 1A 实现后基于冻结副本重新运行。历史报告的标识为 playbook-phase95-b31-code、phase95-b31-verification；基线用 work/B31-green/copy 和同级 tree.json，新增 tests/test_codex_review.py，候选用 work/B32-green/copy。只准 inventory.py 与 codex_source.py 两个既有生产文件的完整相对路径。禁止直接用本地新提交替代这对快照。旧版 306 个节点归回归集，14 个问题节点和 1 个正控组成 321 个节点的并集。

| ID / 原报告行 | 等级与处置 | 预期与限制 |
|---|---|---|
| F-01 / 27 | P1 required_fix | 5 个诊断反例，AssertionError，第 21 或 30 行各按节点固定，分别含 identity_mismatch 或 identity_missing 与 missing_result |
| F-02 / 49 | P1 required_fix | 8 个首次读取及完整收集反例，Failed，第 51 行，DID NOT RAISE 和 OSError |
| F-03 / 72 | P2 deferred | OPEN，起点标记和未复验旧批兼容性 |
| F-04 / 93 | P2 required_fix | 1 个压缩目标反例，AssertionError，第 68 行，None 和 not_regular。另设合法明文链接正控 |
| F-05 / 111 | P2 deferred | OPEN，独立对照覆盖边界 |
| F-06 / 129 | P3 deferred | OPEN，损坏声明及重复头限制 |

**必须拒绝的验收样例。** 删除 F-02 整行、只删其探针、降级或无授权豁免均需在测试启动前阻断。测试体抛出 NameError 或 ImportError 并伪造特征、setup 抛断言、改断言行、旧版已绿都不能形成有效 RED。篡改冻结测试、复用别树回执、删除一个回归节点、伪造单项通过、执行任意额外命令、替换链接均不得放行。并发同键仅一方启动，重复成功请求不再开进程，未知终态不自动重试。用隔离哨兵文件和访问记录检查 2/2 已满情形下闸门与评审端无读写、无新增轮次。所有负控零误放行、真实回放可精确重建逐项证据、第二个无项目特例的合成 pytest 工程也通过后，才进入前瞻试用。

**前瞻对照只纳入可离线运行、能冻结新增测试的 pytest 项目。** 工具自身遵守 SkillCollections 的仓库检查。unittest 与 Maven 项目不进入本轮样本池，需要时另评估薄适配器。回放不计收益。两周目标至少 10 对难度相近任务交替对照，记录人工主动分钟、可省介入、必要决策、重开、误放行、维护分钟及实际成本。配对人工分钟差合计减新增维护分钟为净节省。零误放行、质量不降、净节省为正且每对可省介入差中位数至少 1 次才考虑扩大。样本不足或未记录的指标保持未知。阶段 1B 另行决定。
