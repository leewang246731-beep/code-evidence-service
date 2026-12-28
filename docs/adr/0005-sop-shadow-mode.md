# ADR-0005: SOP 增补默认影子模式（sop_shadow）+ promote-sop

- 日期：2026-12-28
- 状态：proposed（AI 起草；人工审阅后改 accepted）
- 参与者：AI 助手（ZCode）、仓库维护者（待审）
- 关联：`evolution/lib/adopter.py`、`evolution/evo_cli.py`、`evolution/evolution_config.example.json`、`docs/adr/0001`、`0003`

## 背景（Context）

`adopt()` 此前在转正成功后会立刻 `propagate_sop` → 把 SOP 增补 append 到四端客户端 `SKILL.md`（`skill_targets`）。
ADR-0003 加了注入扫描与可回滚，但传播仍是「零人工即时生效」：一旦进入客户端 SOP，就会影响后续所有使用该技能的 AI。
`ai-code-governance-pack` 的「可执行内容按 R2 治理」建议：对会写进指令文件的变更，先影子期、人审后再生效。

## 决策（Decision）

1. 新增配置 `sop_shadow`（`evolution_config.example.json` 中默认 `true`；代码里缺失时按 `true` 处理）：
   - **true（默认，影子模式）**：`adopt()` 不碰客户端 `SKILL.md`，只把增补写进
     `<storage_root>/runs/<run_id>/sop-shadow/SKILL-ADDENDUM.md`；返回值含 `sop_shadowed: [路径]` 与
     `sop_promote_cmd: "evo_cli promote-sop --run-id <run>"`（`sop_propagated` 为 `[]`）。
   - **false（旧行为）**：自动 `propagate_sop` 到 `skill_targets`（保留兼容，配置即可切回）。
2. 新增 `adopter.promote_sop(cfg, storage_root, run_id)` 与 CLI `evo_cli promote-sop --run-id <run>`：
   人审后读取影子文件并 `propagate_sop`（幂等；返回 `done/failed/rollback_cmd`）。
   传播后仍可用 `evo_cli rollback-sop --run-id <run>` 撤销（ADR-0003）。
3. 数值策略（`rag_policy.json` / `domain_words.txt`）的零人工转正不受影响。
4. 更新 `test_e2e_smoke`：默认影子模式断言 + `promote_sop` 后 SKILL.md 出现增补。

## 备选方案（Alternatives）

| 方案 | 放弃原因 |
|---|---|
| 维持即时传播（只靠 ADR-0003 的扫描+回滚） | 扫描是正则，可能漏；即时生效的错误 SOP 会先污染客户端 |
| 全部 SOP 都要人工审批才能生成 | 改变「零人工自进化」主流程过多；影子模式只延迟「传播」这一步 |
| 默认 `sop_shadow=false` | 等于没改；新装环境应默认更安全 |

## 后果（Consequences）

- 正面：SOP 文本变更从「即时生效」变为「先落盘、人审后生效」；已有回滚；数值策略不受影响。
- 负面：默认情况下 `SKILL.md` 不会自动更新——想让增补生效必须执行一次 `promote-sop`（运维文档/CLI 已写明）。
- 兼容：显式 `sop_shadow: false` 恢复旧行为。

## 验证方式

- `evolution/test/test_audit_and_shadow.py`：默认影子（不碰 SKILL.md、写影子文件、`sop_promote_cmd`）→ `promote_sop` → `rollback_sop` 还原；`sop_shadow=false` 自动传播。
- `evolution/test/test_e2e_smoke.py` 全流程适配；`node scripts/verify.mjs` 全绿。
