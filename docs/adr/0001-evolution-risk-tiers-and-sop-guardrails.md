# ADR-0001: 自进化转正的变更分级与 SOP 护栏

- 日期：2026-12-25
- 状态：proposed（AI 起草；人工审阅后改 accepted）
- 参与者：AI 助手（ZCode）、仓库维护者（待审）
- 关联：`docs/EVOLUTION.zh-CN.md`、`CHANGE-POLICY.md`、`docs/adr/0003`

## 背景（Context）

自进化内环默认关闭。一旦开启：三轴自评审全过即「零人工」转正（`evolution/lib/orchestrator.py` 的 `adopt` 调用），
并把 `sop_addendum` **append 到多端客户端 `SKILL.md`**（`evolution/lib/adopter.py:propagate_sop`；
目标目录见 `evolution/evolution_config.example.json` 的 `skill_targets`）。

自进化的输入是**用户 trace / correction / reply**（不可信内容），输出却包含会传播给客户端 AI 读的**指令文本**（SOP）。
按 OWASP Agentic Top 10 2026 的 ASI01（目标劫持）/ ASI06（记忆与上下文投毒）这是需要单独治理的写路径。

## 决策（Decision）

1. **保留数值策略的零人工**：`rag_policy.json`（键白名单 + 数值安全范围 + gate v2 + holdout + 备份/回滚）与
   `domain_words.txt`（≤ 500 词）继续自动转正——可逆、可验证、有硬门禁。
2. **SOP 增补按 R2「可执行内容」加护栏**（不改「零人工」主流程，但加三道闸）：
   - **注入扫描**：`patch_apply.SOP_INJECTION_PATTERNS`，命中 → `errors`（走既有重试 ≤2 次 → 废弃）；
   - **只追加不覆盖** + 按 run 标记可**一键回滚**：`adopter.rollback_sop` + `evo_cli rollback-sop --run-id <run>`；
   - **记录**：`adopt` 返回 `sop_propagated` / `sop_failed` / `sop_rollback_cmd`。
3. **明确「永不进进化范围」**：引擎代码、`gate.py` 阈值、`evolution_config.example.json` 的 thresholds / skill_targets、
   `schema.sql`、`evolution/test/**`、`scripts/**`（与 `EVOLUTION.zh-CN.md` §0 的「引擎代码永不进进化范围」对齐并写死）。

## 备选方案（Alternatives）

| 方案 | 放弃原因 |
|---|---|
| A. 维持现状（全部零人工） | 用户样本可被注入文本，SOP 会传播到客户端，缺硬扫描与回滚 |
| B. 全部要人审 | 违背 `zero human intervention` 设计初衷；数值策略已有强门禁 |
| C. 分级（本决策） | 数值 auto、文本型 SOP 加护栏；成本最小、可逆 |

## 后果（Consequences）

- 正向：SOP 文本获得注入防线与回滚手段；数值策略仍零人工。
- 成本：新增扫描 / 回滚函数与 10 条测试；SOP 候选被拒时触发既有重试（上限 2 次）后废弃。
- 误报面：正常中文业务规则不受影响（有正例测试）；若合法 SOP 需要外链等，需人工调整模式或走 R2 变更。

## 验证方式

- `evolution/test/test_sop_guard.py`（10 条）；`node scripts/verify.mjs` 全绿（105 evolution tests）。
