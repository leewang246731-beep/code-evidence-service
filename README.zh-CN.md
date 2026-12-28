# 多分支代码证据服务（Code Evidence Service）

**给 AI 用的、只读、永远新鲜的代码证据服务**——本机常驻，为 N 个项目 × M 个分支分别维护
GitNexus 代码图谱索引 + 中文注释/文档向量索引（RAG），每 60 秒自动跟随远端分支，通过
**唯一入口 `/evidence`** 返回证据，每条结果带「分支 + 项目内相对路径 : 行号」可直接核对。

> **核心承诺：AI 回答代码问题靠证据不靠猜——每条结论都能追到 `分支 + 文件:行号 + 索引提交`。**

[English](./README.md)

## 架构总览

```text
你的 Git 远端 ──(60秒轮询)──▶ 9999 守护进程 ──▶ GitNexus 代码图谱（每分支独立）
                                    │              + RAG 中文语料（每仓库独立）
                                    │
用户提问 ──▶ GET /evidence?branch=&q= ──▶ 双路合并：
   路1: GitNexus 符号（file:line，已核对）     ──▶ 深挖（源码 + 调用方/被调方）
   路2: RAG 中文文档（file:line，注释/文档）   ──▶ 溯源（索引提交号）
   路3: 二进制产物（sha256 + evidenceId）      ──▶ Ghidra 反编译（可选）
```

## 功能全览

| 功能 | 说明 |
|---|---|
| **9999 守护进程**（Node.js，零运行时依赖） | 60s 轮询同步（快进/分离检出，永不推送）、双信号卡死检测索引队列、HTTP API、`/rag/*` 代理 |
| **9998 RAG 服务**（Python 标准库 HTTP） | 中文注释/docstring/Markdown/PDF/DOCX 抽取 → 400 字分块 → OpenAI 兼容向量化 → Chroma + MySQL 镜像 + BM25、OOV 词拼回、相关度阈值标定 |
| **旗舰端点 `/evidence`** | 双路证据合并 + top 符号深挖（完整源码+调用链）+ 行号磁盘核对 + provenance 溯源块 |
| **11 个辅助端点** | /context /grep /query /impact /merge-risk /runtime /review /layering /private-leak /hotspots /artifact /binary |
| **MCP 服务器**（零依赖） | 11 个只读工具，任何 MCP 客户端即插即用 |
| **AI Skill（SOP）** | 装入 ZCode / Claude Code / Codex / DeepSeek Harness——触发条件、查询改写、行号标记语义、引用格式 |
| **自进化内环**（可选，默认关闭） | 采集真实使用样本 → 根因挖掘+清洗+聚类 → 策略补丁 → 裸答考场 → 保守门禁 → 三轴自评审 → 零人工转正 |
| **运维台 Web**（零依赖） | 素材池仪表、任务列表、逐题图表、根因分布、判官热切换、对账按钮 |
| **巡检进程** | 定时账实对账 + 素材池监控（loop 或 cron 模式） |
| **一键安装器** | 体检→npm 装 GitNexus→Python venv→渲染配置→可选自启/技能安装 |

## 三步快速开始

```bash
# 0) 前置：Node.js >= 24、Python >= 3.11（3.13 实测）、Git
node install/install.mjs --root D:\evidence     # 交互向导（可先 --dry-run 体检）

# 1) 把 embedding 服务填进 daemon\secrets.env
#    （任何 OpenAI 兼容 /embeddings；本地 Ollama 也可——见 docs/EMBEDDING.zh-CN.md）
#    并核对 daemon\branches.json（向导已自动写入）

# 2) 校验并启动
cd daemon
node daemon.js check
rag\rag-server.cmd        # Windows；或 <venv-python> rag\rag_server.py
node daemon.js            # 服务于 http://127.0.0.1:9999

# 3) 要证据
curl -G --data-urlencode "branch=<你的分支>" --data-urlencode "q=<关键词>" http://127.0.0.1:9999/evidence
```

## 验证

改完代码只需跑这一个总入口（本地与 CI 都调用它）：

```bash
node scripts/verify.mjs            # 加 --out verify-report.txt 存报告；--python <exe> 指定解释器
node scripts/verify.mjs --mutation  # 可选第 6 步：变异测试冒烟（scripts/mutation_smoke.py，8 个定点变异须全 KILLED）
```

依次执行：JS 语法检查（全部 `.js/.mjs/.cjs` 的 `node --check`）· JS 冒烟测试（`node --test`，`service/test/*.test.js`）·
`evolution/test` 单测 · `service/rag` 单测 · `scripts/secret-scan.mjs` 密钥扫描。
Python 解释器自动探测（`py -3.11` → `py -3` → `python3`/`python`，Windows 应用商店占位符会被跳过）。

