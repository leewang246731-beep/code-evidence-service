# CHANGE-POLICY.md — 变更分级与审批（Code Evidence Service）

> 依据 ai-code-governance-pack 的 R0/R1/R2 模型，适配本仓库（本地只读证据服务 + 可选自进化内环）。
> 目的：小改不被流程卡死；高风险改动（策略 / 阈值 / SOP / 安装器）不悄悄发生。

## 1. 分级

| 级别 | 范围 | 必备动作 | 审批 |
|---|---|---|---|
| **R0** 文档 / 注释 | `README*.md`、`docs/**`（不含 ADR 状态变更）、注释 | 跑 `node scripts/verify.mjs`；CHANGELOG 可选 | 作者自行 |
| **R1** 常规代码 | `service/lib/**`、`service/rag/*.py`、`evolution/lib/**` 非安全阀模块、`evolution/test/**`、`service/test/**`、`scripts/**` 非门禁 | 计划（改什么/为什么/怎么验）→ 改 → `verify` 全绿 → CHANGELOG 一行；新行为有测试 | 作者自审 + 贴证据 |
| **R2** 高危 / 受保护 | 下表受保护路径 | 方案（改什么/为什么/影响面/回滚）→ **人审批准** → 执行 → verify → 验收 | 仓库 owner / 人 |

### 受保护路径（R2）

- **自进化安全阀**：`evolution/lib/gate.py`、`evolution/lib/adopter.py`、`evolution/lib/patch_apply.py`、`evolution/lib/leak_check.py`
- **自进化配置 / 表结构**：`evolution/evolution_config.example.json`、`evolution/schema.sql`
- **客户端指令（可执行内容）**：`skills/code-evidence/SKILL.md`
- **运行时策略**：`rag_policy.json`、`domain_words.txt`（仅由自进化管线按规则修改，不手改）
- **安装 / 配置模板**：`install/**`、`config/**`
- **凭据相关**：`service/secrets.env`（永不入库）、`service/load-env.cmd`、`service/secrets-dump.js`
- **门禁与测试**：`scripts/verify.mjs`、`scripts/secret-scan.mjs`、`.github/**`、`evolution/test/**`、`service/rag/test_*.py`、`service/test/**`

## 2. 自进化（自动转正）的边界

自进化的 `adopt` 是零人工的（`orchestrator.py` 三轴自评审全过 → `adopter.adopt`）。保留数值策略的零人工，给文本型 SOP 加护栏：

| 候选类型 | 自动转正 | 额外要求 |
|---|---|---|
| `rag_policy.json` 数值（阈值/权重） | ✅ 允许 | 已有：键白名单 + 安全范围（`POLICY_FLOAT_RANGES`） |
| `domain_words.txt` | ✅ 允许 | 已有：≤ 500 词（`MAX_DOMAIN_WORDS`） |
| `sop_addendum`（会 append 到四端 `SKILL.md`） | ⚠️ 受限（按 R2 治理） | 必须通过 `patch_apply.SOP_INJECTION_PATTERNS` 注入扫描（命中 → `errors` → 重试 / 废弃）；**默认影子模式**（`sop_shadow=true`）：先落 `runs/<run_id>/sop-shadow/`，人审后 `evo_cli promote-sop --run-id <run>` 传播；`sop_shadow=false` 才自动传播；只追加不覆盖；`evo_cli rollback-sop --run-id <run>` 一键回滚；结果记录 `sop_shadowed`/`sop_propagated`/`sop_failed`/`sop_promote_cmd`/`sop_rollback_cmd` |

**永不进进化范围**（写进契约与测试）：引擎代码、`gate.py` 阈值、`evolution_config.example.json` 的 thresholds / skill_targets、`schema.sql`、`evolution/test/**`、`scripts/**`。

## 3. 每次变更留下的四件证据

1. **改了什么**：diff / 文件清单
2. **为什么**：一句话（或 ADR 链接）
3. **怎么验证的**：`node scripts/verify.mjs` 输出（各步数字）+ 失败也要贴
4. **回滚办法**：R2 必填（git revert / 备份路径 / `evo_cli rollback` / `evo_cli rollback-sop`）

## 4. 红线（任何级别都不允许）

- 伪造测试结果 / 跳过 `verify` 还声称通过
- 修改测试断言、skip 用例、放宽校验来「过关」
- 让 Agent 修改自己的规则 / 门禁（`gate.py` 阈值、`SKILL.md` 正文、`verify.mjs`）来「自保」
- 把密钥、口令、个人路径、内网 IP 写进任何入库文本（`secret-scan` 会拦）
- 未经批准删除用户文件 / 不可逆操作
- 自进化的 SOP 增补绕过注入扫描直接落盘

## 5. 记录

- 每次改动：`CHANGELOG.md` 一行
- 非平凡决策：`docs/adr/NNNN-kebab-case.md`（AI 起草的 ADR 状态先标 `proposed`，人审后 `accepted`）
- 会话交接：`HANDOFF.md`
