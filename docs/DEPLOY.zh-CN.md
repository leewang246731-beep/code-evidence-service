# 部署与运维手册（完整版）

> 配套文档：`多分支代码证据服务-架构与设计说明.md`
> 目标：在一台 Windows 机器上从零部署「9999 守护进程 + 9998 检索服务 + MCP + Skill」，并验证可用。

---

## 0. 先决条件

| 项 | 要求 | 说明 |
|---|---|---|
| 操作系统 | Windows 10/11 或 Windows Server | 任务计划程序、`cmd` 启动器 |
| Node.js | 24.x | 建议使用 GitNexus 离线包自带的 Node，避免 PATH 漂移 |
| GitNexus | CLI 1.6.12（开源版经公网 npm 安装：npm install -g gitnexus@1.6.12；离线包仅内网定制场景使用） | 包含 `node.exe`、`dist/cli/index.js`、模型缓存目录 |
| Python | 3.13.x 虚拟环境 | 安装 `jieba rank-bm25 chromadb pymysql pypdf python-docx numpy` |
| MySQL | 8.4.x（可选，仅 RAG 镜像/审计；缺省降级运行） | 库名 `gitnexus_rag`（服务会自动建表） |
| Git | 系统安装版 | 守护进程用绝对路径调用 |
| Embedding 服务 | OpenAI 兼容 `/embeddings` | 模型与维度需与配置一致（示例 1024 维） |
| 分支工作区 | 每个分支一个**专用** worktree | 不要用开发者日常编辑目录 |
| （可选）rea + Ghidra 12.2 + JDK 25 | 仅 `§8a` 产物侧证据需要 | rea 为 npm 自包含包（`npm pack` 拿 tgz，Node 同上）；Ghidra 从 ghidra-sre.org 下载发行 zip；Ghidra 12.x 要求 JDK 25+（Adoptium/Temurin 可下），装好后把目录填进 `branches.json` 的 `rea` 块。不装也能用 `/evidence` 全部源码侧能力 |

> RAG 服务不依赖 Web 框架；MySQL 只是镜像与审计，不可用时检索仍可工作（会降级）。

---

## 1. 目录规划

```text
<DAEMON_HOME>\                 # 证据服务安装目录
├── daemon.js
├── lib\                       # 25 个 JS 模块
├── rag\
│   ├── rag_server.py
│   ├── py_extract.py
│   ├── envfill.py
│   ├── calibrate_relevance.py
│   ├── check_consistency.py
│   ├── domain_words.txt
│   ├── rag_config.json        # 由模板复制而来
│   ├── rag-server.cmd         # 由模板复制而来
│   ├── rag_state.json         # 运行时生成
│   └── chroma-data\           # 运行时生成（向量库）
├── branches.json              # 由模板复制而来
├── secrets.env                # 由模板复制而来（权限收紧）
├── layers.json                # 由模板复制而来
├── glossary.json              # 空表即可
├── load-env.cmd
├── secrets-dump.js
├── logs\                      # 运行时生成
└── run\                       # 运行时生成（PID）

<INDEX_ROOT>\<SLOT_A>\         # 每分支独立索引存储
<WORKTREE_A>\                  # 每分支专用索引工作区
```

---

## 2. 配置文件

### 2.1 复制模板

```cmd
copy config\branches.example.json   <DAEMON_HOME>\branches.json
copy config\rag_config.example.json <DAEMON_HOME>\rag\rag_config.json
copy config\layers.example.json     <DAEMON_HOME>\layers.json
copy config\rag-server.example.cmd  <DAEMON_HOME>\rag\rag-server.cmd
copy config\secrets.env.example     <DAEMON_HOME>\secrets.env
```

### 2.2 替换占位符

`branches.json`：

| 占位符 | 含义 | 注意 |
|---|---|---|
| `${GITNEXUS_NODE_EXE}` | Node 可执行文件绝对路径 | 必须存在 |
| `${GITNEXUS_CLI_JS}` | GitNexus CLI 入口绝对路径 | 必须存在 |
| `${GITNEXUS_OFFLINE_HOME}` | 离线包根目录 | 用于模型缓存与临时目录 |
| `${GITNEXUS_DAEMON_HOME}` | 本服务安装目录 | 日志、PID、配置路径 |
| `<BRANCH_A>` / `<WORKTREE_A>` / `<SLOT_A>` / `<ALIAS_A>` | 分支名 / 工作区 / 索引槽 / 别名 | 每分支唯一；工作区不可共用 |
| `mode` | `branch` 或 `detached` | `branch` = `merge --ff-only`；`detached` = `checkout --detach` |

