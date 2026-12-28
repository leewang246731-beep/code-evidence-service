# Code Evidence Service

**Read-only, always-fresh code evidence for AI agents** — a local service that keeps a
per-branch code-graph index (GitNexus) plus a Chinese comment/docvector index (RAG) for
N projects × M branches, auto-syncing from your git remotes every 60s, and answers
queries through ONE HTTP endpoint (`/evidence`) with every result carrying a
**branch + repo-relative path : line** you can open and verify.

> **Core promise: AI answers code questions from evidence, not guesses — every claim
> traceable to `branch + file:line + indexed commit`.**

[中文说明（完整）](./README.zh-CN.md)

## Architecture at a glance

```text
Your git remotes ──(60s poll)──▶ 9999 Daemon ──▶ GitNexus code graph (per branch)
                                      │              + RAG Chinese corpus (per repo)
                                      │
User question ──▶ GET /evidence?branch=&q= ──▶ dual-path merge:
   path 1: GitNexus symbols (file:line, verified)     ──▶ deep dive (source + callers/callees)
   path 2: RAG Chinese docs (file:line, comment/doc)  ──▶ provenance (indexed commit)
   path 3: binary artifact (sha256 + evidenceId)      ──▶ Ghidra decompile (optional)
```

## What you get

| Feature | Description |
|---|---|
| **9999 daemon** (Node.js, zero runtime deps) | 60s poll-sync, index queue with dual-signal stall detection + auto-retry, HTTP API, `/rag/*` proxy |
| **9998 RAG service** (Python stdlib HTTP) | Chinese comment/docstring/markdown/PDF/DOCX extraction → chunking → OpenAI-compatible embeddings → Chroma + MySQL mirror + BM25, OOV word salvage, calibrated relevance gating |
| **`/evidence` flagship endpoint** | Dual-path evidence merged, deep-dive source + call chains, line numbers verified against disk, provenance block |
| **11 more endpoints** | /context, /grep, /query, /impact, /merge-risk, /runtime, /review, /layering, /private-leak, /hotspots, /artifact, /binary |
| **MCP server** (zero-dep) | 11 read-only tools for any MCP client |
| **AI Skill (SOP)** | Installable into ZCode / Claude Code / Codex / DeepSeek Harness — triggers, query rewriting, line-mark semantics, citation format |
| **Self-evolution loop** (optional, off by default) | Collect usage samples → mine root causes → cluster → patch policy → exam → gate → three-axis self-review → auto-adopt or discard — zero human intervention |
| **Ops web console** (zero-dep) | Pool gauge, runs table, per-question charts, judge hot-switch card, root cause distribution, reconciliation button |
| **Patrol process** | Scheduled reconciliation + pool monitoring (loop or cron mode) |
| **One-click installer** | Checks prerequisites, installs GitNexus from npm, creates Python venv, renders configs, registers autostart |

## Quick start

```bash
# 0) prerequisites: Node.js >= 24, Python >= 3.11 (3.13 tested), Git
node install/install.mjs --root D:\evidence     # interactive wizard (or --dry-run first)

# 1) paste your embedding endpoint into daemon\secrets.env
#    (any OpenAI-compatible /embeddings; local Ollama works too — see docs/EMBEDDING.zh-CN.md)
#    and review daemon\branches.json (the wizard writes it for you)

# 2) validate + start
cd daemon
node daemon.js check
rag\rag-server.cmd        # Windows; or: <venv-python> rag\rag_server.py
node daemon.js            # serves http://127.0.0.1:9999

# 3) ask for evidence
curl -G --data-urlencode "branch=<your-branch>" --data-urlencode "q=<keyword>" http://127.0.0.1:9999/evidence
```

## Verify

One command — the only verification entry (local and CI both call it):

```bash
node scripts/verify.mjs            # --out verify-report.txt to save the report; --python <exe> to pin the interpreter
node scripts/verify.mjs --mutation  # optional 6th step: mutation smoke (scripts/mutation_smoke.py, 8 mutants must be KILLED)
```

Runs in order: JS syntax check (`node --check` on every `.js/.mjs/.cjs`) · JS smoke tests (`node --test`, `service/test/*.test.js`) ·
`evolution/test` unit tests · `service/rag` unit tests · `scripts/secret-scan.mjs`.
Python interpreter is probed (`py -3.11` → `py -3` → `python3`/`python`).

Changed code → run it and paste the output. Any failed step means **not done** (see `AGENTS.md` §2).

## Install the AI skill + MCP

