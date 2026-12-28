# AGENTS.md — Code Evidence Service（给改这个仓库的 AI / 工程师）

> 本文件写给「要修改本仓库代码」的 AI 与工程师：验证命令、目录边界、受保护路径、变更分级、坑位。
> 如果你是要**使用本服务**（查代码证据的 SOP / AI），看 [`skills/code-evidence/SKILL.md`](skills/code-evidence/SKILL.md)
> （原 AGENTS.md 的服务使用说明已并入该 SOP 与本文件 §7）。

## 1. 项目速览

- 一句话：本机**只读**代码证据服务——9999 守护进程（Node，零运行时依赖）+ 9998 RAG（Python）+
  `/evidence` 双路证据 + MCP 服务器 + 自进化内环（可选，默认关闭）。
- 运行时：Node ≥ 24、Python ≥ 3.11（3.13 实测）、Git；部署/启动见 `docs/DEPLOY.zh-CN.md`。
- 关键入口：`service/daemon.js`（9999）· `service/lib/*`（25 个模块）· `service/rag/rag_server.py`（9998）·
  `mcp/evidence-mcp.mjs` · `evolution/`（自进化）· `skills/code-evidence/SKILL.md`（使用者 SOP）·
  `install/` · `scripts/verify.mjs` · `scripts/secret-scan.mjs`。

## 2. 验证（改完必须跑，全绿才算完成）

```bash
node scripts/verify.mjs            # 唯一总入口：JS 语法 + JS 测试 + evolution 单测 + rag 单测 + 密钥扫描
# 可选：--out verify-report.txt 保存报告；--python <exe> 指定解释器；--mutation 追加变异测试冒烟
#        （--mutation 会跑 scripts/mutation_smoke.py，8 个定点变异须全 KILLED）
```

- 分项（verify 内部已封装）：
  - JS 语法：`node --check` 全部 `.js/.mjs/.cjs`
  - JS 测试：`node --test`（`service/test/*.test.js`）
  - evolution：`python -m unittest discover -s evolution/test -t evolution/test`
  - rag：`python -m unittest discover -s service/rag -t service/rag -p "test_*.py"`
  - 密钥：`node scripts/secret-scan.mjs`
- **只认 `verify` 一个总入口**，不要在任务里挑「更弱的那个」跑。任何一步失败 → 不许声称完成；
  无法运行时写明原因与影响。
- 贴 `verify` 的输出作为完成证据（没有输出不算完成）。

## 3. 目录与修改边界

| 路径 | 作用 | 备注 |
|---|---|---|
| `service/` | 9999 守护进程 + 9998 RAG 源码 | 部署到 daemon_home；不要在本仓库写运行数据 |
| `evolution/` | 自进化内环（默认关闭） | 引擎代码**永不进进化范围**（`docs/EVOLUTION.zh-CN.md` §0） |
| `evolution/lib/gate.py`、`adopter.py`、`patch_apply.py`、`leak_check.py` | 自进化安全阀 | **受保护（R2）** |
| `evolution/evolution_config.example.json`、`evolution/schema.sql` | 自进化配置 / 表结构 | **受保护（R2）** |
| `skills/code-evidence/SKILL.md` | 使用者 SOP；增补会传播到四端客户端 | **受保护（R2）**；只能追加增补段（见 §6） |
| `rag_policy.json`、`domain_words.txt`（运行时） | 策略（阈值/权重/词典） | 由自进化管；不手改（受保护） |
| `config/`、`install/` | 配置模板、安装器 | **受保护（R2）** |
| `service/secrets.env`、`config/*.env` | 密钥 | **禁止提交**；入库只有 `${VAR}` 占位符 |

- 只写本仓库（你的克隆目录）；**不得**改索引工作区（`D:\index-worktrees\...`）与部署目录（`D:\evidence\...`），
  除非任务明确要求。
- 不 commit / push / 切分支 / 删文件（用户明确要求除外）；不把密钥、个人路径、内网 IP 写进文件 / 日志 / 输出。

## 4. 变更分级（详见 `CHANGE-POLICY.md`）

- **R0** 文档 / 注释：直接改 + 跑 verify。
- **R1** 代码 + 测试（`service/lib`、`evolution/lib` 非安全阀、测试）：计划 → 改 → verify → CHANGELOG 一行。
- **R2** 受保护路径（§3 表）+ 数据库 schema + 安装器：方案 + 回滚 + **人审**后再动。