> 分支条目还有 4 个**可选**布尔开关（见 `§8a`）：`skipFts`、`embeddings`+`syncEmbeddings`、`noParseCache`。
> 模板里 `<BRANCH_B>` 条目带上了这 4 个开关，**只为演示字段写法**——正常仓库不要照抄，只有确认踩了对应的 CLI 卡死 bug 再逐个启用。

`rag_config.json`：

- `repos[]` 的 `repo` 必须与 `branches.json` 的 `name`（别名）完全一致；
- `worktree` / `branch` 与 `branches.json` 对应项一致；
- `mysql` 账号口令来自 `${RAG_MYSQL_USER}` / `${RAG_MYSQL_PASSWORD}`。

`secrets.env`：

- 每行 `KEY=VALUE`；`#` 注释；ASCII；值不要用双引号；
- 真实环境变量优先，文件只补缺失项；
- 至少包含：`GITNEXUS_NODE_EXE`、`GITNEXUS_CLI_JS`、`GITNEXUS_OFFLINE_HOME`、`GITNEXUS_DAEMON_HOME`、`GITNEXUS_PYTHON_EXE`、`GITNEXUS_EMBEDDING_URL`、`GITNEXUS_EMBEDDING_MODEL`、`GITNEXUS_EMBEDDING_API_KEY`、`GITNEXUS_EMBEDDING_DIMS`、`RAG_MYSQL_USER`、`RAG_MYSQL_PASSWORD`。

### 2.3 权限

把 `secrets.env` 的 ACL 收紧到「当前用户 / SYSTEM / Administrators」；不要把它提交到任何仓库。

---

## 3. 首次启动（手动，便于看错误）

### 3.1 校验配置

```cmd
<GITNEXUS_NODE_EXE> <DAEMON_HOME>\daemon.js check
```

- 成功：打印状态 JSON；
- 失败：日志 `<DAEMON_HOME>\logs\daemon.log` 里会写出缺哪个变量、哪个维度不一致。

### 3.2 启动检索服务

```cmd
<DAEMON_HOME>\rag\rag-server.cmd
```

首次启动会：
1. 连 MySQL，建 `rag_chunk` 表；
2. 核对每个 Chroma 集合的向量模型/维度；
3. 后台加载全部仓库语料（构建 BM25），失败的仓库按 15s→240s 退避重试。

核对：`curl http://127.0.0.1:9998/rag/health` 应返回 `ok: true`、各仓库已就绪。

### 3.3 启动守护进程

```cmd
<GITNEXUS_NODE_EXE> <DAEMON_HOME>\daemon.js
```

启动后每 60 秒一轮：
- 首次会 `fetch` 并 `merge --ff-only` / `checkout --detach`，然后跑 `gitnexus analyze`；
- 首次建索引通常几分钟到十几分钟（取决于代码量）；之后增量很快；
- analyze 成功后自动触发该仓库的 RAG 增量摄取。

观察：`curl http://127.0.0.1:9999/status`。

### 3.4 首次验收

```text
GET /status
  - branches[].needsSync = false
  - branches[].indexedCommit = branches[].remoteCommit = branches[].worktreeHead
  - rag.repos[].stale = false

GET /evidence?branch=<BRANCH_A>&q=<任意业务词>
  - code.definitions 非空（或 docs 非空）
  - rag.status = ok
```

---

## 4. 注册开机自启

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File `
  <包目录>\config\install-autostart.example.ps1 `
  -DaemonHome "<DAEMON_HOME>" `
  -NodeExe "<GITNEXUS_NODE_EXE>" `
  -PythonExe "<GITNEXUS_PYTHON_EXE>"