Works with **ZCode / Claude Code / Codex / DeepSeek Harness** / any agent that reads SKILL.md:

```bash
npx skills add leewang246731-beep/code-evidence-service
#   or manually: copy skills/code-evidence/SKILL.md into your client's skills dir
# plugin marketplace (ZCode / Claude Code):
#   add marketplace source leewang246731-beep/code-evidence-service, install plugin code-evidence
```

MCP client config (gives the model ALL evidence tools):

```json
{ "mcpServers": { "code-evidence": {
    "command": "node",
    "args": ["/path/to/daemon/evidence-mcp.mjs"],
    "env": { "EVIDENCE_BASE_URL": "http://127.0.0.1:9999" } } } }
```

Per-client details (Codex TOML format, DSH setup, etc.): [docs/CLIENTS.zh-CN.md](./docs/CLIENTS.zh-CN.md)

## Self-evolution (optional, off by default)

The service can **improve itself from real usage** — zero human intervention after setup:

```text
1. COLLECT   After each completed task that used the service AND had user dissatisfaction
             (S1/S2 signals), the system asks: "Turn this into evolution material?"
             User consent → structured sample (question + evidence + correction + artifact).
2. ACCUMULATE Samples pool in your MySQL + storage dir; at ≥ 20 → evolution available.
3. EVOLVE    Root cause mining (user corrections vs service replies) → cleaning (anti-
             overfit) → clustering (bigram similarity + direction-conflict gate) →
             evidence collection (dogfood: service queries itself) → patch generation
             (policy layer only: rag_policy.json / domain_words.txt / SOP addendum) →
             bare-answering exam (no context, per-dimension scoring) → conservative gate
             (regression zero-tolerance + holdout test delta) → three-axis self-review
             (safety / generalization / consistency — all must pass) → auto-adopt + restart.
```

**Enable** (3 lines in evolution_config.json):

```json
{ "enabled": true, "storage_root": "D:/evidence/evolution", "mysql": { … } }
```

**Commands**:

```bash
python evolution/evo_cli.py collect --session trace.json --yes   # collect from trace
python evolution/evo_cli.py status                               # pool count + baseline
python evolution/evo_cli.py reconcile                            # force reconciliation
python evolution/evo_cli.py new-run                              # start evolution (pool ≥ 20)
python evolution/evo_cli.py step --run-id <id>                   # advance one step
python evolution/evo_cli.py report --run-id <id>                 # full report
python evolution/evo_cli.py patrol --loop                        # scheduled patrol daemon
python evolution/evo_cli.py judge-model --model qwen2.5:7b       # hot-switch judge model
python evolution/evo_cli.py console --port 15177                 # ops web console
```

**Safety**: the evolution loop only touches the policy layer (`rag_policy.json`,
`domain_words.txt`, SOP addendum) — never the engine code. The main service is
completely unaffected by evolution failures. See [docs/EVOLUTION.zh-CN.md](./docs/EVOLUTION.zh-CN.md).

## Ops web console

```bash
python evolution/evo_cli.py console --port 15177
# browser: http://127.0.0.1:15177/
```

Shows: pool gauge, runs table, per-round delta trend chart, root cause distribution,
per-question baseline vs candidate comparison, pending task packets, judge model card
(hot-switch without restart), forced reconciliation button. Loopback-only; POST
endpoints reject browser-originated requests.

## Endpoint reference

| Endpoint | Method | Purpose |
|---|---|---|
| `/status` | GET | Branch list, sync state, RAG health, queue, providers |
| `/evidence` | GET | **Flagship**: dual-path evidence + deep dive + provenance |
| `/context` | GET | One symbol: full source + callers + callees |
| `/grep` | GET | Exact text search (git grep -F) |
| `/query` | GET | Hybrid retrieval (EN→graph, ZH→RAG auto-routing) |
| `/impact` | GET | Changed lines → affected functions (paginated) |
| `/merge-risk` | GET | Cross-branch merge risk (no actual merge) |
| `/runtime` | POST | Log/stack → exact functions + recent commits |
| `/review` | POST | Evidence pack for changed code |
| `/review/validate` | POST | Hard-verify model findings against real change lines |
| `/artifact` | GET | Build output sha256 manifest + evidenceId |
| `/binary` | POST | Ghidra decompile (overview/procedures/decompile/xrefs) |
| `/rag/search` | GET | Chinese corpus search (hybrid BM25+vector) |
| `/rag/state` | GET | Per-repo ingestion baseline and freshness |