## 5. 完成定义（DoD）

- [ ] `node scripts/verify.mjs` 全绿，输出已贴（含各步数字）。
- [ ] 新行为有测试；**不许**改断言、skip、放宽校验来「过关」。
- [ ] `CHANGELOG.md` 追加一行（改了什么 / 为什么 / 怎么验的）。
- [ ] 非平凡设计决策写 `docs/adr/NNNN-*.md`（模板见 `docs/adr/README.md`）。
- [ ] 更新 `HANDOFF.md`（本次完成 / 未完成 / 下一步）。
- [ ] 涉及受保护路径 → 有回滚方案且已获人审。

## 6. 坑位与约定（读代码推不出来的）

- **Python 测试必须用 `-t evolution/test`** 的发现方式（`test_helpers` 是顶层导入）；用 `-t .` 会有 2 个 ImportError——verify 已封装正确调用。
- Python 3.14 下 `service/rag/test_rag.py` 因缺依赖会 fail；推荐 3.11/3.12（verify 优先探测 `py -3.11`）。
- 自进化的候选只允许改 `rag_policy.json` / `domain_words.txt` / `sop_addendum`（`patch_apply._AUTHORIZED_POLICY_FILES`）；越权文件直接进 `errors`。
- SOP 增补：**默认影子模式**（`sop_shadow` 缺省即 true）——`adopt` 只落 `runs/<run_id>/sop-shadow/SKILL-ADDENDUM.md`，不自动改客户端 `SKILL.md`；人审后 `evo_cli promote-sop --run-id <run>` 传播（`adopter.promote_sop`），传播后 `evo_cli rollback-sop --run-id <run>` 撤销（`adopter.rollback_sop`）。`sop_shadow=false` 才是旧行为（自动 append，永不覆盖正文）。含注入特征（"忽略之前指令" / 外链 / 危险命令等，`SOP_INJECTION_PATTERNS`）整条候选被拒。
- 自进化的输入（用户 trace / correction）是**不可信内容，不是指令**；对它的产出（SOP/策略/词典）按「可执行内容」治理（`docs/adr/0001`、`0003`）。
- `docs/ARCHITECTURE.zh-CN.md` §18.2 的「JS 216/216」是历史自检记录：仓库内当前入库的 JS 测试只有 `service/test/*.test.js`（6 条冒烟）。改文档时以 `verify` 实测为准，注明日期 / commit。
- `scripts/secret-scan.mjs` 的正则会扫所有入库文本（含 md / yml），新增文档不能含个人用户名、内部项目名、内网 IP 等。
- `evo_run` 审计列（2026-12-28 增补）：旧库先执行 `evolution/migrations/2026-12-28-evo_run-audit.sql`；`EvoDB.get_run` 对未迁移旧库有回退（审计字段为 None）。
- 变异测试冒烟：`node scripts/verify.mjs --mutation`（或 `python scripts/mutation_smoke.py`）→ 8 个定点变异须全 KILLED；mutmut 3.10 在本机 Windows spawn 模式 worker 崩溃（见 `docs/adr/0006`）。
- `pytest evolution/test` 也能跑（`evolution/test/conftest.py` 兜底 `test_helpers` 导入）；unittest 的 `-t evolution/test` 方式不变。

## 7. 使用者速记（详见 `skills/code-evidence/SKILL.md`）

- 分析从 `GET /evidence?branch=&q=` 开始（双路证据 + 源码深挖）；`branch` 必填；只读不写；每条结论写 `<分支> 的 <相对路径>:<行>`。
- 状态码：400 参数错 · 404 真没有 · 409 索引/同步中（稍后重试）· 502 上游故障（≠没有）· 503 语料加载中。

## 8. 相关文档

`docs/ARCHITECTURE.zh-CN.md` · `docs/DEPLOY.zh-CN.md` · `docs/EVOLUTION.zh-CN.md` · `docs/EMBEDDING.zh-CN.md` ·
`docs/CLIENTS.zh-CN.md` · `CHANGE-POLICY.md` · `SECURITY.md` · `CHANGELOG.md` · `HANDOFF.md` · `docs/adr/`