```

会注册两个 `ONLOGON` 任务：

| 任务 | 动作 |
|---|---|
| `GitNexusIndexDaemon` | `node <DAEMON_HOME>\daemon.js` |
| `GitNexusRagServer` | `cmd /c <DAEMON_HOME>\rag\rag-server.cmd` |

两个任务都设置为：不因电池停止、无执行时限、失败重启 3 次（间隔 1 分钟）。

验证：`schtasks /Query /TN GitNexusIndexDaemon`、`schtasks /Query /TN GitNexusRagServer`。

---

## 5. 接入 MCP（可选）

1. 复制 `config\gitnexus-mcp.example.cmd` 到 `<GITNEXUS_OFFLINE_HOME>\gitnexus-mcp.cmd`；
2. 替换文件里的 `<DAEMON_HOME>`、`<OFFLINE_HOME>`、`<EMBEDDING_BASE_URL>`；
3. 在支持 MCP 的客户端配置：

```json
{
  "mcp": {
    "servers": {
      "gitnexus": {
        "command": "cmd",
        "args": ["/c", "<GITNEXUS_OFFLINE_HOME>\\gitnexus-mcp.cmd"]
      }
    }
  }
}
```

4. 重启客户端，调用 `list_repos` 确认能看到已索引仓库。

> MCP 只提供 GitNexus 图谱能力；要拿到双路证据、RAG、合并风险，请直接用 HTTP `/evidence` 等端点。

---

## 6. 接入 Skill（SOP）

1. 把 `skills/code-evidence/SKILL.md` 放入客户端的 skills 目录（例如 `<客户端配置目录>/skills/code-evidence/SKILL.md`）；
2. 按你的实际环境替换占位符（`<BRANCH_A>`、`<WORKTREE_A>`、`<ALIAS_A>` 等）；
3. 确认 Skill 的触发范围与你的项目一致；
4. 用一条真实问题验证：问「某个业务概念在哪实现」，回答应带「分支 + 相对路径:行号」。

---

## 7. 日常运维

| 场景 | 操作 |
|---|---|
| 看是否最新 | `GET /status`：`needsSync`、`analyzing`、`syncing`、`indexedCommit` |
| 看中文语料是否跟上 | `GET /status.rag.repos[].stale`、`baseline`、`head` |
| 手动触发同步 | `POST /sync`（仅脚本/命令行） |
| 手动增量重建索引 | `POST /reindex`（仅脚本/命令行） |
| 手动 RAG 摄取 | `POST /rag/ingest {"repo":"<ALIAS_A>"}` 或 `{"all":true}` |
| 全量重建 RAG | `POST /rag/ingest {"all":true,"force":true}`（耗时数分钟，期间检索变慢） |
| 换密钥 | 只改 `secrets.env` → 重启两个服务 → 看 `/status.config.secrets` 来源 |
| 换向量模型/维度 | 改 `secrets.env` → 删除旧索引目录 → 重启 → RAG 自动清库重建 |
| 看分析队列忙不忙 | `GET /status` 的 `queue`（`current`=正在分析的分支、`running`/`concurrency`/`pending`） |
| 看产物分析通道 | `GET /status` 的 `providers.rea.available` |
| 查产物清单 | `GET /artifact?branch=<分支>&path=<相对路径或白名单绝对路径>` |
| 二进制深度分析 | `POST /binary {"branch","path","action":"overview\|procedures\|decompile\|xrefs"}` |
| 看账实一致 | 运行 `python check_consistency.py`（只读） |
| 调相关度阈值 | 改 `rag_server.py` 的 `REL` → 运行 `calibrate_relevance.py` 回放 |

---

## 8. 排障

| 现象 | 原因 | 处理 |
|---|---|---|
| `/status` 里 `needsSync=true` 一直不动 | 工作区已跟踪文件有改动 / 分支不对 / 快进失败 | 看 `lastResult.reason` 与 `lastError`；清理工作区或人工处理分叉 |
| 端点回 409 | 还没有索引 / 正在重建 / 工作区正在更新 | 稍后用同一条请求重试；看 `/status` |
| `/evidence` 的 `rag.status=loading` | RAG 语料加载中 | 等 1~2 分钟，用同一条查询重试 |
| `rag.status=unreachable` | 9998 未启动 | 启动 `rag-server.cmd`；看 `rag-server.log` |
| 启动报「向量维度和已有索引不一致」 | 换了模型/维度但没删旧索引 | 按提示删除旧索引目录后重启 |
| 启动报缺变量 | `secrets.env` 未填全 | 按日志列出的变量补齐 |
| 中文搜不到但确实有 | RAG 基线落后 / 分词问题 | 看 `stale`；往 `domain_words.txt` 加词后重启 9998 |
| `gitnexus analyze` 失败 | 索引锁 / 磁盘 / CLI 异常 | 看 `logs/analyze-*.log` 尾部；退避后自动重试 |
| `analyze` 长时间不动（卡死） | CLI 已知三类冻结：embedding 阶段启动冻结 / FTS 构建死锁 / 解析缓存回放冻结 | 配了 `analyzeStallSeconds` 时守护进程按「日志尺寸冻结 + 进程 CPU 冻结」双信号自动杀掉重试（`/status.queue.current` 会回到排队）；反复卡死的分支按 `§8a` 逐分支开关绕行 |
| `/artifact` 回 403 | `path` 不在白名单（`rea.artifactRoots`）也不在该分支工作区内 | 把产物放进白名单目录，或用工作区相对路径 |
| `/binary` 回 502 且带 `provider_unavailable` | Ghidra provider 进程异常 / `ghidraInstallDir`、`javaHome` 配错 | 先确认 `providers.rea.available`；检查路径与 JDK 25；重试一次再排查（不要当成「没有结果」） |
| `/context` 404 | 符号确实不存在 | 用 `/evidence` 模糊找，或 `/grep` 精确搜文本 |
| `/context` 502 | 索引库打不开 / 别名未注册 | 环境问题，需要重建/重新注册索引 |
| `/layering` 很慢 | Cypher 查询较重 | 正常现象；不要在高频轮询时并发调用 |

---

## 8a. 产物侧证据（可选增强）

需要分析 exe/dll/APK/前端打包产物时，在 `branches.json` 加：

```jsonc
"analyzeConcurrency": 1,          // 并行 analyze 数（建议 1；CLI 并发有共享资源冻结风险）
"analyzeStallSeconds": 300,       // 卡死检测：日志+CPU 双冻结 300s 即杀掉重试；0=关闭
"rea": {
  "cli": "<OFFLINE_HOME>/rea/package/scripts/rea.mjs",   // rea 的 MCP 入口脚本
  "nodeExe": "<NODE_EXE>",
  "ghidraInstallDir": "<GHIDRA_DIR>",                    // Ghidra 解压目录（含 ghidraRun.bat 的那层）
  "javaHome": "<JDK25_DIR>",                             // JDK 25+（Ghidra 12.x 硬性要求）
  "tempDir": "<REA_TMP_DIR>",                            // rea/Ghidra 临时目录
  "artifactRoots": ["<REA_SAMPLES_DIR>"],                // /artifact /binary 允许的绝对路径白名单
  "inspectTimeoutSeconds": 60,
  "binaryTimeoutSeconds": 180,
  "artifactCacheSeconds": 180,                           // /artifact 结果缓存（按 mtime 失效）
  "binaryCacheSeconds": 600                              // /binary 结果缓存
}
```

获取方式（有外网环境）：
- **rea**：`npm pack` 自包含 tgz，解压后 `cli` 指向其 `package/scripts/rea.mjs`；静态解析类工具不依赖任何外部组件；
- **Ghidra**：ghidra-sre.org 下载发行 zip，解压即用；12.x 要求 JDK 25+（Adoptium/Temurin 可下）。
  未装 Ghidra 时 `/binary` 的反编译类 action 返回 `provider_unavailable`（**不是「没有结果」**），`/artifact` 与静态解析不受影响。

分支条目可选开关（逐分支按需启用，正常仓库不要全开）：
- `"skipFts": true` — 该仓库全量构建触发 FTS 死锁时绕行；
- `"embeddings": false` + `"syncEmbeddings": true` — 绕开 CLI embedding 阶段启动冻结（分析不建向量，成功后由 RAG 侧单独补齐向量）；
- `"noParseCache": true` — 绕开解析缓存回放冻结。

新端点：`GET /artifact`（产物清单）、`POST /binary`（Ghidra 深度分析，仅 Windows PE/DOS/raw 实测可用）。
`/evidence` 新增 `provenance` 溯源块（`indexedCommit`/`worktreeHead`/`ragBaseline`/`ragHead`/`ragStale`/`indexBuiltAt`）。

---

## 9. 安全清单

- [ ] 两个服务都只绑定 `127.0.0.1`；
- [ ] `secrets.env` 权限已收紧，未进入版本库；
- [ ] `/profile` 保持 `enabled=false`（除非确实需要）；
- [ ] 不把写接口暴露给浏览器页面（服务已内置判定，勿绕过）；
- [ ] 索引工作区保持干净，不在里面改代码；
- [ ] 定期检查 `logs/` 与 `rag/rag-server.log` 是否异常增长；
- [ ] 换密钥后确认 `/status.config.secrets` 来源为 `env` 或 `file`。

---

## 10. 最小验收脚本（只读）

```bash
# 1) 状态
curl -s http://127.0.0.1:9999/status | head -c 800

# 2) 双路证据
curl -s -G --data-urlencode "branch=<BRANCH_A>" --data-urlencode "q=<业务词>" \
  http://127.0.0.1:9999/evidence | head -c 1200

# 3) 精确文本
curl -s -G --data-urlencode "branch=<BRANCH_A>" --data-urlencode "q=<报错文案>" \
  http://127.0.0.1:9999/grep

# 4) RAG 健康
curl -s http://127.0.0.1:9999/rag/health

# 5) 溯源块（应能看到 indexedCommit 与 /status 的 indexedCommit 一致）
curl -s -G --data-urlencode "branch=<BRANCH_A>" --data-urlencode "q=<业务词>" \
  http://127.0.0.1:9999/evidence | grep -o '"provenance":{[^}]*}'

# 6)（可选，部署了 §8a 才测）产物清单
curl -s -G --data-urlencode "branch=<BRANCH_A>" \
  --data-urlencode "path=dist/index.html" http://127.0.0.1:9999/artifact
```

全部返回 200 且内容符合预期，即部署完成。
