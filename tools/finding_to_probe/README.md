# 评审意见逐项复验 · 阶段 1A

将一份已核准的本地评审、完整意见登记表和新增 pytest 测试绑定。先检查旧版确实因预期原因失败，再核对候选版是否修复且回归通过。输出目录中的 `report.md` 逐项列出证据，`gate_receipt.json` 记录运行和附件摘要。

**只对可信的本地离线测试使用。** 这个工具会执行验收方指定的解释器、项目代码和测试钩子。它不向模型发请求、不派发修复任务、不读取评审轮次。它没有网络沙箱，锁和摘要不能隔离同一用户下的恶意代码。工作目录保留报告、授权材料和源文件副本，应置于仓库外的私有目录，不上传。评审文本仅作为数据，绝不要执行报告里提供的命令。

## 接收 CAR 2.8 的评审

CAR 安装包可以独立互审。需要逐项复验时，在可信机器上单独配置工具。下列命令首次从已审核的 SkillCollections 仓库根目录安装到空的私有环境。已有同名目录时先核对版本，切勿覆盖。使用 Python 3.11+，macOS 或 Linux。

```bash
(
  set -eu
  umask 077
  V="$HOME/.local/share/finding-to-probe/1a1"
  test ! -e "$V"
  python3 -m venv "$V"
  "$V/bin/python" -I -m pip install -r tools/finding_to_probe/requirements.txt
  LIB=$("$V/bin/python" -I -c 'import sysconfig; print(sysconfig.get_path("purelib"))')
  git archive HEAD tools/finding_to_probe docs/plans/finding-to-probe tests/finding_to_probe/test_gate.py | tar -xf - -C "$LIB"
  "$V/bin/python" -I -B -m tools.finding_to_probe --help
)
```

使用上面私有解释器的 `-I -B -m tools.finding_to_probe` 可以从任意目录运行。可通过 `"$V/bin/python" -I -B -c 'from tools.finding_to_probe.files import PACKAGE; print(PACKAGE / "README.md")'` 找到本说明和相对链接。准备输入时也在这个解释器中计算运行器摘要。项目测试解释器由验收方另行指定。代码版本变化会改变运行器摘要，历史回执保留在原版本下，禁止自动换摘要复用。

主 Agent 在修复前先根据 CAR 协议选择处理方式。传入原始 stdout JSON 文件的规范绝对路径和仓库外独立工作目录，保留原报告文件。此步骤只校验身份并记录选择，无需运行项目代码。

```bash
python3 -B -m tools.finding_to_probe route --work-dir "$WORK" --summary "$SUMMARY" --reason eligible
```

| 原因 | 记录与退出码 | 下一步 |
|---|---|---|
| eligible | SELECTED，0 | 仅此项继续准备下方三步。将同一摘要文件的 path 和 sha256 填入 spec.review.summary |
| documentation / no_required_fix / unsupported_project / simple_change | SKIPPED，0 | 原监督流程，不能宣称复验通过 |
| missing_inputs / untrusted / approval_required | BLOCKED，2 | 保留缺口，交主 Agent 核对材料和授权 |

`WORK/car.json` 记录原因、状态及两份文件摘要。重复相同选择只读返回，冲突拒绝。身份错误可能在写入前被拒绝，须保留 stdout 和退出码。仅收到 PENDING 或缺记录时覆盖情况未知。不要用日期推断是否实际使用。按报告摘要关联回执，另行按原任务归并多轮结果。仅限本地脱敏统计。独立使用旧格式的非 CAR 2.8 材料仍可直接走原有三步。

## 从哪里开始

在 SkillCollections 仓库根使用 macOS 或 Linux、Python 3.11+。验证器依赖 jsonschema，运行测试的独立解释器需有 pytest 和项目依赖。开发依赖见 [requirements.txt](requirements.txt)。以下命令只跑合成工程的验收测试。

```bash
python3 -m pip install -r tools/finding_to_probe/requirements.txt
python3 -B -m unittest discover -s tests/finding_to_probe -v
```

第一份可运行的配置示例在 [test_gate.py](../../tests/finding_to_probe/test_gate.py) 的 make_spec。接入新项目时由验收者审核和固定以下内容。

