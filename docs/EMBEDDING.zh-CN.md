# 向量模型（Embedding）配置完全指南

本服务的中文检索（RAG）与 GitNexus 代码图谱的向量阶段都依赖一个 **OpenAI 兼容的 `/embeddings` 接口**。
所有配置集中在一处：安装目录下的 `daemon\secrets.env`（两服务与 MCP 共用同一份）。

```ini
GITNEXUS_EMBEDDING_URL=https://<your-endpoint>/v1     # 只到 /v1，服务自己拼 /embeddings
GITNEXUS_EMBEDDING_MODEL=<模型名>
GITNEXUS_EMBEDDING_API_KEY=<密钥>
GITNEXUS_EMBEDDING_DIMS=<向量维度，必须与模型输出一致>
```

改完 `secrets.env` 后：重启两个服务（守护进程 + 检索服务）。`GET /status` 的 `config.secrets` 会显示每项的来源（env / file / missing），**不会显示值**。

> ⚠️ **铁律：`GITNEXUS_EMBEDDING_DIMS` 必须与模型真实输出维度一致，且首次索引后不可更改**。
> 换模型或换维度 = 旧向量全部作废，必须删索引重建（见本文末「换模型流程」）。

---

## 方式 A：云端 API（最省事）

任何返回 OpenAI 兼容格式的 embedding 服务都能用。常见选择：

### 智谱 GLM（国内常用，架构文档实测即此配置）

```ini
GITNEXUS_EMBEDDING_URL=https://open.bigmodel.cn/api/paas/v4
GITNEXUS_EMBEDDING_MODEL=embedding-3
GITNEXUS_EMBEDDING_API_KEY=<你的智谱 API Key>
GITNEXUS_EMBEDDING_DIMS=1024
```

- 智谱控制台 → API Keys 创建即可；`embedding-3` 支持 512/1024/2048 维（请求参数 `dimensions`）。
- 服务按 config 里的 dims 发起请求并校验返回维度，不一致会拒绝启动并指出差异。

### OpenAI 官方

```ini
GITNEXUS_EMBEDDING_URL=https://api.openai.com/v1
GITNEXUS_EMBEDDING_MODEL=text-embedding-3-small
GITNEXUS_EMBEDDING_API_KEY=sk-...
GITNEXUS_EMBEDDING_DIMS=1536
```

（`text-embedding-3-small` 固定 1536 维；`-large` 3072 维，可用 `dimensions` 参数缩减。）

### 其他聚合网关（SiliconFlow / one-api / new-api 等）

同理：URL 填网关地址到 `/v1`，模型名按网关注册表写，维度查该模型的文档。国内网络建议配合 `PIP_INDEX_URL` 等镜像变量使用 pip（与 embedding 无关，仅安装期）。

---

## 方式 B：本地 Ollama（完全离线、零 API 费用）

推荐模型 **`bge-m3`**（多语言、中文效果好、1024 维）：

```bash
# 1) 安装 Ollama（https://ollama.com），然后：
ollama pull bge-m3
# 2) Ollama 原生提供 OpenAI 兼容端点（无需额外配置）：
#    http://127.0.0.1:11434/v1/embeddings
```

`secrets.env`：

```ini
GITNEXUS_EMBEDDING_URL=http://127.0.0.1:11434/v1
GITNEXUS_EMBEDDING_MODEL=bge-m3
GITNEXUS_EMBEDDING_API_KEY=ollama
GITNEXUS_EMBEDDING_DIMS=1024
```

> Ollama 的 OpenAI 兼容层不校验 API Key，但本服务要求该项非空——填任意占位值即可。
> 其他可选本地模型：`bge-large-zh-v1.5`（1024 维）、`nomic-embed-text`（768 维）。
> 全本地链路 = Ollama(bge-m3) + 本服务 + GitNexus，除 GitNexus 自身许可外无任何外部依赖。

其他本地方案（同样只要 OpenAI 兼容 `/embeddings`）：text-embeddings-inference（TEI）、
llama.cpp server、LocalAI、one-api 聚合自建网关——URL 指到对应端口即可。

---

## 方式 C：零密钥冒烟（mock，仅供验证链路）

仓库自带 `examples/mock-embedding-server.mjs`：确定性哈希向量，**没有语义质量**，
但能让「索引 → 摄取 → 检索 → /evidence」整条流水线在无任何 API Key 的情况下跑通，用于安装验证：

```bash
node examples/mock-embedding-server.mjs          # 127.0.0.1:19777，64 维
# secrets.env:
GITNEXUS_EMBEDDING_URL=http://127.0.0.1:19777/v1
GITNEXUS_EMBEDDING_MODEL=mock-embed
GITNEXUS_EMBEDDING_API_KEY=mock
GITNEXUS_EMBEDDING_DIMS=64
```

验证通过后换真模型：按下面流程重建即可。

---

## 换模型 / 换维度：必须重建索引

新旧向量不能混用——**即使维度不变，只换模型也必须重建**（否则会「悄悄搜出垃圾」）。
流程（详见架构说明 §11.14）：

```text
1. 改 secrets.env（URL / MODEL / DIMS）
2. 删除每个分支的索引存储目录（config 里 branches[].storage 指向的目录）
3. 删除 RAG 向量库（daemonHome\rag\chroma-data\）——服务启动时会按集合元数据
   自动核对 model/dims，不一致会自动清库并触发全量重建（MySQL 镜像同步重置）
4. 重启两个服务，等待全量重建完成（12 万块约数分钟；期间检索变慢属正常）
5. 验收：GET /status 全部 needsSync=false；GET /rag/state 全部 stale=false
```

---

## 批量与限流参数（可选，secrets.env 或 branches.json env 段）

| 变量 | 默认 | 说明 |
|---|---|---|
| `GITNEXUS_EMBEDDING_BATCH_SIZE` | 索引侧 16 / RAG 侧 64 | 单次请求打包的文本条数；接口限流严就调小 |
| `GITNEXUS_EMBEDDING_MIN_INTERVAL_MS` | 100 | 索引侧两次请求最小间隔；触发 429 就调大 |
| RAG 向量化并发 | 每仓库信号量 2 | 内建，防打爆 embedding 服务 |

## 选型建议速查

| 场景 | 推荐 | 维度 |
|---|---|---|
| 国内 + 云端，中文质量优先 | 智谱 `embedding-3` | 1024 |
| 完全离线 / 内网 / 零 API 费 | Ollama `bge-m3` | 1024 |
| 国际云端 | OpenAI `text-embedding-3-small` | 1536 |
| 只想验证装没装对 | mock（仓库自带） | 64 |