Full list with parameters: [docs/ARCHITECTURE.zh-CN.md §22](./docs/ARCHITECTURE.zh-CN.md)

## Safety model

- **strictly read-only**: git whitelist (fetch/rev-parse/merge --ff-only/checkout --detach/diff/grep), never push/reset/clean; worktrees with local edits are skipped (your WIP is protected)
- **loopback only**: refuses to bind non-127.0.0.1; DNS-rebinding / cross-site origin checks; write endpoints reject browser-originated calls
- **secrets never in config**: config files contain `${VAR}` placeholders only; real values live in `secrets.env` (git-ignored); `/status` reports secret *sources*, never values
- **explicit branch semantics**: missing `branch` → 400, unknown → 404 with available list; the service never silently picks a branch
- **failure ≠ empty**: 409 (index building) / 503 (corpus loading) / 502 (upstream down) are distinct from 404 (truly absent)

## Project structure

```text
code-evidence-service/
├── service/               ← core daemon + RAG (deploy to <DAEMON_HOME>)
│   ├── daemon.js          ← 9999 entry point (serve/check/dry-run/once)
│   ├── lib/               ← 25 Node.js modules
│   ├── rag/               ← 9998 Python RAG + tests
│   ├── load-env.cmd       ← secrets loader for .cmd launchers
│   └── secrets-dump.js    ← secrets parsing (same rules as services)
├── config/                ← configuration templates (all placeholders)
├── skills/code-evidence/  ← AI Skill (SOP) — install to client skills dir
├── evolution/             ← self-evolution module (optional, off by default)
│   ├── lib/               ← orchestrator, collector, reconciler, segmenter,
│   │                        gate v2, leak check, clustering, patch apply,
│   │                        judge (dual-mode), patrol, adopter
│   ├── schema.sql         ← 6 evo_* MySQL tables
│   ├── evo_cli.py         ← CLI (9 commands)
│   └── console.py         ← ops web console
├── mcp/evidence-mcp.mjs   ← MCP server (deployed to daemon by installer)
├── examples/              ← mock embedding server for testing
├── docs/                  ← architecture, deploy, embedding, clients, evolution
├── install/               ← one-click installer
├── scripts/               ← secret scanner
└── test/                  ← evolution unit tests + synthetic e2e smoke
```

## Docs

| Document | Content |
|---|---|
| [Architecture & design (中文)](./docs/ARCHITECTURE.zh-CN.md) | Dual engine, srcloc line verification, RAG scoring/OOV algorithms, stall detection, security model |
| [Deploy & ops manual (中文)](./docs/DEPLOY.zh-CN.md) | Manual install route, troubleshooting table, daily ops checklist |
| [Self-evolution design](./docs/EVOLUTION.zh-CN.md) | No-harm contract, collection gates, loop pipeline, gate v2, storage model |
| [Embedding config guide](./docs/EMBEDDING.zh-CN.md) | Cloud API / local Ollama / zero-key mock |
| [Per-client integration](./docs/CLIENTS.zh-CN.md) | ZCode / Claude Code / DeepSeek Harness / Codex per-client wiring |
| [Skill SOP](./skills/code-evidence/SKILL.md) | The operating manual your AI loads |
| [Third-party notices](./THIRD-PARTY-NOTICES.md) | License boundaries (GitNexus PolyForm Noncommercial etc.) |

## Requirements

| Component | Version | Notes |
|---|---|---|
| Node.js | ≥ 24 | daemon + GitNexus CLI + MCP server |
| Python | ≥ 3.11 (3.13 tested) | RAG service (venv created by installer) |
| Git | any recent | read-only usage |
| GitNexus CLI | 1.6.12 | public npm, installed by the installer — **PolyForm Noncommercial license** (noncommercial use free; commercial use needs author consent, see [THIRD-PARTY-NOTICES.md](./THIRD-PARTY-NOTICES.md)) |
| MySQL 8.x | optional | RAG mirror/audit only — service degrades gracefully without it |
| Embedding API | any OpenAI-compatible `/embeddings` | you provide URL/model/key/dims (local Ollama works) |

## License

**AGPL-3.0-or-later** — see [LICENSE](./LICENSE). Strong copyleft by design: if you modify
this service and offer it to users over a network, Section 13 requires you to offer those
users the modified source. GitNexus is a separate npm package under its own license
(PolyForm Noncommercial — see [THIRD-PARTY-NOTICES.md](./THIRD-PARTY-NOTICES.md)).
