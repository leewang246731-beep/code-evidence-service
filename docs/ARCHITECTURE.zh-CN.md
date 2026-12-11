# 多分支代码证据服务（GitNexus + RAG）架构与设计说明

> 文档性质：技术架构说明书（可对外参考）
>
> 适用对象：需要在自己的机器/团队内复刻同类「代码证据服务」的工程师、架构师、AI 工具集成方
>
> 覆盖范围：双进程服务（9999 守护进程 + 9998 检索服务）、多项目多分支索引管理、代码图谱、中文检索引擎、MCP/Skill 集成、执行流程、可观测性与运维
>
> 说明：本文不包含任何个人账号、密钥、内部地址或业务方信息；所有本机路径均以占位符表示，见附录 A。

---

## 目录

1. [一句话定位](#1-一句话定位)
1.5 [一条证据链的完整旅程](#15-一条证据链的完整旅程通俗执行流程)
2. [设计目标与原则](#2-设计目标与原则)
3. [总体架构](#3-总体架构)
4. [技术栈与依赖](#4-技术栈与依赖)
5. [多项目、多分支管理模型](#5-多项目多分支管理模型)
6. [索引维护执行流程（写路径）](#6-索引维护执行流程写路径)
7. [查询与分析端点（读路径）](#7-查询与分析端点读路径)
8. [统一证据入口 /evidence](#8-统一证据入口-evidence)
9. [行号可信体系（srcloc）](#9-行号可信体系srcloc)
10. [变更、审查与跨分支分析](#10-变更审查与跨分支分析)
11. [RAG 中文检索层（核心算法）](#11-rag-中文检索层核心算法)
12. [MCP 与 Skill 集成](#12-mcp-与-skill-集成)
13. [使用场景与能力矩阵](#13-使用场景与能力矩阵)
14. [可观测性与运维](#14-可观测性与运维)
15. [安全设计](#15-安全设计)
16. [性能与容量](#16-性能与容量)
17. [已知限制](#17-已知限制)
18. [测试体系与质量证据](#18-测试体系与质量证据)
19. [产物侧证据（rea + Ghidra）](#19-产物侧证据rea--ghidra)
20. [卡死检测与自动恢复](#20-卡死检测与自动恢复)
21. [多智能体编排与实时观测集成](#21-多智能体编排与实时观测集成)
22. [附录](#22-附录)
23. [部署网络环境对照](#23-部署网络环境对照发给谁-vs-自己下)

---

## 1. 一句话定位

这是一套**本机常驻、只读、可对外提供 HTTP + MCP 的代码证据服务**：

- 对 **N 个项目 / N 个分支**分别维护一份 GitNexus 代码图谱索引和一份中文文档向量索引；
- 每 60 秒自动跟随远端分支更新（快进 / 分离头检出），**永不修改、永不推送任何分支**；
- 对外只暴露一个端口（9999），一次查询同时返回：
  - **代码结构证据**（符号、调用方/被调方、执行流、影响面、分层、跨分支合并风险）；
  - **中文知识证据**（注释、docstring、Markdown、PDF、DOCX 的混合检索结果）；
  - **源码下钻**（top 符号的完整源码 + 调用链，行号按磁盘源码核对）；
- 结果里的每个位置都能落到「分支 + 项目内相对路径:行号」，并带可信度标记；
- 供 AI 编码窗口（支持 MCP 的客户端或直接 HTTP 调用）做 bug 定位、代码审查、合并评估、根因分析。

它解决的核心问题是：**让 AI 回答代码问题时不再靠猜，而是拿得到、核得动、说得清出处的证据。**

---

## 1.5 一条证据链的完整旅程（通俗执行流程）

### 场景设定

假设你是一个开发者，手里有三个分支的代码仓库（前端、后端、质控），
还有一个第三方厂商给的 `.dll` 文件和一份 `.apk` 安装包。
你想问 AI：「这个报错是哪个函数引起的？整个调用链涉及谁？」

### 第一步：数据自动进来（你什么都不用做）

服务后台有一个守护进程，每 60 秒自动做以下事情：

```
你的 Git 仓库（远端）
    │
    │ git fetch（拉取最新提交）
    ▼
┌────────────────────────────────────────────────────┐
│ 发现新提交 → 快进工作区 → 启动两条并行管道：          │
│                                                     │
│ 管道 A（源码图谱）—— GitNexus CLI                   │
│   解析每个 .py/.js/.ts/.vue 文件                     │
│   → 提取函数、类、调用关系、执行流                    │
│   → 存入图数据库（每分支独立目录）                    │
│                                                     │
│ 管道 B（中文语料）—— Python RAG 服务                 │
│   扫描每个文件的中文注释和文档                        │
│   → 切成 400 字块 → 调 GLM 模型生成向量              │
│   → 存入向量库（Chroma + MySQL 镜像）                │
│                                                     │
│ 管道 A 完成后自动触发管道 B 的增量更新                │
└────────────────────────────────────────────────────┘
```

**你只需把代码推到 Git 远端，约 1 分钟后索引自动跟上。**

### 第二步：你问一个问题（三路并行检索）

你在 ZCode / 浏览器 / 命令行输入：

```
GET /evidence?branch=feature/xxx&q=这个报错是哪个函数
```

服务**同时**发起三路检索（并行，互不阻塞）：

| 路 | 引擎 | 它在找什么 | 返回什么 |
|---|---|---|---|
| 路 1 | **GitNexus 代码图谱** | 符号名/语义匹配 → 函数、类、调用关系 | 定义位置（文件:行号）、调用方/被调方列表、执行流 |
| 路 2 | **RAG 中文检索** | 中文注释、docstring、文档里提到「报错」「函数」 | 相关中文块的文本 + 源码行号 |
| 路 3 | （如涉及二进制）**rea + Ghidra** | 反编译产物中的伪代码、字符串、调用图 | 伪代码 + evidenceId 证据编号 |

### 第三步：下钻与核对（精度保证）

检索结果不只给你一个列表——系统会**逐个深入**：

```
路 1 命中的 top 函数
    → 打开源文件，读取完整函数体（最多 8000 字符）
    → 追溯每一个调用方（谁调了它）
    → 追溯每一个被调方（它调了谁）
    → 核对行号是否与磁盘源码一致（防止索引过期）
    → 打上可信度标记（lineVerified / lineCorrected / ...）

路 2 命中的中文块
    → 定位到源码的哪一行
    → 关联到该行所在的函数
```

### 第四步：合并交付（一条响应，三路证据）

最终 JSON 响应包含：

```json
{
  "code": { "definitions": [...], "processSymbols": [...] },
  "docs": [...],
  "deep": [{ "symbol": "handleError", "file": "app/x.py", "line": 123,
             "content": "def handleError():...", 
             "callers": [{"file": "app/y.py", "line": 45}],
             "callees": [...] }],
  "files": [{ "file": "app/x.py", "code": [...], "docs": [...] }],
  "provenance": { "indexedCommit": "abc123", "ragBaseline": "abc123" },
  "rag": { "status": "ok", "stale": false }
}
```

**每条证据都带位置（文件：行号），你可以在编辑器里直接打开核对。**

### 第五步：如果涉及二进制（可选）

如果你还想问「编译出来的 exe 里这个函数长什么样」：

```
GET /artifact?branch=xxx&path=build/output/app.exe
  → 返回：逐文件 sha256 清单 + evidenceId

POST /binary {branch, path, action: "decompile", procedure: "handleError"}
  → 返回：Ghidra 12.2 反编译的 C 伪代码（带 evidenceId）
```

**三段证据链闭合：源码（行号）↔ 产物（sha256）↔ 二进制（伪代码）。**

### 第六步：跨分支合并（如果你想合并两个分支）

```
GET /merge-risk?branch=feature/A&branch2=feature/B
  → 返回：哪些文件两边都改了、行区间冲突预判、
          真实 git merge-tree 冲突清单、冲突块文本、冲突涉及的函数
```

**你不需要真的执行合并就能预判风险。**

---

### 整个系统里有哪些角色

```
┌────────────────── 你 ───────────────────┐
│                                         │
│  「这个报错是哪个函数？」                  │
│                                         │
└─────────────┬───────────────────────────┘
              │
              ▼
┌─────────────────────────────────────────┐
│  9999 守护进程（你唯一需要记住的入口）      │
│                                         │
│  ┌───────────┐  ┌───────────┐  ┌──────┐ │
│  │GitNexus   │  │RAG 检索    │  │rea   │ │
│  │源码图谱    │  │中文语料    │  │+     │ │
│  │           │  │           │  │Ghidra│ │
│  └───────────┘  └───────────┘  └──────┘ │
│   代码结构证据      中文知识证据     产物证据 │
│                                         │
│  三路结果合并 → 一份完整证据包              │
└─────────────────────────────────────────┘

后台还有（自动运行，你不用管）：
├─ 60 秒轮询 → 分支同步 → 索引重建
├─ 卡死监控 → 日志+CPU 双信号 → 5 分钟杀重试
├─ RAG 自愈 → 基线落后自动补发
└─ AgentDeck / CCAM / agents-observe → 实时监控面板
```

### 一句话总结

> **你推代码 → 系统自动建索引 → 你问问题 → 系统三路并行检索 → 每条结论带位置和 commit → 你在编辑器里核对。**
> 整个过程**零人工干预、零模型调用、全只读**。

---

## 2. 设计目标与原则

| 原则 | 具体含义 | 实现方式（详见对应章节） |
|---|---|---|
| 只读 | 不破坏任何分支、不产生业务副作用 | git 命令白名单；只 `fetch` / `merge --ff-only` / `checkout --detach`；禁止 `push` / `reset --hard` / `clean` |
| 分支显式 | 多分支场景绝不静默落到第一条分支 | 所有端点 `branch` 必填，缺失回 400；分支名与索引别名都可用于解析 |
| 证据双路 | 代码结构与中文知识互补，不互相替代 | `/evidence` 并行取 GitNexus + RAG，任一路失败不拖垮另一路 |
| 位置可核对 | 每个「文件:行号」都要能被人打开文件核对 | 统一行号扫描器 + 可信度标记 + 端到端行号核对脚本 |
| 失败可区分 | 「没有」与「查不了」必须分开 | 明确的 HTTP 状态码语义；RAG 健康状态独立上报 |
| 可观测 | 索引、检索、摄取、队列、异常都看得见 | `/status`、`/rag/state`、`/rag/stats`、结构化日志 |
| 可自愈 | 服务重启、对端停机后能自动追平 | RAG 基线落后自愈、增量摄取失败指数退避、索引失败退避重试 |
| 安全默认 | 无鉴权服务只在本机回环可用 | 只绑回环；拒绝浏览器页面发起的写请求；高风险端点默认关闭 |
| 配置与密钥分离 | 换模型/换口令不改代码 | 配置文件只写 `${VAR}` 占位符，真实值放独立密钥文件或真实环境变量 |

---

## 3. 总体架构

### 3.1 进程与端口

```
┌──────────────────────────────────────────────────────────────────────┐
│                         调用方（AI 客户端 / 脚本）                     │
│   方式 A：MCP stdio（GitNexus MCP）    方式 B：HTTP GET/POST           │
└───────────────┬───────────────────────────────────┬──────────────────┘
                │                                   │
                │                         ┌─────────▼──────────┐
                │                         │ 9999 守护进程       │
                │                         │ Node.js（无框架）    │
                │                         │ - HTTP 路由/校验     │
                │                         │ - 60s 轮询同步       │
                │                         │ - 单 worker 分析队列  │
                │                         └───┬───────┬────────┘
                │                             │       │
                │                 ┌───────────▼──┐  ┌─▼──────────────┐
                │                 │ GitNexus CLI  │  │ 9998 RAG 服务   │
                │                 │ 子进程（图谱） │  │ Python 线程服务器│
                │                 └───────┬──────┘  └──┬──────────────┘
                │                         │            │
                │              ┌──────────▼───┐   ┌────▼─────────┐
                │              │ 每分支索引目录 │   │ Chroma 向量库 │
                │              │ (LadybugDB)   │   │ + MySQL 镜像  │
                │              └──────────────┘   └──────────────┘
                │
        ┌───────▼────────────┐
        │ 各分支索引 worktree │  ← 由守护进程快进/检出，保持与远端一致
        │ （只读使用，禁改）   │
        └────────────────────┘
```

| 进程 | 端口 | 技术 | 职责 |
|---|---|---|---|
| 守护进程 | 9999 | Node.js 24 | 配置校验、分支同步、索引构建调度、HTTP 端点、`/rag/*` 反向代理、观测状态 |
| 检索服务 | 9998 | Python 3.13 | 中文语料抽取、分块、向量化、BM25 + 向量混合检索、增量摄取、一致性对账 |
| GitNexus CLI | 子进程 | Node.js 包 | 建代码图谱索引；查询符号/调用链/影响面/Cypher |
| MCP Server | 子进程 | GitNexus CLI `mcp` | 给支持 MCP 的客户端提供工具式调用（stdio） |
| rea + Ghidra 12.2 | stdio MCP / 本地 CLI（不占端口） | 产物侧证据 provider：安装包/二进制清单（sha256）、原生反编译伪代码；由 9999 新端点 `/artifact` `/binary` 按需调用 |

**对外只需要暴露 9999。** 9998 是内部实现细节；9999 把 `/rag/*` 原样代理到 9998，并在代理层做超时、断连、错误码处理。

### 3.2 两条数据通路

**写路径（索引维护，后台自动）：**

```
定时器(60s)
  → 并行 fetch 所有分支
  → 比较 origin/<branch> 与已索引 commit
  → 需要更新则入队（全局单 worker）
  → 检查 worktree 已跟踪文件是否干净
  → merge --ff-only / checkout --detach
  → gitnexus analyze（增量，含向量）
  → 成功后触发该仓库 RAG 增量摄取
  → 更新 /status
```

**读路径（查询，按需）：**

```
GET /evidence?branch=&q=
  → 解析分支（名或别名）
  → 并行：
       GitNexus query（符号/流程）
       RAG search（中文文档/注释）
  → top 符号下钻 context（源码 + 调用链）
  → docs 命中的源码文件下钻所在定义
  → 行号按磁盘源码核对
  → 按文件聚合 + 可信度标记 + 说明
```

### 3.3 为什么是「双引擎」而不是一个

| 维度 | GitNexus（代码图谱） | RAG（中文知识） |
|---|---|---|
| 擅长 | 符号、调用关系、执行流、影响面、跨文件依赖 | 中文注释/docstring/文档/PDF/DOCX 的语义与关键词检索 |
| 弱项 | 中文分词弱（FTS 关闭 CJK 分词以规避 FTS 构建死锁） | 不理解调用关系，只按文本相关度 |
| 数据形态 | 每分支一份嵌入式图数据库 | 每仓库一个 Chroma collection + MySQL 镜像 |
| 一致性 | 由 analyze 决定 | 由 git 提交增量摄取决定 |
| 失败影响 | 代码证据缺失 | 中文证据缺失 |

两者**互不读写**，只在 `/evidence` 层合并。因此任一侧故障都不会让另一侧失效，且失败原因可分别上报。

---

## 4. 技术栈与依赖

### 4.1 运行时

| 组件 | 版本（本机实测） | 用途 |
|---|---|---|
| Node.js | 24.21.0 | 守护进程、GitNexus CLI、MCP Server |
| Python | 3.13.14 | RAG 检索服务 |
| GitNexus CLI | 1.6.12 | 代码图谱索引与查询 |
| Git | 系统安装版（绝对路径调用） | 同步、diff、grep、merge-tree |
| MySQL | 8.4.7 | RAG 块镜像与审计 |
| ChromaDB | 1.5.9（PersistentClient，cosine HNSW） | 向量存储与近邻检索 |

### 4.2 Python 依赖

| 包 | 版本 | 用途 |
|---|---|---|
| jieba | 0.42.1 | 中文分词（搜索模式 + 精确模式） |
| rank-bm25 | 0.2.2 | BM25Okapi 关键词检索 |
| chromadb | 1.5.9 | 向量库客户端 |
| pymysql | 1.2.4 | MySQL 访问 |
| pypdf | 7.2.0 | PDF 文本抽取（按页） |
| python-docx | 1.2.0 | DOCX 段落/表格抽取 |
| numpy | 2.5.5 | 向量运算、余弦相似度 |

> RAG 服务的 HTTP 层使用 Python 标准库 `ThreadingHTTPServer`，不依赖 Web 框架；所有响应统一 JSON。

### 4.3 Node 侧依赖策略

- 守护进程**零第三方运行时依赖**：只用 `http`、`fs`、`path`、`child_process`、`crypto` 等标准库。
- GitNexus 以**离线包**形式提供（自带 Node 运行时、CLI、模型缓存目录），通过绝对路径调用，避免 PATH 漂移。
- 测试使用 Node 内置 `node:test`，无额外测试框架。

### 4.4 外部服务依赖（可替换）

| 依赖 | 协议 | 说明 |
|---|---|---|
| Embedding 服务 | HTTP，OpenAI 兼容 `/embeddings` | 模型 `embedding-3`，1024 维；批量 64（RAG）/ 16（索引，带最小间隔） |
| Git 远端 | HTTPS/SSH | 只 `fetch`，不做任何写操作 |
| 可选 LLM 网关 | HTTP | 仅业务项目自身使用；证据服务本身**不调用任何 chat 模型** |

> 所有密钥、地址、模型名、维度均通过环境变量或占位符注入，配置文件中不出现明文（见 15.3）。

### 4.5 部署形态

| 项 | 做法 |
|---|---|
| 开机自启 | Windows 任务计划程序，`ONLOGON` 触发器，交互式令牌，无需存密码；失败自动重启（3 次 / 间隔 1 分钟） |
| 进程守护 | PID 文件 + 端口握手校验，防止双开；PID 被复用时覆盖而非误杀 |
| 日志 | 守护进程 `daemon.log`（2 MiB 轮转）；每次 analyze 单独日志，保留 14 天自动清理；RAG 独立日志 |
| 离线 | Node 运行时、CLI、模型缓存、临时目录全部落在安装盘，不写系统盘 |

---

## 5. 多项目、多分支管理模型

### 5.1 配置驱动

一个 JSON 配置文件描述全部分支，核心字段：

```jsonc
{
  "host": "127.0.0.1",              // 只允许回环
  "port": 9999,
  "pollIntervalSeconds": 60,
  "ragPort": 9998,                   // 0 = 关闭 RAG 代理
  "analyzeTimeoutSeconds": 3600,
  "analyzeConcurrency": 1,           // 同时跑几个 analyze（代码支持 1..N，本机实测并行 CLI 会争共享资源，建议 1）
  "analyzeStallSeconds": 300,        // analyze 卡死检测：日志停滞+进程 CPU 冻结达此秒数即杀掉重试；0 = 关闭
  "rea": {                           // 产物侧证据 provider（rea + Ghidra），可选
    "cli": "<OFFLINE_HOME>/rea/package/scripts/rea.mjs",
    "nodeExe": "<NODE_EXE>",
    "ghidraInstallDir": "<D:/tools/ghidra>",
    "javaHome": "<D:/tools/jdk-25>",
    "tempDir": "<D:/rea-tmp>",
    "artifactRoots": ["<D:/rea-samples>"],   // 允许分析的样本白名单（外的路径 404）
    "inspectTimeoutSeconds": 60,
    "binaryTimeoutSeconds": 180,
    "artifactCacheSeconds": 180,
    "binaryCacheSeconds": 600
  },
  "nodeExe": "<NODE_EXE>",
  "gitnexusCli": "<GITNEXUS_CLI_JS>",
  "logDir": "<DAEMON_HOME>/logs",
  "runDir": "<DAEMON_HOME>/run",
  "env": {                           // 传给 CLI 子进程的环境
    "GITNEXUS_FTS_CJK_SEGMENTATION": "none",
    "GITNEXUS_EMBEDDING_URL": "${GITNEXUS_EMBEDDING_URL}",
    "GITNEXUS_EMBEDDING_MODEL": "${GITNEXUS_EMBEDDING_MODEL}",
    "GITNEXUS_EMBEDDING_API_KEY": "${GITNEXUS_EMBEDDING_API_KEY}",
    "GITNEXUS_EMBEDDING_DIMS": "${GITNEXUS_EMBEDDING_DIMS}",
    "GITNEXUS_EMBEDDING_BATCH_SIZE": "16",
    "GITNEXUS_EMBEDDING_MIN_INTERVAL_MS": "100"
  },
  "branches": [
    {
      "branch": "<BRANCH_A>",        // 远端分支名（请求可用它）
      "worktree": "<WORKTREE_A>",    // 专用索引工作区（必须独立）
      "storage": "<INDEX_ROOT>/<SLOT_A>",
      "name": "<ALIAS_A>",           // 索引别名（请求可用它；也是 RAG 的 repo 名）
      "mode": "branch",              // branch = ff-only；detached = checkout --detach
      "skipFts": true,               // 可选：analyze 跳过 FTS 构建（个别仓库 FTS 构建死锁时）
      "embeddings": false,           // 可选：跳过 analyze 的向量阶段（CLI 该阶段有冻结 bug 时）
      "syncEmbeddings": true,        // 配合上一项：analyze 成功后自动跑 `embeddings sync` 独立通路补向量
      "noParseCache": true           // 可选：跳过解析缓存回放（缓存状态可疑/反复中断的分支）
    }
    // ... 其余分支
  ],
  "layersPath": "<DAEMON_HOME>/layers.json",
  "glossaryPath": "<DAEMON_HOME>/glossary.json",
  "profile": { "enabled": false }
}
```

### 5.2 四层隔离

| 隔离层 | 粒度 | 目的 |
|---|---|---|
| Worktree | 每分支一个独立工作目录 | 分支之间不争抢 HEAD；互不覆盖文件 |
| 索引存储 | 每分支一个 `storage` 目录 | 图数据库互不干扰；可单独重建 |
| RAG 集合 | 每仓库 `code_chunks__<alias>` | 向量空间按仓库隔离；检索不会串库 |
| 关系库 | `rag_chunk.repo` 列 + 索引 | 审计、对账、按仓库统计 |

此外，RAG 侧还有**每仓库独立的内存状态**（语料、BM25、文档频率），加载与发布是原子替换；某仓库加载失败只会让它自己返回 503，不会拖住其他仓库。

### 5.3 分支解析与「必须显式」

- 请求参数 `branch` 接受两种值：远端分支名（如 `<BRANCH_A>`）或索引别名（如 `<ALIAS_A>`），大小写不敏感。
- **缺失或空白 → 400**，绝不静默使用第一条分支。
- 未知分支 → 404，并返回可用分支列表。

这条规则是多分支服务最容易踩坑的地方：静默默认会让人查错分支而不自知。

### 5.4 `branch` 与 `detached` 两种跟随模式

| 模式 | 同步动作 | 适用 |
|---|---|---|
| `branch` | `git merge --ff-only origin/<branch>` | 普通分支，要求快进；分叉/强制推送时停下报警 |
| `detached` | `git checkout --detach origin/<branch>` | 不希望 local 分支指针被移动的场景（例如该工作区只用于索引） |

两种模式都**不会创建、删除或推送任何分支**。

### 5.5 新增一个项目/分支的步骤

1. 准备一个**专用** worktree（不要用开发者日常编辑目录，避免未提交改动导致同步跳过）；
2. 在配置 `branches[]` 增加一项（branch / worktree / storage / name / mode）；
3. 在 RAG 配置 `repos[]` 增加同名 `repo` 与对应 worktree/branch；
4. 重启两个服务（或执行一次重建）；
5. `GET /status` 确认 `indexedCommit == remoteCommit`，`rag.repos[].stale == false`。

---

## 6. 索引维护执行流程（写路径）

### 6.1 主循环

```text
启动
 ├─ 加载并校验配置（失败 → 写日志并退出）
 ├─ 从磁盘预读每个分支的 indexedCommit 与 worktree HEAD（避免启动初期误报「未索引」）
 ├─ 启动 HTTP 监听（成功后才写 PID 文件）
 └─ 立即执行一轮，此后每 60s 一轮

每一轮（同一时刻至多一轮，RoundLock）
 ├─ 并行 fetch 所有分支（异步，不阻塞事件循环）
 ├─ 对每个分支：
 │    remoteCommit = rev-parse origin/<branch>
 │    worktreeHead = rev-parse HEAD
 │    indexedCommit = 索引元数据 lastCommit
 │    若远端分支不存在 → 记录明确错误，停止跟随
 │    needsSync = (remoteCommit && remoteCommit != indexedCommit)
 │    若「索引已对齐 worktree HEAD」且 remote 是 indexed 的祖先 → needsSync = false
 ├─ 入队条件：needsSync 或 forceReindex，且未在分析/未排队、且未处于失败退避
 └─ 非 dry-run 时：对「RAG 触发未被接受」和「RAG 基线落后」的分支补发摄取
```

### 6.2 队列与并发

- **N worker FIFO 队列**（`analyzeConcurrency`，默认 1，可配 1..6）：同一时刻至多 N 个 analyze 并行。代码支持并行（每分支独立 worktree/storage，数据层安全），但**本机实测多个 CLI 并发会在共享资源上互相冻结**（2026-12-10 双实例同时冻结实证），因此生产建议保持 1；卡死由下述双信号监控兜底。
- 队列任务异常被吞掉但不阻塞后续任务；`/status.queue` 暴露 `current`、`running`、`concurrency`、`pending`。
- 查询侧另有 **GitNexus 子进程信号量（容量 2）**：每个查询都会打开几百 MB 的索引库，限制并发既保护内存也避免把磁盘打满。

### 6.3 同步前置守卫

| 检查 | 不通过时 |
|---|---|
| `git status` 能正常执行 | 记录 `status-failed`（区分「git 坏了」与「工作区脏」） |
| 已跟踪文件干净 | 记录 `skipped/dirty-tree`，跳过该分支（保护 WIP）；未跟踪临时产物不算脏 |
| `branch` 模式当前分支正确 | 记录 `wrong-branch` 并停止 |
| worktree 根目录无 `git.exe`/`git.cmd` 等影子文件 | 拒绝启动该分支的 analyze |

> 影子文件检查是必要的：GitNexus CLI 内部用裸命令名 `git`，而它的 cwd 就是 worktree；一旦工作区根目录出现同名可执行文件，就会被优先执行。

### 6.4 快进 / 检出与失败分类

- `branch` 模式：`merge --ff-only origin/<branch>`；
- `detached` 模式：`checkout --detach origin/<branch>`；
- 操作期间置 `syncing=true`，所有读 worktree 的接口返回 **409**，避免读到替换到一半的文件；
- 失败原因按 stderr 分类，而不是一律报「non-fast-forward」：

| 分类 | 触发 | 处置 |
|---|---|---|
| `lock-conflict` | `index.lock` 被占用 | 退避后自动重试 |
| `local-changes-conflict` | 未跟踪文件会被覆盖、本地改动会被覆盖 | 停下，提示人工处理 |
| `non-fast-forward` | 远端被改写 / 本地有未推送提交 | 停下，需人工介入 |
| `git-failed` | 其他 | 退避重试 |

### 6.5 analyze 子进程治理

调用形式（参数含义以 CLI 帮助为准）：

```text
<node> <gitnexus-cli> analyze .
  --index-only          # 只写索引，不往源码工作区写文件
  --embeddings 0        # 开启向量生成，0 = 不设节点上限
  --no-stats            # 不把易变统计写进 AGENTS.md / CLAUDE.md
  --name <alias>        # 索引别名，查询时用 -r <alias> 精确命中
```

治理要点：

- `GITNEXUS_STORAGE_PATH` 指向该分支独立存储目录，优先级最高；
- **双信号卡死检测**（`analyzeStallSeconds`，默认 300s，0 = 关闭）：① analyze 日志大小持续无增长 ② 子进程累计 CPU 无增长（≥0.1s 差值视为活跃，排除「安静但正在算」的合法阶段）——两个条件同时成立才判定卡死，**5 分钟内杀掉整棵进程树并自动重试**（替代干等 1 小时总超时）。失败在 `lastResult` 标 `stalled`；
- 每分支可选参数（branches[]）：`skipFts`（跳过 FTS 构建，个别仓库 FTS 死锁时）、`embeddings:false` + `syncEmbeddings:true`（绕开 CLI embedding 阶段冻结 bug，分析后用 `embeddings sync` 独立通路补向量）、`noParseCache`（跳过解析缓存回放）；
- 超时（默认 3600s）到点**杀整棵进程树**（CLI 会派生 worker，只杀主进程杀不干净）；
- stdout/stderr 重定向到单独日志文件，失败时只回读尾部若干行作为错误摘要；
- 日志按天清理（保留 14 天）；
- 成功后回读索引元数据里的 `lastCommit` 作为新的 `indexedCommit`；
- 手动重建标记 `forceReindex` **只豁免一次**，无论成败都清掉，避免失败后每 60 秒重跑占住队列。

### 6.6 失败退避

```text
第 n 次失败后等待 = min(60s × 2^(n-1), 3600s)
即 1、2、4、8、16、32、60、60… 分钟
成功后 failCount 与 retryAt 归零
```

退避状态通过 `/status.branches[].failCount / retryAt` 可见。

### 6.7 RAG 跟进入口

| 触发点 | 说明 |
|---|---|
| analyze 成功 | 立即向 9998 发 `POST /rag/ingest {repo}`，结果记在 `/status.branches[].ragIngest` |
| 每轮轮询补发 | 上次状态是 `busy / unreachable / rejected / pending` 的分支，每轮补发一次（静默，状态变化才打日志） |
| 基线落后自愈 | 每轮读取 `/status.rag.repos[]`，`stale=true` 且不在摄取、不在分析 → 补发 |
| 手动 | `POST /rag/ingest`（仅脚本/命令行） |

> `ragIngest=accepted` 只代表 9998 收下了请求；**判断 RAG 是否真的跟上分支，要看 `rag.repos[].stale / baseline / head`**。

---

## 7. 查询与分析端点（读路径）

### 7.1 端点总表（9999）

| 端点 | 方法 | 用途 | 关键参数 |
|---|---|---|---|
| `/status` | GET | 守护进程、队列、全部分支、RAG 真实状态、`providers.rea`（产物侧 provider 是否就绪） | — |
| `/sync` | POST | 立即触发一轮同步（与定时器共用锁） | — |
| `/evidence` | GET | **首选入口**：代码 + 中文文档 + 源码下钻，带 **`provenance`** 溯源块（`indexedCommit` / `worktreeHead` / `ragBaseline` / `ragStale` / `indexBuiltAt`） | `branch`、`q` |
| `/context` | GET | 单符号：完整源码 + 调用方/被调方 | `branch`、`name`、`file?` |
| `/query` | GET | 混合检索；中文自动路由 RAG，英文走图谱 | `branch`、`q` |
| `/grep` | GET | 逐字精确检索代码文本 | `branch`、`q`、`path?` |
| `/runtime` | POST | 日志/堆栈「文件:行号」→ 精确函数 + 近期提交 | `branch`、`log` |
| `/impact` | GET | `base...HEAD` 变更行 → 被改函数（分页拿全） | `branch`、`base?`、`offset/limit` |
| `/coupling` | GET | 历史共改文件 / 热点 / 作者 | `branch`、`file?` |
| `/layering` | GET | 分层违规（IMPORTS 边） | `branch` |
| `/merge-risk` | GET | 跨分支合并风险 + 真实冲突 + 冲突块 | `branch`、`branch2` |
| `/private-leak` | GET | 私有符号跨文件反向依赖 | `branch` |
| `/hotspots` | GET | 疑似性能热点（静态猜测） | `branch` |
| `/review` | POST | 审查证据包（不调用模型） | `branch`、`base?` |
| `/review/validate` | POST | 复核 findings 的 file/line 是否真实变更行 | `branch`、`findings[]`、`head` |
| `/reindex` | POST | 触发增量重建（仅脚本/命令行） | `branch?` |
| `/glossary` | GET/POST | 业务术语表 | `q` / `{term, aliases, anchors}` |
| `/profile` | POST | 性能采样（**默认关闭**） | — |
| `/artifact` | GET | **产物侧证据**：dist/安装包/目录的静态清单（逐文件 sha256/大小/类型 + `evidenceId`），白名单限分支工作区与 `rea.artifactRoots` | `branch`、`path` |
| `/binary` | POST | **二进制深度分析**（Ghidra 12.2）：`overview` / `procedures` / `decompile` / `xrefs`，返回 `evidenceId`；body `{branch,path,action,procedure?}` | `branch`、`path`、`action`、`procedure?` |
| `/rag/*` | GET/POST | 代理到 9998 | 同 9998 |

### 7.2 统一前置校验

```text
pre(branch, {index})
  ├─ branch 为空            → 400（不会静默默认）
  ├─ 解析不到               → 404（附可用分支）
  ├─ 需要索引但还没建        → 409（提示稍后重试，不要自行触发写接口）
  ├─ 需要索引但正在重建      → 409
  └─ 工作区正在快进/检出     → 409（任何读 worktree 的接口）
```

> `/impact`、`/review`、`/runtime`、`/grep`、`/coupling`、`/hotspots` **不依赖索引**，索引重建期间照常可用；它们只受 `syncing` 影响。

### 7.3 状态码语义（调用方必须区分）

| 码 | 含义 | 调用方动作 |
|---|---|---|
| 400 | 参数错误（缺 branch/q、控制字符、`-` 开头、非法 JSON） | 修正参数，不要重试原请求 |
| 403 | 功能关闭 / 非本机直连 / 写接口被浏览器页面调用 | 换脚本调用或联系维护者 |
| 404 | 分支或符号确实不存在（`/context` 的 404 才是「真没有」） | 换词/换名；不要当成服务故障 |
| 409 | 还没有索引 / 正在重建 / 工作区更新中 / 复核时 HEAD 前进 | **稍后用同一条请求重试** |
| 413 | 请求体超过 5 MB | 截断日志再发 |
| 502 | GitNexus/RAG 调用失败或配置损坏 | **不是「没查到」**，稍后重试 |
| 503 | RAG 语料加载中 | 等 1~2 分钟重试同一条查询，不要换词 |
| 504 | RAG 超时 | 稍后重试 |

---

## 8. 统一证据入口 /evidence

### 8.1 执行流程

```text
/evidence?branch=B&q=Q
 ├─ pre(branch, index=true)
 ├─ Promise.all(
 │    GitNexus query(Q)        → definitions / process_symbols / processes
 │    RAG search(B.alias, Q)   → results / terms / freshness
 │  )
 ├─ deepDive(top 4 符号)
 │    按 kind 优先函数/方法/类、排除测试、按 uid 精确查
 │    → 完整源码（磁盘，≤8000 字符）+ callers/callees（各前 8）+ importers
 ├─ docDeepDive(top 3 doc 命中文件)
 │    只对生产源码、只对「命中行所在函数/类」下钻
 ├─ 行号核对（verifySymbolLines / fillCallLines）
 └─ mergeEvidence：code[] / docs[] / deep[] / files[] / rag / notes
```

### 8.2 返回结构（要点）

| 字段 | 内容 |
|---|---|
| `code.definitions[]` | 符号命中：file / line / endLine / symbol / kind / uid / 可信度标记 |
| `code.processSymbols[]` | 执行流节点符号（行号已校正） |
| `code.processes[]` | 执行流（前 5） |
| `docs[]` | 中文命中：file / line / text / kind / score / matchedTerms / weak |
| `deep[]` | top 符号：源码 + callers/callees/importers + processes + uid + 标记 |
| `files[]` | 按文件聚合（同一文件既有代码又有文档的最先看） |
| `rag` | `status`（ok/loading/unreachable/error）、baseline、head、stale、note |
| **`provenance`** | **溯源块**：`indexedCommit`（索引基于哪个提交）、`worktreeHead`、`ragBaseline`/`ragHead`/`ragStale`、`indexBuiltAt`——引用结论时带上，即可追溯到确切证据版本 |
| `notes[]` | 标记解释、未核对数量、RAG 降级说明 |

### 8.3 设计细节

- **并行不互相阻塞**：`Promise.all` 包住两路，任一路异常被捕获成错误字段，另一路照常返回。
- **下钻有上限**：deep 4 个、docs 下钻 3 个、源码 8000 字符；防止单次请求越来越慢。
- **测试优先排除**：`isTestPath` 同时识别目录段 `test/`、`tests/` 与文件名 `test_*.py`、`*_test.py`、`*.test.*`、`*.spec.*`；但区分大小写，避免把 `fixed_test_models.py` 这类生产数据模块误判。
- **importers 与 callers 分离**：`IMPORTS` 边不等于调用边；混在一起会把「谁 import 了这个文件」当成「谁调用了这个符号」。
- **`weak` 文档命中**：只靠不高的向量相似度进来的结果会标 `weak`，提示引用前先看原文。
- **RAG 健康状态独立**：`rag.status != ok` 时 `docs` 为空**不代表没有**；`notes` 里会给出明确的重试建议。

---

## 9. 行号可信体系（srcloc）

### 9.1 为什么需要

GitNexus 的执行流节点保存的是**索引建立时**的位置，增量分析后可能落后于真实文件。用户要拿行号去代码里核对，所以所有对外位置都必须以**磁盘源码**为准再核对一遍。

### 9.2 统一扫描器

全服务只有一套「定义识别」规则，`/runtime`、`/impact`、`/review`、`/context`、`/query`、`/evidence` 共用：

- 读取上限 2 MB；缓存 4000 个文件（按 mtime 失效）；
- Python：按缩进与签名算函数体结束行；函数体内的多行字符串、顶格注释不会把函数截断；
- JS/TS：按「语句在哪里结束」判断（箭头函数、表达式体、链式调用、多行模板串、`},` 收尾）；
- Vue：只保留 `<script>` 块，`<template>`/`<style>` 行置空但**行号不变**（`raw` 保留原文）；
- 常量/变量只认同名常量或赋值形式，不会被「修正」到同名 `def` 上；
- 装饰器单独给 `decoratorLine`，起始行归一到 `def`。

### 9.3 可信度标记

| 标记 | 含义 | 调用方该怎么做 |
|---|---|---|
| `lineVerified` | 起始行与源码一致 | 可直接引用 |
| `lineCorrected` | 索引位置过期，已按源码修正 | 可引用，注明已修正 |
| `lineAmbiguous` | 同文件多处同名定义，已按就近原则选一个 | 引用前人工确认 |
| `lineUnverified` | 没核对过：源码扫描没认出这种写法，或找不到该名字 | **引用前必须打开文件确认** |
| `lineFormFallback` | 索引标成函数、源码里是同名常量（`computed(...)`/`ref(...)`） | 行号已按常量定位，可引用 |
| `decoratorLine` | 装饰器所在行 | 需要看装饰器时用 |

### 9.4 调用方/被调方行号

`CALLS` 边本身不带行号。服务会对 callers/callees 逐个去源码里找定义补全行号；找不到时 `line=null`，并在 summary 的 `notes` 里计入「未核对位置」。

### 9.5 质量证据

- 端到端行号核对脚本：对运行中的服务抽样核对起始行与结束行；
- Python AST 基准：对全部工作区的 `def/class` 起止行与装饰器行做全量比对；
- 定义结束行真实样例集：覆盖箭头函数、链式调用、多行模板串、`.vue`、冷扫描等写法。

---

## 10. 变更、审查与跨分支分析

### 10.1 `/impact`：变更行 → 被改函数

```text
git diff -U0 base..HEAD
  → 解析 "+++ b/<file>" 与 "@@ ... +start,count @@"
  → 每文件得到新侧变更行集合（单 hunk 展开上限 20000 行，超出记 truncated）
  → 只处理源码文件；逐文件 scanDefs
  → 对每个变更行 encloseLine：落在哪个函数/类
  → 去重、排序；不属于任何定义的行归入 moduleLevel
  → 分页返回：changedSymbols（本页）+ totalSymbols（完整去重总数）
```

关键点：

- **不设符号总数上限**，用 `offset/limit` 翻页即可拿全；`totalSymbols` 永远代表完整总数；
- 扫描文件数上限 4000，超出会计入 `filesSkipped`，响应里 `symbolsTruncated=true` 说明结果不全；
- 每扫 20 个文件让出一次事件循环，期间 `/status` 照常响应。

### 10.2 `/review` + `/review/validate`：审查闭环

`/review` 只产出证据，**不调用任何模型**：

- diff 按文件切段，源码优先，单文件 ≤6000 字符，总预算 60000 字符；
- 返回 `head`（证据包对应提交）、`files`、`changedLines[file]`、`changedSymbols`；
- 分支在审查期间被快进 → `/review/validate` 返回 409，避免拿新代码复核旧结论。

`/review/validate` 做**后置硬校验**：每条 finding 的 `file` 必须在变更文件里，`line` 必须是该文件真实的变更行；不通过时给出最近的变更行。模型编造的行号一律丢弃。

### 10.3 `/merge-risk`：跨分支合并风险评估

这是「不破坏任何分支」前提下做合并预判的核心端点。

```text
/merge-risk?branch=A&branch2=B
 ├─ 校验 A、B 属于同一 git 仓库（rev-parse 对比）
 ├─ 基准：merge-base(A,B) 与 origin/dev（两个都分析）
 ├─ 对每个基准：
 │    git diff base..A / base..B → 变更文件 + 行集合
 │    common = 两侧都改过的文件（按源码优先排序）
 │    行区间预判：aRanges / bRanges / overlap
 ├─ 权威冲突：git merge-tree --write-tree A B
 │    exit=0 → 干净树；exit=1 → stdout 里的 CONFLICT 列表
 │    解析 content 冲突与 modify/delete 冲突
 ├─ 冲突详情（每个冲突文件，并发 6）：
 │    aDiff / bDiff（git diff -U3 base A/B -- file）
 │    conflictBlock：临时目录 git merge-file --diff3 生成，带 <<<<<<< 标记
 │    冲突符号：变更行落在哪些函数
 │    冲突符号的调用方（最多 12 个）
 └─ 返回 mergeBase / bases[] / mergeTree / conflictDetails[] / note
```

设计要点：

- **只读 git**：不 checkout、不写 ref、不碰分支；`merge-tree --write-tree` 只在 `.git/objects` 写少量不可达松散对象，可被 gc 回收；
- **双基准**：只看 merge-base 会漏掉「相对目标分支」的差异；同时看 `origin/dev` 更贴近实际合并；
- **行级归属**：每个冲突文件同时给两侧改动行区间与两侧 diff 文本，不用人工比对；
- **冲突块截断在完整 `>>>>>>>` 边界**，不会返回半截标记；
- **同仓库校验**：跨仓库比较没有意义，直接 400。

### 10.4 `/private-leak`：私有符号反向依赖

```cypher
MATCH (a)-[r:CodeRelation {type:'CALLS'}]->(b)
WHERE b.name STARTS WITH '_' AND a.filePath <> b.filePath
RETURN b.name, b.filePath, a.name, a.filePath, r.reason
```

- 排除 dunder（`__init__` 等构造调用不是越界）；
- 定义文件的 `__all__` 显式列出的符号 → 豁免（可审计名单）；
- 分类：`realLeaks`（生产定义 + 生产调用）、`testOnlyCallers`（只有测试调用）、`definedInTest`；
- 按 `app/profiles/<name>/` 聚合 `byProfile`，其余归 `core`；`v2`、`_shared` 视为基础设施；
- 单次最多返回 200 条，超出 `violationsTruncated=true`。

### 10.5 `/layering`、`/coupling`、`/hotspots`

| 端点 | 算法 | 注意 |
|---|---|---|
| `/layering` | 把 `layers.json` 的「禁止方向」转成 Cypher，查 `IMPORTS` 边 | 规则配置损坏回 502，不会伪装成「0 违规」；有规则没跑成时 `partial=true` |
| `/coupling` | `git log` 最近 2000 个提交的共改矩阵 + 文件 churn | 离线统计，不跑模型 |
| `/hotspots` | churn × 文件体积，文件级 | 只是「疑似」，不是性能结论 |

---

## 11. RAG 中文检索层（核心算法）

### 11.1 语料范围与文件类型支持矩阵

| 文件类型 | 是否入库 | 抽取内容 | 行号语义 |
|---|---|---|---|
| `.py` | ✅ | `tokenize` 注释 + `ast` docstring | 源码真实行号 |
| `.js` `.ts` `.jsx` `.tsx` `.mjs` `.cjs` | ✅ | 整行注释、行尾注释、JSDoc | 源码真实行号 |
| `.vue` | ✅ | `<script>` 块内注释 | 源码真实行号 |
| `.md` `.markdown` `.txt` `.rst` | ✅ | 按空行分段，段内相邻行合并 | 文档真实行号 |
| `.pdf` | ✅ | 按页抽取，每块带 `[第N页]` | 文档内抽取序号 |
| `.docx` | ✅ | 段落 + 表格（按文档顺序，单元格带 `[表格]`） | 文档内抽取序号 |
| `.xlsx` `.pptx` | ❌ | 不解析 | 由调用方用表格/演示工具直接读 |
| 图片（png/jpg 等） | ❌ | 不做 OCR | 由 AI 客户端视觉能力转文字后再检索 |
| 纯英文内容 | ❌ | 只保留含中文的块 | 英文查询走 GitNexus |

文件清单取自 `git ls-files --cached --others --exclude-standard`（遵守 `.gitignore`），并跳过 `.git`、`node_modules`、`__pycache__`、虚拟环境、`dist`、`build`、`.next`、`chroma-data` 等目录；单文件上限 2 MB。

> 图片/表格的设计取舍：RAG 只做「文本语义检索」，不做多模态。图片由 AI 客户端的视觉模型转成文字后，**必须继续检索**（堆栈走 `/runtime`，业务描述/报错文案走 `/evidence` 或 `mode=exact`），不能停在「转文字」。

### 11.2 抽取规则（为什么不是简单正则）

- **Python 注释**：用 `tokenize` 的 `COMMENT` token，任何缩进层级都认；字符串里的 `#` 不会被误判。
- **Python docstring**：用 `ast` 取「模块/类/函数体的首语句字符串」，不能用「行首字符串」判断——括号内换行发的是 `NL` 而不是 `NEWLINE`，多行列表里的字符串会被误当成 docstring。
- **docstring 行号**：直接取源码中它占用的 `lineno..end_lineno`，不按解析后的字符串值数行（值里有反斜杠续行时行数会少，导致后续行号整体错位）。
- **JS/TS 注释**：扫描时跳过字符串/模板串/正则字面量，避免把字符串里的 `//` 当注释；整行注释、行尾注释、JSDoc 都识别。
- **Markdown**：按空行分段；纯标题段（只有一行 `## 部署`）并入下一段，不单独成块；分隔线（`# ----------`）直接丢弃。
- **PDF**：每页单独成块并加 `[第N页]` 前缀；**DOCX**：按文档真实顺序遍历段落与表格，合并单元格按底层元素去重。

### 11.3 分块（chunk）策略

| 参数 | 值 | 作用 |
|---|---|---|
| 单块最大字符 | 400 | 控制向量语义密度 |
| 行间隔容忍 | 2 行 | 两段注释之间隔超过 2 行就断块 |
| 中间隔代码 | 强制断块 | 不同位置的注释不能并成一块 |
| 分隔线 | 丢弃 | 避免检索结果开头是一串横线 |
| 超长行 | 在标点处切，找不到硬切 | 尽量保持语义完整 |
| 块起始行 | 每块记录自己的起始行 | 支持精确引用 |

块 id 是**内容寻址**的：

```text
id = "c_" + sha1(repo | branch | file | line | text)[:40]
```

因此：内容没变的块 id 不变，可跳过重复向量化；同一位置抽出两段相同文本时 id 相同，入库前会去重（Chroma 要求 id 唯一）。

### 11.4 存储设计：Chroma + MySQL

**Chroma（检索主库）**

- `PersistentClient`，本地目录持久化；
- 每仓库一个集合：`code_chunks__<repo>`；
- 距离函数 cosine；元数据：`repo / branch / file / line / kind / embedding_model / embedding_dims`；
- 分页读取（每页 8000）避免一次性 `get` 撞上 SQLite 变量数上限；
- 集合元数据记录向量模型与维度，用于换模型时自动清库。

**MySQL（镜像与审计）**

```sql
CREATE TABLE IF NOT EXISTS rag_chunk (
  id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  repo VARCHAR(128) NOT NULL,
  branch VARCHAR(128) NOT NULL,
  file_path VARCHAR(1024) NOT NULL,
  line INT NOT NULL,
  chunk_text TEXT NOT NULL,
  chroma_id VARCHAR(64) NOT NULL,
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
  UNIQUE KEY uq_chroma_id (chroma_id),
  KEY idx_repo (repo)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE INDEX idx_repo_file ON rag_chunk (repo, file_path);
```

- MySQL 是**镜像/审计**，检索本身只依赖 Chroma + 内存 BM25；
- MySQL 不可用时服务照常启动与检索，只记 WARNING（元数据写入降级为尽力而为）；
- 对账任务会删除「MySQL 有、Chroma 没有」的孤儿行；但若 Chroma 块数 < MySQL 的 50%，判定为集合丢失，**不删 MySQL**，改为提示重建。

**状态文件**

```json
{
  "<repo>": { "commit": "<已摄取到的提交>", "updatedAt": "<时间>" }
}
```

原子写（临时文件 + `os.replace`），Windows 下短暂占用会重试。

### 11.5 内存索引与加载

每个仓库在内存里维护一份只读快照：

| 结构 | 作用 |
|---|---|
| `corpus[]` | 块文本 + 元数据（repo/branch/file/line/kind） |
| `id_to_idx` | Chroma id → 数组下标 |
| `bm25` | `BM25Okapi(tokens)`，按块分词结果构建 |
| `df` | 每个词出现在多少个块里（文档频率），用于判断通用词/少见词 |

- 启动时后台逐仓库加载，**构建完成后一次性发布**（旧版先发布空 BM25，期间搜索会抛异常断连）；
- 加载失败的仓库按 15s → 30s → … → 240s 退避重试，最多 8 次；期间该仓库返回 503；
- 分词分批持 `jieba` 全局锁（每次 500 块），避免长时间占用导致所有仓库排队。

### 11.6 分词算法（查询与语料同一套）

```text
输入文本
 ├─ 识别 ASCII 标识符（[A-Za-z_][A-Za-z0-9_]*）
 │    整体保留：evidence_id 不会被拆成 evidence / _ / id
 │    含下划线时把各段也加入：evidence_id → evidence_id + evidence + id
 ├─ 连续中文交给 jieba.cut_for_search
 ├─ 过滤纯标点/符号 token
 └─ 查询侧额外处理：
      · 去掉 HMM 拼出的伪词（首/尾是虚词且不在词典：下会、被续）
      · 去掉停用词、重复词、单独的 "_"
      · 单个汉字不作为检索词（除非整个查询就是一个字）
      · 只保留「最大」的词：merge_audits 的 merge/audits 去掉；「真实性」拆出的「真实」去掉
```

设计理由：

- `_`、`id` 这类碎片在代码语料里到处都是，当检索词等于放噪声；
- 单字命中范围过大（「量子色动力学泡茶壶」靠「色」也能命中一堆文档）；
- 子串词（`merge` ⊂ `merge_audits`）会重复计数并放大噪声。

### 11.7 OOV 业务词拼回算法（`_salvage_oov`）

**问题**：jieba 不认识业务生造词，会拆成单字或并进别的词：

- 「续跑是怎么实现的」→ 只剩「实现」，语料里 50 多处「续跑」一条都搜不到；
- 「去重是怎么做的」→ `去 | 重是 | 怎么`；
- 「会话续跑」→ `会话续 | 跑`。

**做法**（查询侧，不改 jieba 词典，避免语料 BM25 分词口径漂移）：

```text
对查询里每一段连续中文（长度 2..40）：
  若这段里有被单独切出来的字：
    枚举 2..6 字的子串作为候选
    1) 候选自己用 jieba 精确模式切一遍：
       必须还剩「非虚词/非停用词的单字」，或含这段里被单独切出的字
       ——「干什么用」「下跳过」「是怎么」这类全由词典词/虚词组成的候选丢弃
    2) 候选必须至少出现在 1 个块里，且：
       被拆出的字里**至少有一个实字**，它在语料中的出现 ≥ 15% 落在该候选里（oov_ratio）
       更长的候选要保住 ≥ 70% 的出现（oov_extend）
       ——「闸」30 次里 25 次是「执行闸」→ 是词；
         「跳」40 次里 38 次是「跳过」→ 跳过是词；
         「过率」一次也没有 → 不是词
    3) 按「出现在多少个块里」从多到少挑；挑中一个就删除与它重叠的候选
  预算：每段最多 8 个被拆字、每次查询最多 8 次全库重数、总时间 0.15s
```

**领域词典（人工兜底，优先级最高）**

- 维护一份词表（一行一个词，`#` 注释）；
- 查询里出现该词 → 直接作为检索词（子串命中语料），不依赖 jieba；
- 若拼回的候选**包含**领域词（`话续跑` ⊃ `续跑`），丢弃该候选，避免拼过头；
- 不改 jieba 词典：只做查询侧子串兜底，语料 BM25 无需重建；
- 已知局限：2 字领域词按子串无条件命中，偶发跨词边界误触发（「不去重视」含「去重」），只降相关度不崩。

**「单独命中就算数」的词（strongTerms）**

- 领域词在语料里出现；
- 拼回的业务词出现在 ≤1.5% 的块里（本身就很具体）；
- 查询只问一个词、且这个词足够少见（`lone_max_df`）；若查询本身就是这个词（「占比」），常见与否都算；
- 这些词命中时，打分额外 +0.12，排序更靠前。

### 11.8 检索打分公式

```text
score = 0.5 × BM25_norm
      + 0.4 × vector_similarity
      + 0.3 × exact_hit
      + 0.06 × max(0, matched_terms - 2)
      + 0.12 × strong_term_hits
```

- `BM25_norm = raw / (raw + 10)`：按绝对强度饱和归一，不按本查询最高分归一（否则排第一的弱命中也会是 1.0）；
- `vector_similarity = 1 - cosine_distance`，裁剪到 [0,1]；
- 向量候选取 `top_k × 3`；
- 关键词命中但不在向量候选里的块，会按 id 取回向量补算真实相似度；取不到时退回词法判断并在 `vectorError` 说明。

### 11.9 相关度判定 `judge_candidate`（算不算数）

先过滤「算数的」，再取前 `top_k` 条（旧版先截 top_k 再过滤，强命中会被弱候选挤掉）。

| 情况 | 判定 | 原因 |
|---|---|---|
| 查询词原样出现在文本里 | ✅ | `exact` |
| 命中 1 个有辨识度的词（≥4 字符且非通用词） | ✅ | `specific-term` |
| 命中 strongTerm（领域词/少见业务词） | ✅ | 强证据 |
| 命中 ≥3 个不同的检索词 | ✅ | `many-terms` |
| 查询里 ≥2 个词，这块全部命中 | ✅ | `all-terms` |
| 查询里 ≥2 个少见词，这块全部命中 | ✅ | `rare-terms` |
| 只命中 2 个词（且都不具体、都不是 strongTerm） | 需向量 ≥ 0.55 | 只撞上两个通用动词不算 |
| 纯语义（一个词都没撞上） | 向量 ≥ 0.73 | 无关查询噪声顶在 0.70~0.72 |
| 纯语义且块有效长度 < 12 | ❌ | 纯标题/短注释的相似度虚高 |
| 纯语义且块较短（< 30） | 需 ≥ 0.75 | `vec_strong + short_extra` |
| 向量取不到 | 命中 ≥2 个词才算 | 并在响应里说明向量通道故障 |
| 查询只有通用词/疑问词 | ❌ 直接空 | 返回什么都像噪声 |

阈值常量（集中在一处，标定脚本与线上共用）：

```python
REL = {
  "vec_strong": 0.73,
  "min_vec_len": 12,
  "short_len": 30,
  "short_extra": 0.02,
  "lex_terms_free": 3,
  "lex_vec_min": 0.55,
  "oov_ratio": 0.15,
  "oov_extend": 0.7,
  "oov_max_df": 0.015,
  "lone_max_df": 0.015,
}
VEC_WEAK_MIN = 0.60   # 纯向量候选低于它直接不进候选集
```

### 11.10 通用词拦截

- 维护一份 `GENERIC_TERMS`（处理/信息/系统/说明/测试/data/code…）；
- 判断「有没有辨识度的词」：中文 ≥2 字且非通用词；ASCII ≥3 字符且非通用词；
- 查询里全是通用词/疑问词 → 直接返回空，并提示「换具体业务词、术语、功能名、报错文案、函数名」；
- 不按出现频率判断通用词：实测「处理」「信息」只出现在 1.5%~2.5% 的块里，和业务词差不多，频率判不出来。

### 11.11 空结果语义

`count=0` 时，`note` 必须说明是哪一种：

| 情况 | note |
|---|---|
| 查询词里没有可检索的词 | 提示换具体业务词；要逐字搜原文用 `mode=exact` 或 `/grep` |
| 有检索词但相关度不足 | 提示语料里可能确实没有；不要拿无关内容凑答案 |
| 语料为空 | 提示仓库可能没有中文内容或尚未完成首次摄取 |

### 11.12 增量摄取流程

```text
ingest(repo)
 ├─ 同仓库串行（锁）；已在跑 → busy
 ├─ commit = worktree HEAD
 ├─ prev = 状态文件基线；相同且非 force → unchanged
 ├─ 增量条件：prev 存在、非 force、prev 仍存在于仓库
 │    且 Chroma 块数 ≥ MySQL 行数的 50%（否则回退全量）
 ├─ 增量：
 │    changed/deleted = git diff --name-only --no-renames prev..HEAD
 │    删除已不存在文件的块（安全）
 │    对存活变更文件抽取 → new_ids
 │    待删 = 这些文件里本次不再产出的旧 id（不立即删）
 ├─ 全量：
 │    抽取全部文件
 │    孤儿 = 本次未产出、且文件读取成功的旧 id
 │    内容未变的块跳过重新向量化
 │    补齐旧块缺失的 kind 元数据（按 id 取，避免顺序错位）
 ├─ 先写新块（失败时旧块仍在）
 ├─ 再删待删块 / 孤儿块
 └─ 成功后推进基线；失败则基线不动，按 60s×2^n（上限 3600s）重试
```

关键设计：

- **先写后删**：旧实现「先删后写」，一旦 embedding 限流/网络失败，被改文件的块会整块消失且基线没前进，最近改过的文件会长期缺席；
- **读取失败的文件保护旧块**：「这次没读出来」不等于「这个文件已经没有中文内容」；
- **孤儿判定排除读取失败文件**：否则会误删并在基线推进后永远 `unchanged`，无法自愈；
- **Chroma 远小于 MySQL 回退全量**：防止「基线追平 HEAD、库里只剩几块、freshness 还显示不落后」；
- **基线只在成功后推进**：失败可重做。

### 11.13 一致性对账

`reconcile_mysql(repo)`：

- 取 MySQL 的 `chroma_id` 集合与 Chroma 的 id 集合；
- 删除「MySQL 有、Chroma 没有」的行（Chroma 是检索主库）；
- 若 MySQL 行数 ≥100 且 Chroma 块数 < MySQL 的 50%，判定集合被清空/损坏，**不删 MySQL**，记 WARNING 并提示重建；
- 摄取结束后自动执行一次，保证账实一致。

### 11.14 换向量模型 / 维度

1. 修改环境变量（模型、维度）；
2. 删除旧 GitNexus 索引目录（维度不一致时守护进程会拒绝启动并指出差异）；
3. 重启两个服务；
4. RAG 启动时核对每个集合元数据里的 `embedding_model / embedding_dims`：
   - 一致 → 不动；
   - 集合无记录（旧版本）→ 只补记，不动数据；
   - 不一致 → 删除该仓库集合与 MySQL 镜像、抹掉基线；守护进程下一轮自动触发全量重建。

> 即使维度不变只换模型也必须重建：新旧向量不能混用，否则会「悄悄搜出垃圾」。

### 11.15 检索服务 HTTP 接口（9998，可经 9999 代理）

| 接口 | 说明 |
|---|---|
| `GET /rag/health` | 健康：loading、各仓库是否就绪、模型/维度、密钥来源（不含值） |
| `GET /rag/repos` | 已配置仓库别名 |
| `GET /rag/state` | 每仓库基线、内存块数、摄取状态 |
| `GET /rag/stats` | 每仓库块数、文件数、kind 分布、高频词、指定词 df |
| `GET /rag/search` | 检索：`repo`、`q`、`top_k`（1..50）、`mode=hybrid\|exact`、`raw=1` |
| `POST /rag/ingest` | 摄取：`{repo}` 或 `{all:true}`，可带 `force` |

### 11.16 阈值标定

- 标定脚本复用线上 `judge_candidate`，在多个仓库的正/负样本上回放：
  - 负样本（无关查询、通用词查询）应 **0 条漏出**；
  - 正样本（业务问题）应 **全部有结果**；
- 对 `lex_vec_min` 等 5 个老阈值做网格搜索；新增的 OOV 参数不在网格里，调整后需重跑标定观察计数；
- `raw=1` 返回未过滤候选与真实分数，供标定与排障。

---

## 12. MCP 与 Skill 集成

### 12.1 两种集成方式

| 方式 | 适用 | 优点 | 限制 |
|---|---|---|---|
| **MCP（stdio）** | 支持 MCP 的 AI 客户端 | 工具式调用，模型自动选工具；无需记 HTTP 路径 | 只能走 GitNexus 图谱能力，拿不到 `/evidence` 的双路融合与 RAG |
| **HTTP API** | 任意脚本/Agent | 全量能力（双路证据、RAG、合并风险、审查复核） | 需要调用方自己编排请求与结果解读 |

推荐组合：**MCP 做代码结构快查，HTTP `/evidence` 做深度取证**。

### 12.2 MCP 启动器设计

MCP 客户端通常以 `command + args` 启动一个 stdio 子进程。启动器（`.cmd`）负责：

```text
set GITNEXUS_NO_UPDATE_NOTIFIER=1
set HF_HOME=<OFFLINE_HOME>\data\hf-cache
set GITNEXUS_LBUG_EXTENSION_INSTALL=load-only
set GITNEXUS_FTS_CJK_SEGMENTATION=none

call <DAEMON_HOME>\load-env.cmd   # 从共享密钥文件补齐 API key / URL / MODEL / DIMS
（真实环境变量优先，文件只补缺失项）

set GITNEXUS_DIR=<OFFLINE_HOME>\data
set TEMP/TMP=<OFFLINE_HOME>\tmp   # 不写系统盘
set PATH=<OFFLINE_HOME>\nodejs;%PATH%

[可选] set GITNEXUS_MCP_DEFAULT_REPO=<仓库路径>
<OFFLINE_HOME>\nodejs\node.exe <OFFLINE_HOME>\app\node_modules\gitnexus\dist\cli\index.js mcp
```

客户端配置（示意，路径替换为实际值）：

```json
{
  "mcp": {
    "servers": {
      "gitnexus": {
        "command": "cmd",
        "args": ["/c", "<OFFLINE_HOME>\\gitnexus-mcp.cmd"]
      }
    }
  }
}
```

设计要点：

- 密钥不写在启动器里，从共享密钥文件或真实环境变量读取；
- 缓存、临时目录、模型目录全部重定向到安装盘；
- 关闭联网更新检查，适配离线/受控网络；
- 默认仓库可用参数固定，也可由客户端工作目录自动匹配。

### 12.3 MCP 工具面

| 工具 | 能力 |
|---|---|
| `query` | 语义 + 图混合检索 |
| `context` | 符号全景（调用者/被调用/引用） |
| `impact` | 改动影响面 |
| `trace` | 两点调用链 |
| `detect_changes` | 按 git diff 看影响 |
| `list_repos` | 已索引仓库 |

另有独立 MCP **rea**（产物逆向，274 工具）与 **Ghidra 12.2** provider 已接入 ZCode：PE/.NET/JS/Electron/APK/固件等产物的静态清单与原生反编译伪代码；与 9999 的 `/artifact` `/binary` 端点共用同一后端。详见 §19 与 rea 自带的官方 SKILL（`rea/package/skills/reverse-engineer-anything/`）。

> MCP 返回纯文本，不渲染图谱，适合在终端/IDE 内快速问答。

### 12.4 Skill（SOP）集成

Skill 是一份写给 AI 客户端的**操作手册**，把「什么时候必须查、怎么查、怎么引用、怎么处理错误」固化下来。

核心内容：

1. **触发范围**：问题涉及已索引项目/分支、路径、或业务概念（自进化/运维台/根因 agent/翻译 skill 等）时，必须走证据服务；
2. **首选入口**：从 `GET /evidence` 开始，不要只调 `/query` 或只调 `/rag/search`（只走一路就是丢证据）；
3. **查询词改写**：run id / 单据号不是检索键，改写成业务概念词；中英文各查一次；空结果最多换 3 次词；
4. **先看 `rag.status` 再解读 `docs`**：`loading/unreachable/error` 时 `docs` 为空不代表没有；
5. **引用规范**：每条结论写「分支 + 项目内相对路径:行号」；多行写起止；不给机器绝对路径；
6. **标记处理**：`lineUnverified` 引用前必须打开文件确认；`lineAmbiguous` 需人工判断；
7. **只读禁令**：不修改/提交/切换/推送/清理任何分支；不调用写接口；不重建索引；
8. **触发词规则**：只有用户本轮明确说「多子智能体」才 fan-out 多智能体评审；否则单线程标准流程；
9. **回答形态**：默认深度版；用户本轮说「大白话」时用通俗版，但位置信息不能省；
10. **图片流程**：先转文字，**必须继续检索**（堆栈→`/runtime`，业务描述→`/evidence` 或 `mode=exact`）。

### 12.5 给 harness 的最小接入清单

1. 部署 9999 + 9998，确认 `/status` 全部 `needsSync=false`；
2. 在客户端配置 MCP 启动器（可选）；
3. 把 Skill 放入客户端的 skills 目录（或把 SOP 写进系统提示）；
4. 给调用方约定：`branch` 必填、先看状态码、结论带位置；
5. 用只读回归脚本验证端点与行号。

---

## 13. 使用场景与能力矩阵

| 场景 | 推荐入口 | 能回答什么 | 精度保障 |
|---|---|---|---|
| 「这个功能在哪实现」 | `/evidence` | 符号 + 源码 + 调用链 + 中文注释 | 行号核对 + 双路互补 |
| 「这个报错文案从哪来」 | `/grep` | 逐字命中的文件:行号:内容 | `git grep -F` 精确匹配 |
| 「这段堆栈是哪个函数」 | `/runtime` | 每帧的精确函数 + 近期提交 | 磁盘源码定位，不依赖索引 |
| 「改这个函数会影响谁」 | `/context` / `/impact` | 直接调用方、被调方、变更影响面 | 索引边 + 源码行号补全 |
| 「这次改动有没有漏改」 | `/review` + `/coupling` | 变更行命中的符号、历史上总一起改的文件 | findings 行号硬校验 |
| 「两个分支合并会不会撞」 | `/merge-risk` | 改动交集、行区间、真实冲突、冲突块、冲突符号调用方 | `merge-tree` 权威判定 + 双基准 |
| 「有没有越界依赖」 | `/layering` / `/private-leak` | 分层违规、私有符号跨文件调用 | Cypher 查 IMPORTS/CALLS 边 |
| 「中文文档里怎么说的」 | `/rag/search` | 注释/docstring/Markdown/PDF/DOCX | 相关度规则 + 标定 |
| 「业务生词搜不到」 | `/rag/search` + 领域词典 | 续跑/执行闸/去重等 | OOV 拼词 + 领域词兜底 |
| 「截图里这个报错是什么」 | 视觉转文字 → `/runtime` 或 `/evidence` | 定位到函数/文件 | 转文字后必须继续检索 |
| 「整体架构/历史耦合」 | `/coupling` / `/hotspots` | 共改文件、热点、作者 | git 历史统计（只给疑似） |
| 「这个 exe/dll/APK/安装包里有什么」 | `/artifact` | 逐文件 sha256 清单、格式识别、嵌套结构 | 内容寻址 + evidenceId |
| 「这个二进制的函数反编译出来是什么」 | `/binary`（Ghidra） | 段表、函数清单、伪代码、xref | Ghidra 12.2 权威分析（Windows 只读 P0） |
| 「发布产物与源码是否一致」 | `/artifact` + `/evidence` 联查 | 产物 sha256 对照源码 commit | 双证据链 |

**精度设计的三道防线：**

1. **来源分层**：代码结构 vs 中文知识 vs 精确文本，各走各的通道，不混为一谈；
2. **位置核对**：所有对外行号按磁盘源码校验，并如实标注不确定性；
3. **失败显式**：状态码与 `notes` 区分「没有」「加载中」「服务故障」，禁止把故障说成没有。

---

## 14. 可观测性与运维

### 14.1 `/status` 关键字段

| 区块 | 字段 | 用途 |
|---|---|---|
| `daemon` | uptime、轮询周期、roundRunning、lastRoundAt/Duration/Error、未捕获异常计数 | 判断服务是否健康、是否卡在某一轮 |
| `queue` | current、running、concurrency、pending | 是否在分析、并行度、是否积压 |
| `config` | embedding.model/dims、secrets 来源（env/file/missing，不含值） | 核对实际生效的模型与密钥来源 |
| `branches[]` | branch/name/mode/worktree/storage、remoteCommit、worktreeHead、indexedCommit、needsSync、analyzing、syncing、queued、lastResult、lastError、failCount、retryAt、ragIngest | 逐分支诊断「为什么没更新」 |
| `rag` | status（ok/loading/unreachable）、repos[]（chunks、baseline、head、stale、ingest.status/nextRetryAt/result） | 判断中文语料是否跟上分支 |

### 14.2 判定「索引是否最新」的正确姿势

```text
remoteCommit == worktreeHead == indexedCommit   且 needsSync=false
```

- `indexedCommit` 取自索引目录元数据的 `lastCommit`，不是工作区 HEAD；
- RAG 是否跟上：看 `rag.repos[].stale` 与 `baseline/head`，不要看 `ragIngest`（它只表示请求是否被接收）。

### 14.3 日志

| 日志 | 位置 | 内容 | 轮转 |
|---|---|---|---|
| daemon.log | `<DAEMON_HOME>/logs` | 轮询、同步、队列、异常 | 2 MiB 轮转保留 1 份 |
| analyze-*.log | 同上 | 每次 analyze 的完整输出 | 保留 14 天 |
| RAG 日志 | 检索服务目录 | 加载、摄取、对账、错误 | 由运行方式决定 |

### 14.4 自愈能力

| 故障 | 自愈机制 |
|---|---|
| 对端 RAG 未启动 | 每轮补发触发；启动后自动追平 |
| RAG 基线落后 | 每轮检测 `stale` 并补发（30 秒内不重复） |
| 摄取失败 | 指数退避自动重试（上限 1 小时） |
| 索引 analyze 失败 | 指数退避自动重试（上限 1 小时） |
| 进程崩溃 | 任务计划程序自动重启（3 次，间隔 1 分钟） |
| 未捕获异常 | 记日志不退出，计数暴露在 `/status` |

### 14.5 日常运维清单

```text
每日：GET /status 看 needsSync / stale / lastError
每周：GET /rag/stats 看块数与 kind 分布是否异常
改配置后：重启两个服务；核对 config.embedding 与 config.secrets
换 key：只改共享密钥文件 → 重启两个服务 → 看 secrets 来源
换模型：改模型/维度 → 删旧索引目录 → 重启 → 等全量重建
怀疑不一致：只读对账脚本（Chroma vs MySQL）与检索质量抽样
```

---

## 15. 安全设计

### 15.1 只读保证

- git 命令白名单：`fetch / rev-parse / status / merge-base / merge --ff-only / checkout --detach / log / diff / ls-files / grep`；
- **永不** `push`、`reset --hard`、`checkout -f`、`clean`、删分支；
- 已跟踪文件有改动 → 跳过该分支，保护 WIP；
- `analyze --index-only` 不往源码工作区写文件；
- 索引写在独立 storage 目录；
- git 一律用**绝对路径**调用，且设置 `GIT_TERMINAL_PROMPT=0` 禁止凭证交互。

### 15.2 网络边界

- 只允许绑定 `127.0.0.1 / localhost / ::1`；配置成其他地址直接拒绝启动；
- 所有请求先做回环校验：
  - `Host` 非回环（DNS 重绑定）→ 403；
  - `Origin` 非回环 → 403；
  - `Sec-Fetch-Site: cross-site` → 403（同站不同端口的本机页面放行）；
- **写接口**（`/sync`、`/reindex`、`/profile`、`/glossary`、`/layering/reload`、`/rag/ingest`）额外做浏览器判定：只要带 `Origin` 或任一 `Sec-Fetch-*` 头（site/mode/dest/user）就拒绝——即使是本机 localhost 页面也拒绝，防止任意网页盲打触发全库重嵌入；9999 与 9998 使用同一份判定；
- 请求体上限 5 MB；控制字符与 `-` 开头的参数被拒绝，避免命令注入。

### 15.3 密钥与配置

- 配置文件只写 `${VAR}` / `${VAR:-默认值}` 占位符；
- 真实值来源优先级：**真实环境变量 > 独立密钥文件**；
- 密钥文件权限收紧到当前用户 / SYSTEM / Administrators；
- 缺变量时启动失败，错误信息一次性列出缺失项（写日志，因为计划任务看不到 stderr）；
- `/status` 与 `/rag/health` 只报告来源（env/file/config/missing），**从不返回值**；
- 日志与响应中不出现密钥。

### 15.4 唯一会执行代码的端点

`/profile` 默认关闭；开启后也只允许：

1. 使用配置中指定的解释器绝对路径；
2. 执行 worktree 内**已存在**的脚本文件（解析符号链接后仍在 worktree 内）；
3. 不接受 `-c / -e / -m` 等内联代码参数；
4. 子进程 cwd 在服务自己的 job 目录，不在任何 worktree 内；
5. 设置 `PYTHONDONTWRITEBYTECODE=1`，不产生 `__pycache__`；
6. 异步执行，不阻塞服务。

---

## 16. 性能与容量

### 16.1 实测规模（示例部署）

| 指标 | 值 |
|---|---|
| 分支数 | 示例部署为 7 个分支（2 个项目，5+2） |
| 中文块总数 | 约 17 万（169,948，7 仓库实计） |
| 单仓库块数 | 1,823 ~ 39,482 |
| 单分支索引目录 | 67 MB ~ 681 MB |
| Chroma 数据目录 | 约 1.4 GB |
| GitNexus 节点规模 | 单仓库 2 千 ~ 数万节点（视代码量） |

### 16.2 响应时间（本机实测）

| 端点 | 典型耗时 | 说明 |
|---|---|---|
| `/status` | 1~2 ms；重请求并发时最慢约 184 ms | 缓存 + 异步，不被长请求阻塞 |
| `/grep` | 数百 ms | 取决于仓库大小 |
| `/impact` | 0.4~3.2 s | 取决于 diff 文件数 |
| `/review` | 0.7~1 s | 同上 |
| `/evidence` | 5~30 s | 双路 + 下钻；索引重建时更慢 |
| `/layering` | 约 10 s | Cypher 查询较重；并发时可能拖慢 `/status` |
| `/rag/search` | 数十 ms ~ 数秒 | 取决于语料规模；全量重建时明显变慢 |

### 16.3 并发与资源控制

| 控制 | 值 | 目的 |
|---|---|---|
| 分析队列 | `analyzeConcurrency`（默认 1，可配 1..6；并行有 CLI 共享资源冻结实证） | 避免多 analyze 抢磁盘/CPU |
| GitNexus 子进程 | 信号量 2 | 每个进程打开几百 MB 索引，限制并发保护内存 |
| RAG 向量化 | 信号量 2 个仓库 | 避免触发 embedding 限流 |
| 事件循环让出 | `/impact` 每 20 个文件 | 长扫描期间 `/status` 仍可响应 |
| 请求超时 | GitNexus 60 s；RAG 代理 120 s；RAG 检索 20 s | 防止连接无限挂起 |

---

## 17. 已知限制

1. **索引只含已推送到远端的提交**：本地未提交/未推送的改动查不到；索引工作区必须保持干净。
2. **中文检索只覆盖含中文的内容**：纯英文文档/注释不进 RAG，走 GitNexus。
3. **xlsx/pptx/图片不入库**：RAG 不做 OCR、不解析表格与演示文稿。
4. **行号的边界**：Python 起止行可靠；JS/TS 起始行可靠，结束行按语句判断，正则字面量里带引号、嵌套模板串等极少见写法可能有出入；`.vue` 只认 `<script>`。
5. **动态派发不可见**：经 Temporal / DI / 消息队列等框架的调用方不会出现在静态 `CALLS` 边里，需看 `processes` 或运行时日志。
6. **`/layering` 较慢**：单次约 10 秒；并发时可能使 `/status` 超过 300 ms 性能阈值。
7. **RAG 全量重建慢**：约 12 万块全量重建需数分钟，期间检索变慢；只应由维护者操作。
8. **分层规则与术语表是全局配置**，不分分支；分层只能表达目录前缀，不能做单文件白名单。
9. **`/merge-risk` 的 `merge-tree` 会写少量不可达松散对象**（可 gc）；不影响分支与工作区。
10. **RAG 摄取重试计划只在内存**：服务重启后从基线重新判断，不会丢数据。

---

## 18. 测试体系与质量证据

### 18.1 测试分层

| 层 | 工具 | 覆盖 |
|---|---|---|
| 单元/集成（JS） | `node:test` | 配置校验、同步判定、HTTP 路由、代理、行号扫描、证据合并、合并风险、私有符号、RAG 状态 |
| 单元（Python） | `unittest` | 抽取、分块、分词、OOV、相关度判定、摄取、对账、环境变量 |
| 端到端（只读） | 自定义脚本 | 对运行中的 9999 做端点、状态码、行号、并发、RAG 质量回归 |
| 行号核对 | 自定义脚本 | 起始行/结束行与磁盘源码逐一比对 |
| AST 基准 | Python `ast` | 全量 `def/class` 起止行与装饰器行 |
| 冷扫描样例 | 自定义脚本 | 箭头函数、链式调用、`.vue`、多行模板串等 |
| 密钥扫描 | 自定义脚本 | 配置、启动脚本、备份、日志、MCP 配置中不得有明文密钥 |
| 启动器检查 | 自定义脚本 | 密钥注入逻辑 + 一次真实 MCP 握手 |

### 18.2 最近一次本机自检结果

| 项 | 结果 |
|---|---|
| JS 单元 + 集成 | **216 / 216 通过**（含产物侧、卡死监控、并发队列新测试） |
| Python 单元 | **77 / 77 通过** |
| 端到端只读回归 | 99 项 **99 / 99 通过**（含产物侧新端点检查；历史 `493 ms` 项已随监控修复消除） |
| 密钥扫描 | 通过（0 处明文） |
| Chroma / MySQL 账实 | 一致（169,948 块，7 仓库） |

> 端到端脚本只读：不触发 sync/reindex/ingest；`/profile` 只发送必然被拒绝的请求。

### 18.3 质量证据的价值

- 行号核对把「AI 编行号」变成「服务给的行号可被人工复核」；
- 相关度标定把「感觉搜得准」变成「负样本 0 漏出、正样本 0 缺失」；
- 账实一致把「向量库和镜像各说各话」变成「可对账」；
- 密钥扫描把「配置里别有明文」变成「每次改动可验证」。

---

## 19. 产物侧证据（rea + Ghidra）

### 19.1 定位：补上「源码之外」的证据盲区

9999 原有两条证据链（GitNexus 源码图谱 + RAG 中文语料）只能覆盖**源码**。发布出去的 dist/min.js、
编译产物 exe/dll、安装包、第三方二进制在 9999 里是盲区。rea（Reverse Engineer Anything，MIT，
npm `rea-agents` 7.0.0）+ **Ghidra 12.2** provider 补上这一段，并自带 `evidenceId` 证据体系，
可与 9999 的「分支 + 路径:行号」拼成完整证据链。

### 19.2 两个端点与一条证据链

| 端点 | 用途 | 实测耗时 |
|---|---|---|
| `GET /artifact?branch=&path=` | 静态清单：逐文件 sha256/大小/类型/嵌套结构 + `evidenceId` | ~2–3 秒 |
| `POST /binary {branch,path,action,procedure?}` | Ghidra 深度分析：`overview`（段表/函数数）/ `procedures`（函数清单）/ `decompile`（伪代码）/ `xrefs` | ~20 秒/次（Ghidra 启动占大头），缓存 10 分钟 |

一条完整证据链示例：

```text
源码   feature/xxx 的 app/x.py:123           ← 9999 /evidence（provenance.indexedCommit 可溯）
产物   dist/assets/index-XknBBQd5.js         ← /artifact（sha256 7ac1d6c…，evidenceId ev_4e64…）
二进制 esbuild.exe 的 FUN_140001000 伪代码    ← /binary decompile（evidenceId ev_7d55…）
```

### 19.3 安全边界

- 路径白名单：只允许分析**分支工作区**与 `rea.artifactRoots`（如 `D:/rea-samples`）内的路径；
  `realpath` 后比对前缀，`..` 与符号链接逃逸无效；`.git` 一律拒绝；白名单外 404；
- 只读：`inspect`/`analyze`/`decompile`/`list-procedures` 不修改目标文件；
- provider 状态可见：`GET /status.providers.rea` 报告 rea/Ghidra 是否就绪与缺失项（只做文件检查，不启进程）。

### 19.4 关键实现事实

- rea 以 npm tgz 形式**自带完整 node_modules**（含 win32-x64 原生模块），解压即用，无需 npm install；
- rea 官方要求 Node ≥24.22.1，本机 24.21.0——已将包内 `engines.node` 改为 `>=24.21.0`（原件备份
  `package.json.orig`），实测 MCP、静态解析、Ghidra 分析全部正常；
- **Ghidra 12.2 要求 JDK 25**（`application.java.min=25`），JDK 21 不够——已随包部署
  `D:/tools/jdk-25`（Temurin 25.0.5.1+2），启动器显式注入 `JAVA_HOME`；
- Windows 上 Ghidra 支持是 rea 的**实验性只读 P0**：PE/DOS/raw 可反汇编+伪代码；改名/注释等编辑
  不落盘；ELF/Mach-O 深度反编译仍受限（静态解析可用）；
- `rea doctor` 全链自检：ghidra 配置/平台/架构/安装/版本/headless/native_decompiler/java
  **9 项全 healthy**。

### 19.5 已知限制

- 深度反编译仅覆盖 PE/DOS/raw（Windows P0）；ELF/Mach-O 只能静态清单；
- 依赖外部工具的通道需另装：JADX+JDK（Android 反编译）、apktool、tshark（pcap）、Frida、WABT（WASM）、YARA；
- `recover_javascript_sources` 仅 Linux（Wakaru）；Windows 查 SourceMap 用 `grep sourceMappingURL` + 查 `.map`；
- 大 bundle 分析慢：`analyze_javascript_application` 对 >1MB bundle 建议 `structure-only` + 长 deadline。

---

## 20. 卡死检测与自动恢复

### 20.1 问题背景

2026-12-09 至 12-10 期间实测发现 GitNexus CLI 存在三类冻结形态，每次都导致 analyze 挂住直到
1 小时总超时，阻塞整个分析队列：

| 冻结形态 | 实测证据 |
|---|---|
| embedding 阶段启动冻结 | translation-merge 全量构建 7/7 冻结；冻结时进程 CPU 零活动、**零网络连接**（未发出第一个请求） |
| FTS 构建死锁 | 个别仓库全量构建时触发（换 `--skip-fts` 可绕） |
| 解析缓存回放冻结 | ops-console 增量 27 文件冻结 40+ 分钟；`--no-parse-cache` 一次通过 |

### 20.2 双信号卡死检测（`analyzeStallSeconds`，默认 300s，0 = 关闭）

只看「日志不动了」会误杀——embedding 阶段合法地**安静十几分钟**（不写日志但在算）。因此判定
「真卡死」需要**两个信号同时成立**：

1. analyze 日志大小持续 `stallSeconds` 无增长；
2. 子进程累计 CPU 时间同样无增长（每 30 秒采样一次，差值 ≥0.1s 视为活跃——排除「安静但在算」）。

CPU 采样失败或从未成功时退化为只看日志前不判定（宁可慢点杀，不误杀正常构建）。

### 20.3 触发后的自动恢复

- 杀整棵进程树（含 embedding worker）；
- `lastResult.status = "stalled"`，计入失败退避（1→2→4→…→60 分钟）；
- 下次重试自动进行，直至成功；全过程在 `/status.branches[].lastResult` 可见。

### 20.4 并发与共享资源

analyze 队列支持并行（`analyzeConcurrency` 1..6），但**本机实测多个 CLI 并发会在共享资源上
互相冻结**（双实例同时冻结实证），生产建议保持 1。卡死监控对串行/并行同样生效。

---

## 21. 多智能体编排与实时观测集成

为了获得「主/子智能体层级协作 + 实时工作进度」的完整体验，本机集成了四件套
（全部可离线运行，均落 D 盘）：

| 件 | 角色 | 接入方式 | 状态 |
|---|---|---|---|
| **OMZ v1.8.1**（Oh My ZCode） | 多智能体编排插件：9 个 omz-* 子代理、`/ulw` `/team` `/hyperplan` 命令、4 个技能（ulw-plan/execute/research/review-work） | ZCode 原生插件（`.zcode-plugin/plugin.json`），装在插件缓存 `omz-local/omz/1.8.1` | ✅ 已启用（重启 ZCode 生效） |
| **AgentDeck v0.11.2** | 贴边浮窗统一控制台：主/子 Agent 状态、任务、审批、额度面板；**原生读取 ZCode 会话存储**（含历史） | 独立桌面程序 `D:/tools/AgentDeck/agentdeck.exe`（MSI 解包到 D 盘） | ✅ 运行中 |
| **CCAM v2.5.1** | Web 仪表盘：父子智能体树、工具流图、token 用量与成本、Kanban、WebSocket 实时 | 桌面版（Electron）端口 4820 + hooks 采集接线 | ✅ 运行中并已捕获实时事件 |
| **agents-observe v0.9.12** | 实时事件流面板 + 时间旅行调试（standalone 模式，端口 4981） | 独立 Node 服务 + hooks | ✅ 运行中 |

### 21.1 ZCode hooks 双层接线

`config.json` 的 `hooks.events` 同时挂了两层（互不冲突，hooks 数组顺序追加）：

| 层 | 钩子 | 作用 |
|---|---|---|
| 路由提醒层 | `UserPromptSubmit` + `SessionStart` → `route-reminder.mjs` | 每条消息/每次会话启动自动注入**工具强制路由提醒**（约 1.1KB），换模型/换窗口后 AI 每轮都能看到 |
| CCAM 采集层 | 5 类事件 → `ccam-hook.cmd` → `hook-handler.js` | 把会话生命周期与工具事件实时 POST 给 CCAM（fire-and-forget，失败静默） |

> 路由提醒层是「个性化不忘用」的关键：无论模型强弱、窗口新旧，每轮对话都会被提醒上表工具。

### 21.2 CCAM hooks 覆盖

| ZCode 事件 | CCAM 采集类型 |
|---|---|
| SessionStart | session_start |
| UserPromptSubmit | user_prompt_submit |
| PreToolUse | pre_tool_use |
| PostToolUse | post_tool_use |
| Stop | stop |

SubagentStop / Notification / SessionEnd 三类 ZCode 不支持（部分覆盖；会话生命周期+工具流完整）。

### 21.3 各面板入口

| 面板 | 地址 / 启动 |
|---|---|
| agents-observe | http://localhost:4981 |
| CCAM 桌面版 | `D:/tools/CCAM/ClaudeCodeMonitor-2.5.1-x64-portable.exe`（或访问 http://localhost:4820） |
| AgentDeck | `D:/tools/AgentDeck/agentdeck.exe` |

---

## 22. 附录

### 附录 A：路径与占位符约定

| 占位符 | 含义 |
|---|---|
| `<DAEMON_HOME>` | 守护进程安装目录（含 `daemon.js`、`lib/`、`logs/`、`run/`） |
| `<OFFLINE_HOME>` | GitNexus 离线包目录（自带 Node、CLI、模型缓存） |
| `<INDEX_ROOT>` | 索引存储根目录（每分支一个子目录） |
| `<WORKTREE_A/B/...>` | 各分支专用索引工作区 |
| `<ALIAS_A/B/...>` | 索引别名（也是 RAG 的 repo 名） |
| `<PYTHON_ENV>` | Python 虚拟环境目录（含 `python` 可执行文件） |
| `<SECRETS_FILE>` | 密钥文件（每行 `KEY=VALUE`，`#` 注释） |
| `<EMBEDDING_BASE_URL>` | OpenAI 兼容的向量服务基址 |
| `<MYSQL_HOST/PORT/DB>` | 关系库连接信息（默认库名 `gitnexus_rag`） |

### 附录 B：环境变量清单

| 变量 | 用途 | 必填 |
|---|---|---|
| `GITNEXUS_EMBEDDING_URL` | 向量服务基址 | ✅ |
| `GITNEXUS_EMBEDDING_MODEL` | 向量模型名 | ✅ |
| `GITNEXUS_EMBEDDING_API_KEY` | 向量服务密钥 | ✅ |
| `GITNEXUS_EMBEDDING_DIMS` | 向量维度（必须与索引一致） | ✅ |
| `GITNEXUS_FTS_CJK_SEGMENTATION` | 必须为 `none`（避免 FTS 构建死锁） | ✅ |
| `GITNEXUS_EMBEDDING_BATCH_SIZE` | 索引侧批量 | 可选 |
| `GITNEXUS_EMBEDDING_MIN_INTERVAL_MS` | 索引侧最小间隔 | 可选 |
| `RAG_MYSQL_USER` / `RAG_MYSQL_PASSWORD` | MySQL 账号 | ✅（RAG） |
| `GITNEXUS_SECRETS_FILE` | 指定另一份密钥文件 | 可选 |

### 附录 C：端点速查

```text
GET  /status
POST /sync
GET  /evidence?branch=&q=
GET  /context?branch=&name=[&file=]
GET  /query?branch=&q=
GET  /grep?branch=&q=[&path=][&max_lines=][&all=1]
POST /runtime            {branch, log}
GET  /impact?branch=&base=&offset=&limit=
GET  /coupling?branch=&file=&limit=
GET  /layering?branch=
POST /layering/reload
GET  /merge-risk?branch=&branch2=
GET  /private-leak?branch=
GET  /hotspots?branch=
POST /review             {branch, base?}
POST /review/validate    {branch, base?, head, findings[]}
POST /reindex            {branch?}
GET  /glossary?q=
POST /glossary           {term, aliases, anchors[]}
POST /profile            （默认关闭）
GET  /artifact?branch=&path=          （产物静态清单，白名单内）
POST /binary             {branch, path, action: overview|procedures|decompile|xrefs, procedure?}
GET  /rag/search?repo=&q=&top_k=&mode=hybrid|exact&raw=1
GET  /rag/state | /rag/health | /rag/stats
POST /rag/ingest         {repo} | {all:true} | +force
```

### 附录 D：术语表

| 术语 | 含义 |
|---|---|
| 索引工作区（worktree） | 专用于建索引的分支工作目录，不用于开发 |
| 索引别名（name） | GitNexus 的 `-r` 仓库名，也是 RAG 的 repo 名 |
| 基线（baseline） | RAG 已摄取到的提交 |
| 快照（snapshot） | 服务启动时从磁盘预读的索引提交与 HEAD |
| 冲突块（conflictBlock） | 模拟三方合并产出的带 `<<<<<<<` 标记的文本 |
| 双基准 | merge-base 与 `origin/dev` 两个比较基准 |
| strongTerm | 「单独命中就算数」的具体业务词 |
| OOV | 分词器不认识的词（out-of-vocabulary） |

---

**文档结束。**

---

## 23. 部署网络环境对照（发给谁 vs 自己下）

> 本系统按两种网络环境设计。接收方如果有**正常互联网**，绝大多数依赖可以自行下载；
> 只有少数包需要从维护者处获取。

### 23.1 「需要发给别人」vs「别人自己下载」对照表

| 组件 | 获取方式 | 是否需要发 | 原因 |
|---|---|---|---|
| **核心源码**（`daemon.js` / `lib/` / `rag/`） | `完整版.zip` 里的 `02-服务代码/` | ✅ **必发** | 这是你自己写的服务代码，公网没有 |
| **配置模板**（`03-配置模板/`） | `完整版.zip` 里 | ✅ **必发** | 结构和字段说明是你定制的 |
| **本文档 + DEPLOY.md** | `完整版.zip` 里的 `04-文档/` | ✅ **必发** | 部署步骤和排障指南 |
| **rea npm 包**（`rea-agents-7.0.0.tgz`） | npm 公网可得则不发；不可得时发 tgz（自带完整 node_modules，解压即用、离线可用） | ⚠️ 视情况 | 名称以实际发布为准 |
| **Ghidra 12.2** | GitHub Releases | ⬜ 可不发 | 接收方可从 GitHub 下载 |
| **AgentDeck** | GitHub Releases | ⬜ 可不发 | 同上 |
| **CCAM 桌面版** | GitHub Releases | ⬜ 可不发 | 同上 |
| **OMZ 插件** | GitHub（`djt889/OhMyZcode`） | ⬜ 可不发 | 接收方可从 GitHub / 本地市场安装 |
| **agents-observe** | GitHub（`simple10/agents-observe`） | ⬜ 可不发 | 同上；需 npm install 构建 |
| **JDK 25** | Adoptium / Temurin | ⬜ 可不发 | 接收方可从 adoptium.net 下载 |
| Node.js 24+ | nodejs.org | ⬜ 可不发 | 守护进程与 rea 都需要 24+（rea 官方要求 ≥24.22.1） |
| Python 3.13 | python.org | ⬜ 可不发 | 同上 |
| MySQL 8.x | mysql.com | ⬜ 可不发 | 同上 |
| GitNexus CLI 1.6.12 | 来源取决于获取渠道（见 23.2） | ⚠️ 视情况 | 如果公网 npm 有则不发；如果是内部构建版则必须发 |
| **密钥文件** | 永远不发 | ❌ | 接收方自己生成 |
| 索引数据 / 日志 | 永远不发 | ❌ | 运行时生成 |

### 23.2 GitNexus CLI 的获取

GitNexus CLI 是本系统的核心依赖。获取方式取决于它的分发渠道：

| 情况 | 做法 |
|---|---|
| 公网 npm 有（如 `npm install -g gitnexus`） | 接收方自行安装，不需要你发 |
| 仅内部 / 定制版本 | 需要把定制版 GitNexus 的离线包（Node 运行时 + CLI + 模型缓存，整体目录）一起发给接收方；公网 npm 版无需此步（本仓库安装器自动安装） |

> 判断方法：在有网的机器上 `npm view gitnexus` —— 有返回就说明公网可得。

### 23.3 接收方部署的精简清单（正常网络环境）

```text
接收方需要你发：
  1. 完整版.zip（核心源码 + 配置模板 + 文档）
  2. GitNexus 离线包（如果公网 npm 没有）
  3. 你的 embedding API key 和 URL（或告诉接收方用哪个服务商）

接收方自己下载（有网就行）：
  Node.js 24+  ←  nodejs.org
  Python 3.13  ←  python.org
  Git          ←  git-scm.com
  MySQL 8.x    ←  mysql.com
  Ghidra 12.2  ←  github.com/NationalSecurityAgency/ghidra/releases
  AgentDeck    ←  github.com（AgentDeck releases）
  CCAM         ←  github.com（Claude-Code-Agent-Monitor releases）
  OMZ 插件     ←  github.com（djt889/OhMyZcode）
  agents-observe ← github.com（simple10/agents-observe）
  rea          ←  npm install rea-agents（自带全部依赖）

pip 安装（Python 依赖）：
  pip install jieba rank-bm25 chromadb pymysql pypdf python-docx numpy
```

### 23.4 密钥与模型

- Embedding API key：接收方用哪家向量服务就配哪家（不限于 GLM）；
- MySQL 密码：接收方自己设；
- 本系统设计上**不绑定任何特定模型或服务商**——只要满足 OpenAI 兼容 `/embeddings` 协议 + 返回向量维度一致即可。

### 23.5 最简验证（接收方部署完成后）

```bash
# 1) 状态
curl http://127.0.0.1:9999/status

# 2) 证据查询
curl -G --data-urlencode "branch=<分支名>" \
     --data-urlencode "q=<业务关键词>" \
     http://127.0.0.1:9999/evidence

# 3) 中文检索
curl -G --data-urlencode "repo=<别名>" \
     --data-urlencode "q=<中文关键词>" \
     http://127.0.0.1:9999/rag/search

# 4) 产物分析（可选）
curl -G --data-urlencode "branch=<分支名>" \
     --data-urlencode "path=<产物路径>" \
     http://127.0.0.1:9999/artifact
```

全部返回 200 且内容符合预期 = 部署成功。
