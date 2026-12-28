# Architecture Decision Records（ADR）

一决策一文件：`NNNN-kebab-case.md`。

- **状态**：`proposed`（AI 起草、未获批，仅记录）/ `accepted`（有约束力）/ `superseded`（仅历史）。
- **只保留当前文本**：git 历史就是 changelog；实质修改在 `Date:` 后加 `Updated:`；被取代加 `Superseded-On:` / `Supersedes:`。
- **非平凡过滤器**：只有「另一个工程师可能做出不同选择」才写 ADR（bug 修复与实现细节不写）。
- **AI 生成的 ADR 默认 `proposed`，人审后改 `accepted`**。
- 模板：标题 / 日期 / 状态 / 背景 / 决策 / 备选方案 / 后果 / 验证方式。

## 索引

| 编号 | 标题 | 状态 | 日期 |
|---|---|---|---|
| [0001](0001-evolution-risk-tiers-and-sop-guardrails.md) | 自进化转正的变更分级与 SOP 护栏 | proposed | 2026-12-25 |
| [0002](0002-verify-single-entry-and-tests-in-repo.md) | 统一验证入口 `scripts/verify.mjs` 与测试入库 | proposed | 2026-12-25 |
| [0003](0003-sop-addendum-injection-scan-and-rollback.md) | SOP 增补的注入扫描与可回滚传播 | proposed | 2026-12-25 |
| [0004](0004-evo-run-audit-fields.md) | evo_run 审计字段（转正指纹 / 门禁结论 / 判官快照 / 转正结果） | proposed | 2026-12-28 |
| [0005](0005-sop-shadow-mode.md) | SOP 增补默认影子模式（sop_shadow）+ promote-sop | proposed | 2026-12-28 |
| [0006](0006-mutation-smoke-and-mutmut.md) | 变异测试冒烟（零依赖 mutation_smoke.py；mutmut 试跑失败记录） | proposed | 2026-12-28 |