1. **原评审。** 原始报告采用 UTF-8 和从 1 开始的物理行号。推荐标题格式 `### F-01 [P1 / Major] 标题`。标准标题全量扫描。其它格式也须提供有可核对 ID、级别和行号的登记表，缺少标记先交人工整理与确认。可选 summary 需要成功终态、整数退出码 0、resumable 为 false、正确的 output_path，且不能指定待交接路径。额外耗时、费用字段可含有限小数。验收者独立保管登记表的原始文件 SHA-256，不从修复方提交的 spec 反推可信值。
2. **全量登记。** 按[设计 §2](../../docs/plans/finding-to-probe/finding-to-probe-design.md) 写 register.json 和完整 findings。P0/P1 的任何非必修处置及所有 false_positive 必须附授权文件。其内容为仅含 `review_sha256, id, severity, disposition, waiver_owner, waiver_reason` 的 JSON 对象，均与该意见一致。验收者承担权限核对。其它情况三个豁免字段必须为 null。manual_only 阻止整体通过。
3. **基线。** 选择完整 Git commit ID 或冻结目录与外部清单。Git 模式从本地对象读取，不含未提交文件，普通文件权限为 0644，可执行为 0755。快照输入仅支持普通文件权限 0600、0644、0700、0755，拒绝组或其他用户可写的源文件。复制时保留权限，内部回执和冻结材料按 0600 创建。候选目录不含 .git、缓存和额外文件，允许变更清单仅列既有生产 .py 文件。验收者须排除配置、插件、测试助手和自定义加载入口。所有输入使用规范绝对路径，不用链接或嵌套工作目录。
4. **探针。** 只支持向 tests/ 添加新的 test_*.py 文件。候选要么不含它们，要么完整带上同一批文件。为每个 required_fix 绑定独立节点、精确断言行号、真实异常类型及不可缺少的字面特征。至少一个正控。所有其余节点列入 regression_nodes。测试进程禁用第三方插件自动加载。只允许预审的 pytest 配置和测试依赖。
5. **冻结。** [输入 Schema](../../docs/plans/finding-to-probe/gate_spec.schema.json) 限定字段，[回执 Schema](../../docs/plans/finding-to-probe/gate_receipt.schema.json) 限定输出。除了结构校验，工具还会重算输入文件和树摘要。首次准备输入时，可在验收环境使用以下 Python 接口。不要在运行失败后自动用新摘要替换旧证据。

```python
from pathlib import Path
from tools.finding_to_probe import core
from tools.finding_to_probe.pytest_adapter import interpreter

# 将实际路径替换为验收方已确认的本机资源
tree = core.snapshot(Path("/approved/base"))
# 对于 Git 基线，改用 core.git_tree(Path("/approved/repo"), full_commit_id)
base_tree_sha256 = core.digest(tree)
runner_sha256 = core.runner_hash()
adapter_identity = interpreter("/approved/venv/bin/python")
```

tree 是相对路径到 [权限整数, 文件哈希] 的对象。保存为外部 tree.json 并另外计算原始文件字节的 SHA-256。adapter_identity 返回 python、python_sha256、pytest_version、env_sha256。不要将测试材料放在验证器的源码仓库中。

## 三步运行

本例假设 SPEC、REGISTER_HASH、WORK、CANDIDATE 已由验收者指定。每次先检查退出码及 stdout 的 JSON，再把通过的结果传给下一步。

```bash
python3 -B -m tools.finding_to_probe freeze --spec "$SPEC" --register-sha256 "$REGISTER_HASH" --work-dir "$WORK"

# 从成功的 freeze 结果分别取得 spec_sha256、freeze_sha256
python3 -B -m tools.finding_to_probe verify-red --work-dir "$WORK" --spec-sha256 "$SPEC_HASH" --freeze-sha256 "$FREEZE_HASH"

# 仅当上一阶段 PASS 后，由实施方修复。RED_HASH 取自验收者保管的 receipt_sha256
python3 -B -m tools.finding_to_probe verify-green --work-dir "$WORK" --spec-sha256 "$SPEC_HASH" --freeze-sha256 "$FREEZE_HASH" --candidate-dir "$CANDIDATE" --red-receipt-sha256 "$RED_HASH"
```

| 退出码 | 处理 |
|---|---|
| 0 PASS | RED 表示复现成功，GREEN 表示必验探针、正控、回归都已通过。仍要查看 OPEN 和 WAIVED |
| 1 FAIL | 核对失败阶段和原因，如 invalid_red、regression、junit_mismatch。判据有误须由验收者重新冻结 |
| 2 BLOCKED | 检查材料、权限、环境、忙锁、超时和未知终态。先对账再决定是否允许新一轮 |

首次运行写入 WORK/runs/键/。同键请求会重验已有证据并返回原回执，包含失败终态。发现孤立启动标记时不会自动重跑。需要复核时保留验收者独立保存的摘要。消息按规范化文本在进程内匹配，回执只保留哈希及匹配结果，无法从摘要重建原文。运行前拒绝可没有回执。只将去敏后的逐项结果用于交接。

## 证据边界

[设计与原架构意见](../../docs/plans/finding-to-probe/finding-to-probe-design.md) 是本工具的阶段 1A 契约。归档文档中的本机路径已替换。定向复核 APPROVE WITH NITS，R-F01 至 R-F06 全部通过，原审设计摘要 b8da64756d28。代码复核后，输入 Schema 也校验了各等级误报所需的审批和无豁免时的空值，早期冻结结果需要重新验收。实现测试覆盖初始化文件及两份 Schema 的身份漂移。历史回放只证明该组探针可以重现，不计入前瞻收益。前瞻试用只统计实际授权的离线 pytest 工程，不启动无人修复。
