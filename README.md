# Code Evidence Service

**Read-only, always-fresh code evidence for AI agents** — a local service that keeps a
per-branch code-graph index (GitNexus) plus a Chinese comment/docvector index (RAG) for
N projects × M branches, auto-syncing from your git remotes every 60s, and answers
queries through ONE HTTP endpoint (`/evidence`) with every result carrying a
**branch + repo-relative path : line** you can open and verify.

> **Core promise: AI answers code questions from evidence, not guesses — every claim
> traceable to `branch + file:line + indexed commit`.**

[中文说明（完整）](./README.zh-CN.md)

## What you get

- **9999 daemon** (Node.js, zero runtime deps): 60s poll-sync of configured branches (fast-forward / detached only, never pushes), index build queue with dual-signal stall detection + auto-retry, HTTP API, `/rag/*` proxy
- **9998 RAG service** (Python stdlib HTTP): Chinese comment/docstring/markdown/PDF/DOCX extraction → 400-char chunks → OpenAI-compatible embeddings → Chroma vectors + MySQL mirror + in-memory BM25, OOV business-word salvage, calibrated relevance gating
- **One flagship endpoint** `GET /evidence?branch=&q=` — dual-path evidence merged, deep-dive source + call chains, line numbers verified against disk, provenance block (indexed commit)
- **MCP server** (`mcp/evidence-mcp.mjs`, zero-dep) exposing 11 read-only tools to any MCP client
- **AI Skill** (SOP) installable into ZCode / Claude Code (`skills/code-evidence/SKILL.md`)
- **One-click installer** (`install/install.mjs`): checks prerequisites, installs GitNexus from npm, creates the Python venv, renders configs, optionally registers autostart and copies the skill

## Quick start (3 commands)

```bash
# 0) prerequisites: Node.js >= 24, Python >= 3.11 (3.13 tested), Git
node install/install.mjs --root D:\evidence     # interactive wizard (or --dry-run first)

# 1) paste your embedding endpoint into daemon\secrets.env (any OpenAI-compatible /embeddings)
#    and review daemon\branches.json (the wizard writes it for you)

# 2) validate + start
cd daemon
node daemon.js check
rag\rag-server.cmd        # Windows; or: <venv-python> rag\rag_server.py
node daemon.js            # serves http://127.0.0.1:9999

# 3) ask for evidence
curl -G --data-urlencode "branch=<your-branch>" --data-urlencode "q=<keyword>" http://127.0.0.1:9999/evidence
```

## Install the AI skill + MCP

```bash
# skill (ZCode / Claude Code, any agent with skills-dir support)
npx skills add leewang246731-beep/code-evidence-service
#   or: copy skills/code-evidence/SKILL.md into ~/.claude/skills/code-evidence/
# plugin marketplace (ZCode / Claude Code):
#   add marketplace source leewang246731-beep/code-evidence-service, install plugin code-evidence
```

MCP client config (gives the model ALL evidence tools, not just the graph):

```json
{ "mcpServers": { "code-evidence": {
    "command": "node",
    "args": ["/path/to/daemon/evidence-mcp.mjs"],
    "env": { "EVIDENCE_BASE_URL": "http://127.0.0.1:9999" } } } }
```

## Safety model

- **strictly read-only**: git whitelist (fetch/rev-parse/merge --ff-only/checkout --detach/diff/grep), never push/reset/clean; worktrees with local edits are skipped (your WIP is protected)
- **loopback only**: refuses to bind non-127.0.0.1; DNS-rebinding / cross-site origin checks; write endpoints reject browser-originated calls
- **secrets never in config**: config files contain `${VAR}` placeholders only; real values live in `secrets.env` (git-ignored); `/status` reports secret *sources*, never values
- **explicit branch semantics**: missing `branch` → 400, unknown → 404 with available list; the service never silently picks a branch
- **failure ≠ empty**: 409 (index building) / 503 (corpus loading) / 502 (upstream down) are distinct from 404 (truly absent)

## Docs

- [中文架构与设计说明](./docs/ARCHITECTURE.zh-CN.md) — full design (dual engine, srcloc line-verification system, RAG scoring/OOV algorithms, stall detection, security)
- [中文部署与运维手册](./docs/DEPLOY.zh-CN.md)
- [Skill SOP](./skills/code-evidence/SKILL.md) — the operating manual your AI loads (triggers, query rewriting, line-mark semantics, citation format, multi-subagent fan-out rules)
- [Embedding configuration guide](./docs/EMBEDDING.zh-CN.md) — cloud API / local Ollama / zero-key mock
- [Per-client integration (ZCode / Claude Code / DeepSeek Harness / Codex)](./docs/CLIENTS.zh-CN.md)
- [Third-party notices & license boundaries](./THIRD-PARTY-NOTICES.md)
- [Self-evolution system design (optional add-on, off by default)](./docs/EVOLUTION.zh-CN.md)

## Requirements

| Component | Version | Notes |
|---|---|---|
| Node.js | ≥ 24 | daemon + GitNexus CLI + MCP server |
| Python | ≥ 3.11 (3.13 tested) | RAG service (venv created by installer) |
| Git | any recent | read-only usage |
| GitNexus CLI | 1.6.12 | public npm, installed by the installer — **PolyForm Noncommercial license** (noncommercial use free; commercial use needs author consent, see [THIRD-PARTY-NOTICES.md](./THIRD-PARTY-NOTICES.md)) |
| MySQL 8.x | optional | RAG mirror/audit only — service degrades gracefully without it |
| Embedding API | any OpenAI-compatible `/embeddings` | you provide URL/model/key/dims |

## License

**AGPL-3.0-or-later** — see [LICENSE](./LICENSE). Strong copyleft by design: if you modify
this service and offer it to users over a network, Section 13 requires you to offer those
users the modified source. GitNexus is a separate npm package under its own license
(PolyForm Noncommercial — see [THIRD-PARTY-NOTICES.md](./THIRD-PARTY-NOTICES.md)).
