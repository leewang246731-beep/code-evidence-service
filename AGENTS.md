# AGENTS.md — Code Evidence Service

本仓库是一个**只读代码证据服务**（本地 HTTP + MCP），为 AI 编码客户端提供可核对出处的代码证据。
当用户的问题涉及**已建索引**的项目/分支（bug 定位、调用链、影响面、跨分支合并审查）时，走本服务的证据流程。

## 核心规则

1. **分析从 `GET /evidence` 开始**（一次返回代码图谱 + 中文检索 + 源码深挖三路证据），不要只调 `/query` 或只调 `/rag/search`。
2. **`branch` 必填**。用户没说分支就先问一句，服务缺 branch 会直接 400，绝不静默默认。
3. **只读**。不得修改/提交/切换/推送任何分支；不得调用写接口（/sync /reindex /rag/ingest /profile）。
4. **每条结论写位置**：`<分支> 的 <相对路径>:<行>`；行号带可信度标记（lineUnverified 的引用前必须打开文件确认）。
5. **先看 `rag.status` 再解读 `docs[]`**：loading/unreachable 时 docs 为空 ≠ 没有，等 1–2 分钟用同一查询重试。

## 端点速查

```text
GET  /status                                # 分支清单 + 索引新鲜度 + RAG 状态
GET  /evidence?branch=&q=                   # 旗舰入口：双路证据 + 源码深挖 + provenance
GET  /context?branch=&name=[&file=]         # 单符号全景（源码 + 调用方/被调方）
GET  /grep?branch=&q=                       # 逐字精确检索（报错文案/字符串字面量）
GET  /impact?branch=&base=                  # 变更行 → 被改函数（分页）
GET  /merge-risk?branch=&branch2=           # 跨分支合并风险（不真合并）
POST /runtime {branch, log}                 # 堆栈帧 → 精确函数
GET  /rag/search?repo=&q=&mode=hybrid       # 中文语料检索
GET  /artifact?branch=&path=                # 产物 sha256 清单（白名单内）
POST /binary {branch, path, action}         # Ghidra 反编译（可选，需配置 rea）
```

状态码语义：400=参数错（勿重试）；404=真没有；409=索引构建/同步中（稍后重试同请求）；
502=上游故障（勿当"没有"）；503=语料加载中（等 1–2 分钟）。

完整 SOP（查询词改写、多子智能体 fan-out 触发词、引用格式、图片转文字后必须继续检索）见
[skills/code-evidence/SKILL.md](./skills/code-evidence/SKILL.md)。