改完必跑；任何一步失败都不算完成（见 `AGENTS.md` §2）。

## 安装 AI 技能 + MCP

**ZCode / Claude Code / Codex / DeepSeek Harness** 四端通用：

```bash
npx skills add leewang246731-beep/code-evidence-service
#   或手动：复制 skills/code-evidence/SKILL.md 到客户端技能目录
# 插件市场：添加源 leewang246731-beep/code-evidence-service → 安装 code-evidence
```

MCP 客户端配置（让模型拿到全部证据工具）：

```json
{ "mcpServers": { "code-evidence": {
    "command": "node",
    "args": ["/path/to/daemon/evidence-mcp.mjs"],
    "env": { "EVIDENCE_BASE_URL": "http://127.0.0.1:9999" } } } }
```

逐端详情（Codex TOML / DSH / 万能 HTTP 兜底）：[docs/CLIENTS.zh-CN.md](./docs/CLIENTS.zh-CN.md)

## 自进化内环（可选，默认关闭）

服务能**从真实使用中自我改进**——设置好后零人工干预：

```text
1. 采集   任务完成 + 用过服务 + 用户不满（S1/S2）→ 弹询问 → 同意入池
2. 攒池   样本存你自己的 MySQL + 目录；≥20 条 → 可发起
3. 进化   根因挖掘（用户纠正 vs 服务回复）→ 清洗防过拟合 → 聚类成簇
          → 证据收集（dogfood：服务查自己）→ 策略补丁（只改策略层）
          → 裸答考场（无上下文逐维度打分）→ 保守门禁（回归零容忍）
          → 三轴自评审（安全/通用性/一致性——全过才转正）→ 自动重启生效
```

**启用**（evolution_config.json 三行）：

```json
{ "enabled": true, "storage_root": "D:/evidence/evolution", "mysql": { … } }
```

**全部命令**：

```bash
python evolution/evo_cli.py collect --session trace.json --yes   # 采集
python evolution/evo_cli.py status                               # 素材池 + 基线
python evolution/evo_cli.py reconcile                            # 强制对账
python evolution/evo_cli.py new-run                              # 发起自进化
python evolution/evo_cli.py step --run-id <id>                   # 推进一步
python evolution/evo_cli.py report --run-id <id>                 # 完整报告
python evolution/evo_cli.py patrol --loop                        # 定时巡检守护
python evolution/evo_cli.py judge-model --model qwen2.5:7b       # 判官热切换
python evolution/evo_cli.py console --port 15177                 # 运维台 Web
```

**安全保证**：loop 只动策略层（rag_policy.json / domain_words.txt / SOP 增补）——引擎代码永不进进化范围，主服务完全不受进化故障影响。详见 [docs/EVOLUTION.zh-CN.md](./docs/EVOLUTION.zh-CN.md)。

## 运维台 Web

```bash
python evolution/evo_cli.py console --port 15177
# 浏览器：http://127.0.0.1:15177/
```

功能：素材池仪表、任务列表（状态/轮次/停止原因/转正数）、run 详情（阶段/逐题评分图表/根因分布/轮次趋势）、待办任务包、判官模型热切换表单、强制对账按钮。仅绑定回环，POST 拒绝浏览器页面发起。

## 端点速查

| 端点 | 方法 | 用途 |
|---|---|---|
| `/status` | GET | 分支清单、同步状态、RAG 健康、队列 |
| `/evidence` | GET | **旗舰**：双路证据 + 深挖 + 溯源 |
| `/context` | GET | 单符号全景（源码 + 调用方/被调方） |
| `/grep` | GET | 逐字精确检索 |
| `/impact` | GET | 变更行 → 被改函数（分页） |
| `/merge-risk` | GET | 跨分支合并风险（不真合并） |
| `/runtime` | POST | 堆栈帧 → 精确函数 |
| `/review` | POST | 变更代码审查证据包 |
| `/artifact` | GET | 产物 sha256 清单 + evidenceId |
| `/binary` | POST | Ghidra 反编译 |
| `/rag/search` | GET | 中文语料检索 |
| `/rag/state` | GET | 摄取基线与新鲜度 |

完整参数：[docs/ARCHITECTURE.zh-CN.md §22](./docs/ARCHITECTURE.zh-CN.md)

## 安全模型

