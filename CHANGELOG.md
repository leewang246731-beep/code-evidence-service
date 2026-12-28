# CHANGELOG

> 每次改动追加一条；格式：`## <YYYY-MM-DD> · <R0|R1|R2> · <一句话>`（规范见 `CHANGE-POLICY.md`）。

## 2026-12-28 · R1 · P1 补齐：evo_run 审计字段 / SOP 影子模式 / 变异测试冒烟 / §18.2 可复现化

- **改了什么**
  - 新增：`evolution/migrations/2026-12-28-evo_run-audit.sql`、`scripts/mutation_smoke.py`、
    `evolution/test/test_audit_and_shadow.py`、`evolution/test/conftest.py`、
    `docs/adr/0004-evo-run-audit-fields.md`、`0005-sop-shadow-mode.md`、`0006-mutation-smoke-and-mutmut.md`
  - 修改：`evolution/schema.sql`（evo_run +9 审计列）、`evolution/lib/db.py`（`RUN_AUDIT_FIELDS`；`update_run` 白名单扩展；`get_run` 选新列 + 旧库回退）、
    `evolution/lib/orchestrator.py`（new_run 存 `judge_snapshot`；adopt 后写审计字段）、
    `evolution/lib/adopter.py`（`stage_sop_shadow` / `promote_sop`；adopt 默认影子 + 返回 `prev_pointer_sha256` / `sop_shadowed` / `sop_promote_cmd`）、
    `evolution/evo_cli.py`（`promote-sop --run-id`）、`evolution/evolution_config.example.json`（`sop_shadow: true`）、
    `evolution/test/test_e2e_smoke.py`（适配影子模式）、`scripts/verify.mjs`（`--mutation` 可选步骤）、
    `docs/ARCHITECTURE.zh-CN.md` §18.2（改写为可复现 verify 结果）、`docs/EVOLUTION.zh-CN.md`（补充说明）、
    `AGENTS.md` / `CHANGE-POLICY.md` / `README*.md`（同步）
- **为什么**：补齐 2026-12-25 HANDOFF 的遗留与 P1 项；§18.2 历史数字改为可复现；evo_run 可审计（候选/基线指纹、门禁结论、判官快照、转正时间/方式）；SOP 增补默认影子化（人审后 promote）；变异冒烟检验安全阀测试有效性。
- **怎么验证的**：`node scripts/verify.mjs --mutation` → **6/6 步通过**：js-syntax 34 文件 · js-tests 6 pass · py-evolution **113 tests OK (skipped=1)** · py-rag 8 OK (skipped=2) · secret-scan clean · mutation-smoke **KILLED 8/8**。
- **备注**：mutmut 3.10.0 在本机 Windows 试跑 worker 崩溃（`MutantGenerationWorkerDiedException`，`--max-children 1/2` 均失败）→ 改用零依赖 `scripts/mutation_smoke.py`（ADR-0006）。已有 MySQL 旧库需执行 `evolution/migrations/2026-12-28-evo_run-audit.sql`（不迁移也能跑，`get_run` 回退旧列）。
- **回滚**：`git revert <commit>`；SOP 传播后 `evo_cli rollback-sop --run-id <run>`。
- **备注 2**：CI workflow 以模板 `docs/ci/verify.workflow.yml` 入库（推送 token 无 `workflow` scope）——复制到 `.github/workflows/verify.yml` 即启用；其余 CI 内容照常。
- **依据**：`docs/adr/0004`、`0005`、`0006`

## 2026-12-25 · R1 · 治理补全：贡献者规则 / 统一 verify / 自进化 SOP 注入防护与回滚

- **改了什么**
  - 新增：`AGENTS.md`（重写为贡献者版；原使用 SOP 保留在 `skills/code-evidence/SKILL.md`）、
    `CHANGE-POLICY.md`、`SECURITY.md`、`CHANGELOG.md`、`HANDOFF.md`、`docs/adr/README.md` + 3 篇 ADR、
    `scripts/verify.mjs`、`docs/ci/verify.workflow.yml`（CI 模板）、
    `service/test/queue.test.js`、`service/test/srcloc.test.js`、`evolution/test/test_sop_guard.py`
  - 修改：`evolution/lib/patch_apply.py`（新增 `SOP_INJECTION_PATTERNS` 注入扫描：命中即 `errors` + 返回空串）、
    `evolution/lib/adopter.py`（新增 `rollback_sop`；`adopt` 返回 `sop_rollback_cmd`）、
    `evolution/evo_cli.py`（新增 `rollback-sop --run-id`）、
    `README.md` / `README.zh-CN.md`（新增 Verify / 验证 小节）
- **为什么**：自进化读的是不可信用户样本（trace / correction）并会写 SOP（传播到四端客户端 SKILL.md）；
  按 ai-code-governance-pack 的「规则 / 技能是可执行内容」「变更分级」补上注入防护、可回滚与统一验证入口；
  仓库此前无 CI、无 CHANGELOG / ADR、无贡献者侧规则。
- **怎么验证的**：`node scripts/verify.mjs` → **5/5 步通过**（js-syntax 34 文件 · js-tests 6 pass ·
  py-evolution 105 OK (skipped=1) · py-rag 8 OK (skipped=2) · secret-scan clean 0 hits）。
- **回滚**：`git checkout -- <文件>`（未提交时）；已提交则 `git revert <commit>`；
  自进化已传播的 SOP 用 `evo_cli rollback-sop --run-id <run>`。
- **执行者**：AI 助手（ZCode）+ 人工审阅
- **依据**：`docs/adr/0001-evolution-risk-tiers-and-sop-guardrails.md`、`0002-verify-single-entry-and-tests-in-repo.md`、`0003-sop-addendum-injection-scan-and-rollback.md`
