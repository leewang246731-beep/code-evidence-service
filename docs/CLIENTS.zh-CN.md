# 四大 AI 客户端接入指南（ZCode / Claude Code / DeepSeek Harness / Codex）

服务本体（9999 + 9998）与客户端无关。所有客户端走同一套接入面：

| 接入面 | 适用 | 说明 |
|---|---|---|
| **Skill（SOP）** | 四家全部支持 | 安装器自动复制到已检测到的技能目录；这就是「让 AI 知道什么时候必须查证据」的操作手册 |
| **MCP（11 个只读工具）** | 四家全部支持 | `evidence-mcp.mjs` 暴露 evidence_search/context/grep/impact/merge_risk/rag_search 等 |
| **HTTP 直调** | 万能兜底 | 任何客户端/脚本：`curl http://127.0.0.1:9999/evidence?branch=...&q=...` |

**前置（四家相同，只需一次）**：

```bash
node install/install.mjs --root D:\evidence     # 服务 + 技能 + MCP 物料一步到位
# 然后：填 daemon\secrets.env 的 embedding 四项；核对 daemon\branches.json
```

---

## 1. ZCode

| 项 | 说明 |
|---|---|
| 技能 | 安装器已自动复制到 `~/.zcode/skills/code-evidence/` |
| MCP | ZCode 设置 → MCP 服务器 → 添加（JSON 与 Claude 同形）：见下 |
| 插件 | 支持 marketplace：添加源 `leewang246731-beep/code-evidence-service` → 安装插件 `code-evidence` |

```json
{
  "mcpServers": {
    "code-evidence": {
      "command": "node",
      "args": ["D:\\evidence\\daemon\\evidence-mcp.mjs"],
      "env": { "EVIDENCE_BASE_URL": "http://127.0.0.1:9999" }
    }
  }
}
```

> 路径换成你 `--root` 的实际安装目录。装完重启 ZCode 会话（技能/MCP 清单是会话启动快照）。

## 2. Claude Code

| 项 | 说明 |
|---|---|
| 技能 | 已自动复制到 `~/.claude/skills/code-evidence/` |
| MCP | 命令行一键，或项目级 `.mcp.json` |
| 插件 | `/plugin marketplace add leewang246731-beep/code-evidence-service` → `/plugin install code-evidence` |

```bash
claude mcp add code-evidence --scope user --env EVIDENCE_BASE_URL=http://127.0.0.1:9999 -- node "D:\evidence\daemon\evidence-mcp.mjs"
```

或项目根 `.mcp.json`（与上面 ZCode 的 JSON 完全同形）。

## 3. Codex CLI

| 项 | 说明 |
|---|---|
| 技能 | 已自动复制到 `~/.codex/skills/code-evidence/`（若你的 Codex 版本不读技能目录，用 AGENTS.md 兜底：把 `skills/code-evidence/SKILL.md` 的要点并入 `AGENTS.md`，本仓库根自带一份精简版 AGENTS.md 可参考） |
| MCP | `~/.codex/config.toml` |

```toml
[mcp_servers.code-evidence]
command = "node"
args = ["D:\\evidence\\daemon\\evidence-mcp.mjs"]

[mcp_servers.code-evidence.env]
EVIDENCE_BASE_URL = "http://127.0.0.1:9999"
```

## 4. DeepSeek Harness（DSH）

| 项 | 说明 |
|---|---|
| 技能 | 安装器探测 `DSH_HOME` 环境变量 / `D:\DeepSeekHarness` / `~\DeepSeekHarness`，找到即复制到 `<DSH>\skills\code-evidence\`；未找到时按你 DSH 版本的技能目录手动复制 `skills/code-evidence/` |
| MCP | DSH 支持 MCP stdio 服务（JSON 形态与 Claude 同形）。可直接粘贴（路径换成你的安装目录）：

```json
{
  "mcpServers": {
    "code-evidence": {
      "command": "node",
      "args": ["D:\\evidence\\daemon\\evidence-mcp.mjs"],
      "env": { "EVIDENCE_BASE_URL": "http://127.0.0.1:9999" }
    }
  }
}
```

若你的 DSH 版本配置格式不同，以其文档为准（服务侧无需任何改动，它只是普通 HTTP+stdio） |
| 验证 | 在 DSH 对话里问「订单 API 在哪实现」——AI 应先调 evidence_search / HTTP 9999 |

---

## 万能兜底：纯 HTTP（任何客户端/脚本）

不需要技能、不需要 MCP 也能用——把 HTTP 调用规则写进客户端的 AGENTS.md / 系统提示即可：

```text
规则：涉及已索引项目的代码问题时，先调用
GET http://127.0.0.1:9999/status                    （看有哪些分支、索引是否新鲜）
GET http://127.0.0.1:9999/evidence?branch=<分支>&q=<关键词>   （证据主入口）
每条结论引用「分支 + 相对路径:行号」；404=真没有；409/503=稍后重试同请求。
```

完整 SOP 见 `skills/code-evidence/SKILL.md`（可直接整份贴入 AGENTS.md / 系统提示）。

## 验证矩阵（装完各端自查）

| 检查 | 命令 |
|---|---|
| 服务在位 | `curl http://127.0.0.1:9999/status` → 全分支 needsSync=false |
| 技能在位 | 客户端里问「你会用 code-evidence 技能吗」→ AI 复述触发条件 |
| MCP 在位 | 客户端工具列表出现 `evidence_search` 等 11 个工具 |
| 端到端 | 问「<你的项目> 的 <某功能> 在哪实现」→ 回答带 `分支 + 路径:行号` |