- **严格只读**：git 白名单（fetch/rev-parse/merge --ff-only/checkout --detach/diff/grep），永不 push/reset/clean；工作区有本地改动会跳过同步（保护 WIP）
- **只绑回环**：拒绝绑定非 127.0.0.1；DNS 重绑定/跨站 Origin 校验；写接口拒绝浏览器页面发起
- **密钥不进配置**：配置文件只有 `${VAR}` 占位符，真实值在 `secrets.env`（已 git-ignore）；`/status` 只报密钥来源不报值
- **分支必须显式**：缺 `branch` → 400，未知 → 404 附可用分支列表；绝不静默选分支
- **失败≠空**：409（索引构建中）/ 503（语料加载中）/ 502（上游故障）与 404（真没有）语义分明

## 项目结构

```text
code-evidence-service/
├── service/               ← 核心守护 + RAG（部署到 <DAEMON_HOME>）
│   ├── daemon.js          ← 9999 入口（serve/check/dry-run/once）
│   ├── lib/               ← 25 个 Node.js 模块
│   ├── rag/               ← 9998 Python RAG + 测试 + fixtures
│   ├── load-env.cmd       ← .cmd 启动器密钥加载
│   └── secrets-dump.js    ← 密钥解析（与两服务同规则）
├── config/                ← 配置模板（全部占位符）
├── skills/code-evidence/  ← AI Skill（SOP）——复制到客户端技能目录
├── evolution/             ← 自进化模块（可选，默认关闭）
│   ├── lib/               ← orchestrator/collector/reconciler/segmenter/
│   │                        gate v2/leak check/clustering/patch_apply/
│   │                        judge(双模式)/patrol/adopter
│   ├── schema.sql         ← 6 张 evo_* MySQL 表
│   ├── evo_cli.py         ← CLI（9 命令）
│   └── console.py         ← 运维台 Web
├── mcp/evidence-mcp.mjs   ← MCP 服务器
├── examples/              ← mock embedding 服务器（零密钥链路验证）
├── docs/                  ← 架构/部署/嵌入/四端接入/自进化 5 份文档
├── install/               ← 一键安装器
├── scripts/               ← 密钥扫描器
└── test/                  ← 进化单测 + 合成端到端冒烟
```

## 文档

| 文档 | 内容 |
|---|---|
| [架构与设计说明](./docs/ARCHITECTURE.zh-CN.md) | 双引擎、行号可信体系、RAG 打分/OOV 算法、卡死检测、安全模型 |
| [部署与运维手册](./docs/DEPLOY.zh-CN.md) | 手动安装路线、排障表、日常运维清单 |
| [自进化系统设计](./docs/EVOLUTION.zh-CN.md) | 不伤害契约、采集闸门、loop 管线、门禁 v2、存储模型 |
| [向量模型配置指南](./docs/EMBEDDING.zh-CN.md) | 云端 API / 本地 Ollama / 零密钥 mock / 热切换 |
| [四端接入指南](./docs/CLIENTS.zh-CN.md) | ZCode / Claude Code / DeepSeek Harness / Codex 逐端接线 |
| [Skill SOP](./skills/code-evidence/SKILL.md) | AI 加载的操作手册 |
| [第三方组件声明](./THIRD-PARTY-NOTICES.md) | 许可边界（GitNexus PolyForm Noncommercial 等） |

## 环境要求

| 组件 | 版本 | 说明 |
|---|---|---|
| Node.js | ≥ 24 | 守护进程 + GitNexus CLI + MCP 服务器 |
| Python | ≥ 3.11（3.13 实测） | RAG 服务（安装器自动建 venv） |
| Git | 近期版本 | 只读使用 |
| GitNexus CLI | 1.6.12 | 公网 npm 包，安装器自动装——**PolyForm Noncommercial 许可**（非商业自由；商用需作者授权，见 [THIRD-PARTY-NOTICES.md](./THIRD-PARTY-NOTICES.md)） |
| MySQL 8.x | 可选 | 仅 RAG 镜像/审计——缺省降级运行 |
| Embedding API | 任何 OpenAI 兼容 `/embeddings` | 自备 URL/模型/密钥/维度（本地 Ollama 可用） |

## 许可

**AGPL-3.0-or-later**，见 [LICENSE](./LICENSE)。有意选择强传染：若你修改本服务并通过网络向用户提供，第 13 条要求你向这些用户提供修改后的完整源码。GitNexus 是独立 npm 包，许可证为 PolyForm Noncommercial（商用需作者授权——见 [THIRD-PARTY-NOTICES.md](./THIRD-PARTY-NOTICES.md)）。
