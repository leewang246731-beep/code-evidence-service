# 服务自进化系统 · 设计说明（附属功能，默认关闭）

> 定位：9999 证据服务的**附属内环**——一个自我改进 loop，绝不影响主服务的执行本质。
> 方法论来源：维护者的 Skill 自进化平台（根因池→聚类→补丁→重塑考场→逐题评测→保守门禁→预算化 loop）。

## 0. 不伤害契约（六条军规）

1. **只动策略层**：进化对象 = SOP 文本、领域词典、`rag_policy.json`（阈值/权重/通用词）。引擎代码永不进进化范围。
2. **独立进程/独立资源**：采集器与 loop 调度器是独立进程，只读主服务 HTTP；自带 MySQL 表（`evo_*` 前缀）与独立目录，永不写主服务的数据表与索引。
3. **失败围栏**：进化任何阶段崩溃/卡死 → 只标记该轮 failed/discarded，主服务照常运行；kill-switch（`evolution.enabled=false`）一键整体停用，主服务零感知。
4. **资源护栏**：进化流量自标识（请求头 `X-Evolution-Client: 1`）、并发 1；主服务健康检查不通过或正在承载用户流量时，触碰服务的步骤自动暂停。
5. **转正唯一入口**：候选生效 = 备份旧文件 → 原子替换策略文件 → 重启 9998 → `/rag/health` 验收 → 失败自动回滚 `*.bak` 再重启。验收不过不留半残状态。
6. **账实一致（保守对账）**：MySQL 只存映射（`evo_*` 五表），大文件在专用目录；内容寻址哈希绑定；对账只有「都对上才算数」一种结果——不符即移入 trash 重新累计，绝不修复凑数。

> **2026-12-25 补充（docs/adr/0003）**：`sop_addendum` 现按 R2 可执行内容治理——`patch_apply.SOP_INJECTION_PATTERNS` 注入扫描（命中即拒、走重试/废弃）；`adopter.rollback_sop` / `evo_cli rollback-sop --run-id <run>` 可一键回滚已传播到四端 SKILL.md 的增补。数值策略（`rag_policy.json` / `domain_words.txt`）仍零人工自动转正。见 `docs/adr/0001`、`0003`。
> **2026-12-28 补充（docs/adr/0004、0005）**：SOP 增补改为**影子模式**（`sop_shadow` 默认 `true`）：`adopt` 只落 `runs/<run_id>/sop-shadow/`，人审后 `evo_cli promote-sop --run-id <run>` 传播（`sop_shadow=false` 才保留旧的自动传播）；`evo_run` 增补审计列（`baseline_sha256` / `candidate_sha256` / `sop_sha256` / `gate_verdict` / `judge_mode` / `judge_model` / `adopted_version` / `adopted_by` / `adopted_at`），旧库执行 `evolution/migrations/2026-12-28-evo_run-audit.sql`。

## 1. 采集（任务段闭合 + 三闸门 + 用户同意）

- **任务段切分**：项目/分支切换 > 话题跳转（实体比对）> 显式完结 > 时间间隔 > 会话结束。
- **询问闸门**：任务段闭合时，三条件全过才询问——①算大任务（交互 ≥3 轮或产生过产物）②用过 9999 ③出现 S1 显式否定 / S2 纠正性追问（S3 换工具仅观察，S4 深挖不算）。
- **样本四件套**：`manifest.json` + trace/（会话轨迹）+ reply/（服务各路原始返回）+ artifact/（最终产物）。

## 2. 素材池与 20 题

- 样本状态 `accepted` 且通过对账才计数；**最新 20 条 = 测评考题**（滚动窗口）；不足 20 不发起。

## 3. Loop（每轮预算化）

```text
根因 agent（用户纠正 vs 服务回复）→ 清洗（防极端/防个案/去重）→ 聚类成簇
→ 证据 agent（回 9999 取证，置信度）
→ 补丁 agent（只做优先级 TOP5 簇）→ 候选 = rag_policy.json/SOP/词典 diff（静态检查）
→ 重塑考场（裸答原始查询，无上下文，逐维度打分，不升则弃）
→ 正式测评（基线 vs 候选 × 20 题，判官 + 硬指标双轨）
→ 门禁（保守：回归零容忍，指标不可得 = 不通过）
→ 通过：自动重启+转正+四端 SOP 传播+基线指针前移 ｜ 不通过：根因留池退避
```

停止条件：`max_rounds` 预算用尽 / 连续多轮无增益（no_improvement_streak）/ 根因池耗尽 / 用户取消。

## 4. 判官（LLM-as-Judge，参考维护者 all_ds 框架骨架）——双模式

| 模式 | 执行方 | 适用 |
|---|---|---|
| client（默认） | 客户端判官子代理（工具默认模型） | 客户端在线，交互式使用 |
| api | 服务端直连 OpenAI 兼容 /chat/completions（本地 Ollama 亦可） | 无人值守 / 内网定时测评 |

工程骨架（移植自 all_ds/backend/eval）：逐维度独立调用、强类型 JSON 输出 + 鲁棒提取、3 次重试、输入截断。
硬指标（证据定位准确性=行号核对率、引用规范=正则）由调度器确定性计算，不信任判官——_finish_judge 把判官软分与硬指标合并后逐题判定。

维度：证据定位准确性（硬）、中文命中质量（judge）、调用链完整性（judge）、引用规范（硬）、追问消解度（judge）。

## 5. 存储（账本 + 仓库两层）

- **MySQL 五表**（`evo_sample` / `evo_run` / `evo_run_case` / `evo_baseline` / `evo_discard`）——只存映射、状态、哈希指纹。
- **目录**：`samples/<id>/{manifest,trace,reply,correction,artifact}`、`runs/<id>/{snapshot,policy-candidate,policy-baseline,grades,report}`、`trash/`。
- **对账**：发起前强制 + 定时巡检 + 重启后；不符 → trash + 审计，绝不修复凑数。

## 6. 实施分期

| 期 | 内容 | 状态 |
|---|---|---|
| P0 | 策略外置（rag_policy.json + 加载器 + 出厂默认快照 + reset 接口）+ 单测 | ✅ 已完成（本仓库） |
| P1 | 采集器（任务段切分 + 信号判定 + 双通道询问）+ 素材池与对账器 | 已实现（evolution/lib） |
| P2 | loop 调度器 + 根因/证据/补丁 agent 任务包协议 + 重塑考场 runner | 已实现（orchestrator.py，判官双模式） |
| P3 | 转正执行器（备份/替换/重启/验收/回滚）+ 运维台 Web 对接 | 已实现（adopter.py / console.py） |
| P4 | 判官 API 直连 + 巡检进程 | 已实现（judge.py / patrol.py） |

> 默认 `evolution.enabled=false`。启用前主服务行为与本仓库基线完全一致。
