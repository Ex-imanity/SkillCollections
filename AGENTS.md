# AGENTS.md

本仓库（`SkillCollections`）用于维护可独立安装的 Agent Skills，每个 Skill 位于 `skills/<skill-name>/`。修改或新增 Skill 时先遵循 [CONTRIBUTING.md](CONTRIBUTING.md) 中的仓库布局、版本同步与文档规范。

## 编写与更新 Skill README 的硬性要求

编写 `skills/<skill-name>/README.md`（以及根 [README.md](README.md) 总览表描述）时，必须严格遵守 [CONTRIBUTING.md](CONTRIBUTING.md) 的「Skill README 编写规范」：

1. **面向人写，说人话**：`SKILL.md` 是给 Agent 读的规则，`README.md` 是给使用者读的说明。优先用清晰的小节、对照表、流程拆解和可改写示例，不要敷衍成几十行概述，也不要堆砌未解释的内部术语。
2. **用词准确，先亮局限和未覆盖范围**：开篇说清定位后，必须明确写出这个 Skill **做不了什么、设计上没覆盖什么**（例如只覆盖后端断言而不覆盖端上渲染/展示/交互）。禁止夸大覆盖度，禁止把局部能力写成端到端能力；根 `README.md` 的总览描述也要同样克制准确。
3. **写清输入与输出契约**：
   - 输入区分「必需 / 按需」，并说明 Agent 自行补齐与人工最小补项的边界。
   - 输出写清产物结构、关键字段/列、结论状态定义与汇总优先级，并给出一份脱敏后的最小输出样例。
4. **完整拆解 `SKILL.md` 规定的执行环节**：逐阶段说明主流程、特殊场景分支、异常/超时/阻塞处理和人工确认闸门，与 `SKILL.md` 严格一致——既不遗漏关键约束，也不编造不存在的能力。
5. **安装、风险与链接边界**：说明整目录安装方式、外部依赖与写操作/副作用风险；运行包内相对链接必须留在 `skills/<skill-name>/` 内；所有示例必须脱敏。

参考范例：
- 轻量化指引类 Skill：[skills/api-case-execution/README.md](skills/api-case-execution/README.md)
- 带脚本与外部写回闸门的完整工作流 Skill：[skills/case-p0-refresh/README.md](skills/case-p0-refresh/README.md)

## 提交前检查

每次修改后在仓库根目录运行并确认全部通过：

```bash
python3 tools/run_tests.py
git diff --check
```
