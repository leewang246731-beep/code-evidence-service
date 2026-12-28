# ADR-0004: evo_run 审计字段（转正指纹 / 门禁结论 / 判官快照 / 转正结果）

- 日期：2026-12-28
- 状态：proposed（AI 起草；人工审阅后改 accepted）
- 参与者：AI 助手（ZCode）、仓库维护者（待审）
- 关联：`evolution/schema.sql`、`evolution/migrations/2026-12-28-evo_run-audit.sql`、`evolution/lib/db.py`、`evolution/lib/orchestrator.py`、`evolution/lib/adopter.py`

## 背景（Context）

`evo_run` 原只有 `run_id / dir_rel / snapshot_sha256 / status / rounds_used / max_rounds / stop_reason`。
转正发生后，账本里查不到：「用的是哪版基线 → 哪版候选」「门禁当时是什么结论」「判官是什么模式/模型」「转正的是第几版 baseline」「谁在什么时候转正的（auto/human）」。
出问题要复盘时，只能从 `runs/<run_id>/` 的目录文件里翻，且没有结构化字段可查询。对照 `ai-code-governance-pack` 的审计事件字段（模型/会话/命令/审批/SHA），补齐关键列。

## 决策（Decision）

1. `evo_run` 增加 9 个审计列（新库见 `schema.sql`；旧库执行 `evolution/migrations/2026-12-28-evo_run-audit.sql`）：
   - `baseline_sha256`（转正前基线策略指纹）、`candidate_sha256`（本次转正采用的候选指纹 = `evo_baseline.pointer_sha256`）
   - `sop_sha256`（SOP 增补文件哈希，可空）
   - `gate_verdict`（最近一次门禁六值结论，如 `PASS`/`FAIL_NO_GAIN`）
   - `judge_mode` / `judge_model`（client / api；api 为模型名，client 记 `client`）
   - `adopted_version`（本 run 转正产生的 `evo_baseline.version`）
   - `adopted_by`（`auto`；后续人工转正可写 `human`）
   - `adopted_at`（转正时间，UTC）
2. `db.update_run` 的白名单扩展为 `status/rounds_used/stop_reason + RUN_AUDIT_FIELDS`；`db.get_run` 选出新列，
   并做**旧库回退**：若表尚未迁移（缺列报错），退回旧列并把审计字段置 `None`，不让旧库直接崩。
3. `orchestrator.new_run` 把判官配置快照写进 state（`judge_snapshot`）；`self_review` 全过调用 `adopt` 成功后，
   由 `orchestrator` 一次性写入上述审计字段；`adopt()` 返回值补 `prev_pointer_sha256`。
4. `FakeEvoDB` 同步默认字段，测试可断言。

## 备选方案（Alternatives）

| 方案 | 放弃原因 |
|---|---|
| 只把字段写进 `runs/<run_id>/state.json` | 不可 SQL 查询/汇总；跨 run 审计仍需翻文件 |
| 只新建独立审计表 `evo_audit` | 需要额外关联与写入点；本次先加宽 `evo_run`（最直接、改动最小） |
| 要求所有旧库手动先迁移再升级 | 会让未迁移库 `get_run` 直接报错；回退选择更稳 |

## 后果（Consequences）

- 正面：一次转正可完整回答「基线→候选→门禁→判官→版本→时间/方式」；`evo_cli status`/运维台可展示。
- 负面：旧库需执行迁移 SQL 才能写入新字段（不迁移也能运行，只是审计字段为空）。迁移非幂等（MySQL 8 无 `ADD COLUMN IF NOT EXISTS`），重复列会报错。

## 验证方式

- `evolution/test/test_audit_and_shadow.py`：schema/migration 列存在；`EvoDB.update_run` 白名单与未知字段忽略；`EvoDB.get_run` 返回审计列；旧库缺列回退。
- `node scripts/verify.mjs` → 全绿。
