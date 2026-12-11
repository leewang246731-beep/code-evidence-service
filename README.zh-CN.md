# 多分支代码证据服务（Code Evidence Service）

**给 AI 用的、只读、永远新鲜的代码证据服务**——本机常驻服务，为 N 个项目 × M 个分支分别维护一份
GitNexus 代码图谱索引 + 中文注释/文档向量索引（RAG），每 60 秒自动跟随远端分支，通过**唯一入口
`/evidence`** 返回证据，每条结果都带「分支 + 项目内相对路径 : 行号」，可直接打开文件核对。

> **核心承诺：AI 回答代码问题靠证据不靠猜——每条结论都能追到 `分支 + 文件:行号 + 索引提交`。**

[English](./README.md)

## 你会得到什么

- **9999 守护进程**（Node.js，零运行时依赖）：60 秒轮询同步配置的分支（只快进/分离检出，永不推送）、带双信号卡死检测与自动重试的索引队列、HTTP API、`/rag/*` 代理
- **9998 检索服务**（Python 标准库 HTTP）：中文注释/docstring/Markdown/PDF/DOCX 抽取 → 400 字分块 → OpenAI 兼容向量化 → Chroma 向量 + MySQL 镜像 + 内存 BM25，OOV 业务词拼回，相关度阈值标定
- **旗舰端点** `GET /evidence?branch=&q=`：双路证据合并 + top 符号深挖（完整源码+调用链）+ 行号按磁盘源码核对 + provenance 溯源块（索引提交号）
- **MCP 服务器**（`mcp/evidence-mcp.mjs`，零依赖）：11 个只读工具，任何支持 MCP 的客户端即插即用
- **AI Skill（SOP）**：装入 ZCode / Claude Code（`skills/code-evidence/SKILL.md`）
- **一键安装器**（`install/install.mjs`）：环境体检 → npm 装 GitNexus → Python venv + 依赖 → 渲染配置 → 可选自启/技能安装

## 三步快速开始

```bash
# 0) 前置：Node.js >= 24、Python >= 3.11（3.13 实测）、Git
node install/install.mjs --root D:\evidence     # 交互向导（可先 --dry-run 体检）

# 1) 把 embedding 服务填进 daemon\secrets.env（任何 OpenAI 兼容 /embeddings）
#    并核对 daemon\branches.json（向导已自动写入）

# 2) 校验并启动
cd daemon
node daemon.js check
rag\rag-server.cmd        # Windows；或 <venv-python> rag\rag_server.py
node daemon.js            # 服务于 http://127.0.0.1:9999

# 3) 要证据
curl -G --data-urlencode "branch=<你的分支>" --data-urlencode "q=<关键词>" http://127.0.0.1:9999/evidence
```

## 安装 AI 技能 + MCP

```bash
# 技能（ZCode / Claude Code / 任何支持 skills 目录的 agent）
npx skills add leewang246731-beep/code-evidence-service
#   或：把 skills/code-evidence/SKILL.md 复制到 ~/.claude/skills/code-evidence/
# 插件市场（ZCode / Claude Code）：
#   添加 marketplace 源 leewang246731-beep/code-evidence-service，安装插件 code-evidence
```

MCP 客户端配置（让模型拿到全部证据工具，而不只是图谱）：

```json
{ "mcpServers": { "code-evidence": {
    "command": "node",
    "args": ["/path/to/daemon/evidence-mcp.mjs"],
    "env": { "EVIDENCE_BASE_URL": "http://127.0.0.1:9999" } } } }
```

## 安全模型

- **严格只读**：git 白名单（fetch/rev-parse/merge --ff-only/checkout --detach/diff/grep），永不 push/reset/clean；工作区有本地改动会跳过同步（保护 WIP）
- **只绑回环**：拒绝绑定非 127.0.0.1；DNS 重绑定/跨站 Origin 校验；写接口拒绝浏览器页面发起的调用
- **密钥不进配置**：配置文件只有 `${VAR}` 占位符，真实值在 `secrets.env`（已 git-ignore）；`/status` 只报密钥来源不报值
- **分支必须显式**：缺 `branch` → 400，未知 → 404 附可用分支列表；绝不静默选分支
- **失败≠空**：409（索引构建中）/ 503（语料加载中）/ 502（上游故障）与 404（真没有）语义分明

## 文档

- [架构与设计说明（中文）](./docs/ARCHITECTURE.zh-CN.md)——双引擎设计、行号可信体系、RAG 打分与 OOV 算法、卡死检测、安全设计
- [部署与运维手册（中文）](./docs/DEPLOY.zh-CN.md)
- [Skill SOP](./skills/code-evidence/SKILL.md)——AI 加载的操作手册（触发条件、查询词改写、行号标记语义、引用格式、多子智能体 fan-out 规则）
- [向量模型配置指南](./docs/EMBEDDING.zh-CN.md)——云端 API / 本地 Ollama / 零密钥 mock
- [四端接入指南（ZCode / Claude Code / DeepSeek Harness / Codex）](./docs/CLIENTS.zh-CN.md)
- [第三方组件声明与许可边界](./THIRD-PARTY-NOTICES.md)
- [服务自进化系统设计（附属功能，默认关闭）](./docs/EVOLUTION.zh-CN.md)

## 环境要求

| 组件 | 版本 | 说明 |
|---|---|---|
| Node.js | ≥ 24 | 守护进程 + GitNexus CLI + MCP 服务器 |
| Python | ≥ 3.11（3.13 实测） | 检索服务（安装器自动建 venv） |
| Git | 近期版本 | 只读使用 |
| GitNexus CLI | 1.6.12 | 公网 npm 包，安装器自动装——**PolyForm Noncommercial 许可**（非商业使用自由；商用需作者授权，见 [THIRD-PARTY-NOTICES.md](./THIRD-PARTY-NOTICES.md)） |
| MySQL 8.x | 可选 | 仅 RAG 镜像/审计——没有也能跑（降级为 WARNING） |
| Embedding API | 任何 OpenAI 兼容 `/embeddings` | 自备 URL/模型/密钥/维度 |

## 许可

**AGPL-3.0-or-later**，见 [LICENSE](./LICENSE)。有意选择强传染：若你修改本服务并通过网络向用户提供，第 13 条要求你向这些用户提供修改后的完整源码。GitNexus 是独立的 npm 包，许可证为 PolyForm Noncommercial（商用需作者授权——见 [THIRD-PARTY-NOTICES.md](./THIRD-PARTY-NOTICES.md)）。
