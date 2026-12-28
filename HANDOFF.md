# HANDOFF.md — 会话交接单

- 更新时间：2026-12-28
- 本次执行者：AI 助手（ZCode）+ 人工审阅
- 关联任务：code-evidence-service 治理补全（第 2 轮：遗留 + P1 项，随后提交推送）

## 本次目标

补齐 2026-12-25 HANDOFF 的遗留（§18.2 历史数字）与 P1 可选项
（evo_run 审计字段、变异测试、SOP 影子模式），最终验证并提交推送。

## 已完成

- [x] `docs/ARCHITECTURE.zh-CN.md` §18.2 改写为「可复现验证结果（`node scripts/verify.mjs`）」+ 历史说明
- [x] **evo_run 审计字段**：`schema.sql` + `migrations/2026-12-28-evo_run-audit.sql` + `db.RUN_AUDIT_FIELDS`
      （`update_run` 白名单扩展 / `get_run` 选新列 + 旧库回退）+ `orchestrator` adopt 后写入
      （baseline_sha256 / candidate_sha256 / sop_sha256 / gate_verdict / judge_mode / judge_model / adopted_version / adopted_by / adopted_at）
      + `adopter.adopt` 返回 `prev_pointer_sha256`
- [x] **SOP 影子模式**（默认 `sop_shadow=true`）：`adopter.stage_sop_shadow` / `promote_sop`；
      `evo_cli promote-sop --run-id <run>`；`adopt` 返回 `sop_shadowed` / `sop_promote_cmd`；
      `sop_shadow=false` 保留旧自动传播；`test_e2e_smoke` 适配
- [x] **变异测试**：`scripts/mutation_smoke.py`（零依赖，8 定点变异 → KILLED 8/8）；
      `scripts/verify.mjs --mutation` 可选步骤；`evolution/test/conftest.py`（pytest 兼容）；
      mutmut 3.10 试跑失败记录于 ADR-0006
- [x] 新增 `evolution/test/test_audit_and_shadow.py`（8 条）；evolution 单测 105 → **113**
- [x] 新 ADR：0004（审计字段）、0005（影子模式）、0006（变异测试）；ADR 索引、EVOLUTION 注记、
      AGENTS / CHANGE-POLICY / README 同步
- [x] `CHANGELOG.md` 2026-12-28 条目
- [x] commit + push（见 `git log`）

## 验证（最新一次）

`node scripts/verify.mjs --mutation` → **6/6 步通过**：

| 步 | 结果 |
|---|---|
| js-syntax | 34 个 `.js/.mjs/.cjs` 全部 `node --check` 通过 |
| js-tests | 2 个测试文件 · `node --test` 6 pass |
| py-evolution | **113 tests · OK (skipped=1)** |
| py-rag | 8 tests · OK (skipped=2) |
| secret-scan | clean (0 hits) |
| mutation-smoke | **KILLED 8/8** |

## 未完成 / 遗留

- CI 启用：把 `docs/ci/verify.workflow.yml` 复制到 `.github/workflows/verify.yml`（本次推送 token 无 `workflow` scope，无法直接入库 workflows）。
- 本轮无已知 P0/P1 遗留。
- 可选后续：`console.py` 运维台暂未展示新审计字段；SOP 影子模式的 `promote-sop` 还是 CLI 手动执行（无 UI 按钮）；mutmut 在 Linux 上的全量变异分数可选补测。
- 旧 MySQL 库需执行 `evolution/migrations/2026-12-28-evo_run-audit.sql`（不迁移也能运行，`get_run` 回退旧列、审计字段为空）。

## 下一步建议

1. 人工复核 `docs/adr/0001`–`0006` 状态 `proposed` → `accepted`。
2. 生产库执行 `evolution/migrations/2026-12-28-evo_run-audit.sql`。
3. 运营：自进化转正后先看 `runs/<run_id>/sop-shadow/SKILL-ADDENDUM.md`，确认后 `evo_cli promote-sop --run-id <run>`；不合适直接忽略（未传播）。

## 关键文件

见 `CHANGELOG.md` 2026-12-28 条目（新增/修改清单）。
