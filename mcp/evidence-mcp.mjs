#!/usr/bin/env node
// ============================================================================
//  Code Evidence Service — MCP stdio server (zero dependencies)
//
//  Exposes the evidence service HTTP API (default http://127.0.0.1:9999) as
//  MCP tools so any MCP-capable AI client can query code evidence directly:
//
//    evidence_status      → GET  /status
//    evidence_search      → GET  /evidence        (flagship: code graph + Chinese RAG + deep dive)
//    evidence_context     → GET  /context
//    evidence_grep        → GET  /grep
//    evidence_query       → GET  /query
//    evidence_impact      → GET  /impact
//    evidence_merge_risk  → GET  /merge-risk
//    evidence_runtime     → POST /runtime         (log/stack lines → functions)
//    evidence_review      → POST /review          (evidence pack for changed code)
//    evidence_rag_search  → GET  /rag/search      (Chinese corpus search)
//    evidence_artifact    → GET  /artifact        (build output sha256 manifest)
//
//  READ-ONLY BY DESIGN: mutating endpoints (/sync, /reindex, /rag/ingest,
//  /profile) are deliberately NOT exposed. The index is maintained by the
//  daemon itself.
//
//  Environment:
//    EVIDENCE_BASE_URL   default http://127.0.0.1:9999
//    EVIDENCE_TIMEOUT_MS default 120000 (the /binary Ghidra path can take ~180s; not exposed here)
//
//  Client config example:
//    { "mcpServers": { "code-evidence": {
//        "command": "node", "args": ["/path/to/mcp/evidence-mcp.mjs"],
//        "env": { "EVIDENCE_BASE_URL": "http://127.0.0.1:9999" } } } }
// ============================================================================
import process from 'node:process';
import { EOL } from 'node:os';

const BASE = (process.env.EVIDENCE_BASE_URL || 'http://127.0.0.1:9999').replace(/\/+$/, '');
const configuredTimeout = Number(process.env.EVIDENCE_TIMEOUT_MS);
const TIMEOUT_MS = Number.isFinite(configuredTimeout) && configuredTimeout > 0 ? configuredTimeout : 120000;
const MAX_OUT = 50000; // keep MCP responses context-friendly; evidence service already bounds most payloads

function j(o) { return JSON.stringify(o); }
function out(o) { process.stdout.write(j(o) + EOL); }
function errLog(msg) { process.stderr.write(`[evidence-mcp] ${msg}${EOL}`); }

// ---------- HTTP ----------
async function callApi(method, urlPath, { query = {}, body = null, timeoutMs = TIMEOUT_MS } = {}) {
  const u = new URL(BASE + urlPath);
  for (const [k, v] of Object.entries(query)) {
    if (v !== undefined && v !== null && v !== '') u.searchParams.set(k, String(v));
  }
  const ctrl = new AbortController();
  const t = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    let resp;
    try {
      resp = await fetch(u, {
        method,
        headers: body ? { 'content-type': 'application/json' } : undefined,
        body: body ? JSON.stringify(body) : undefined,
        signal: ctrl.signal,
      });
    } catch (e) {
      if (e.name === 'AbortError') throw new Error('evidence service timed out after ' + timeoutMs + 'ms (tune EVIDENCE_TIMEOUT_MS; /evidence can take 5-30s)');
      throw new Error('cannot reach evidence service at ' + BASE + ': ' + e.message);
    }
    const text = await resp.text();
    let parsed = null;
    try { parsed = JSON.parse(text); } catch { parsed = text; }
    return { status: resp.status, ok: resp.ok, json: parsed, text };
  } finally { clearTimeout(t); }
}

function trimResult(obj) {
  let s = typeof obj === 'string' ? obj : j(obj, null, 2);
  if (s.length > MAX_OUT) s = s.slice(0, MAX_OUT) + `\n…[truncated ${s.length - MAX_OUT} chars — narrow the query or use HTTP directly]`;
  return { content: [{ type: 'text', text: s }] };
}

function requireBranch(args) {
  const b = (args?.branch || '').trim();
  if (!b) throw new Error("missing required parameter 'branch' — the service refuses to silently pick a branch");
  return b;
}

function apiFail(r) {
  const body = typeof r.json === 'string' ? r.json : j(r.json);
  const hint = { 400: 'fix parameters, do not retry as-is', 404: 'branch/symbol really does not exist', 409: 'index building or worktree syncing — retry the SAME request later', 502: 'gitnexus/RAG call failed — retry later, this is NOT "no results"', 503: 'RAG corpus loading — wait 1-2 min, retry the same query', 504: 'RAG timeout — retry later' }[r.status] || '';
  return trimResult({ error: `HTTP ${r.status}`, hint, body: body.slice(0, 4000) });
}

// ---------- tool definitions ----------
const TOOLS = [
  {
    name: 'evidence_status',
    description: 'Service health: per-branch sync state (indexedCommit vs remoteCommit, needsSync, queue, errors) and RAG corpus state (stale/baseline). Call first to learn which branches exist and whether the index is fresh.',
    inputSchema: { type: 'object', properties: {}, additionalProperties: false },
    run: async () => callApi('GET', '/status'),
  },
  {
    name: 'evidence_search',
    description: 'FLAGSHIP. Dual-path code evidence for one branch+query: code-graph symbol hits (file:line, verified), Chinese comment/doc RAG hits, deep dive with full source + callers/callees for top symbols, file aggregation, provenance (indexed commit). Start every analysis here. Query with business-concept words, not run-ids; try both Chinese and English.',
    inputSchema: {
      type: 'object',
      required: ['branch', 'q'],
      properties: {
        branch: { type: 'string', description: 'remote branch name or index alias (required)' },
        q: { type: 'string', description: 'business-concept query, e.g. "轮次 测评 阶段门禁" or "round evaluation gate"' },
      },
      additionalProperties: false,
    },
    run: async (a) => callApi('GET', '/evidence', { query: { branch: requireBranch(a), q: a.q } }),
  },
  {
    name: 'evidence_context',
    description: 'One symbol, full view: complete source from disk + callers + callees (lines verified against disk).',
    inputSchema: {
      type: 'object', required: ['branch', 'name'],
      properties: { branch: { type: 'string' }, name: { type: 'string', description: 'function/class name' }, file: { type: 'string', description: 'optional file hint to disambiguate' } },
      additionalProperties: false,
    },
    run: async (a) => callApi('GET', '/context', { query: { branch: requireBranch(a), name: a.name, file: a.file } }),
  },
  {
    name: 'evidence_grep',
    description: 'Exact verbatim text search in code (git grep -F based). Use for error messages / string literals. Returns file:line:content.',
    inputSchema: {
      type: 'object', required: ['branch', 'q'],
      properties: { branch: { type: 'string' }, q: { type: 'string' }, path: { type: 'string', description: 'optional path prefix filter' } },
      additionalProperties: false,
    },
    run: async (a) => callApi('GET', '/grep', { query: { branch: requireBranch(a), q: a.q, path: a.path } }),
  },
  {
    name: 'evidence_query',
    description: 'Hybrid retrieval: English/symbol queries route to the code graph, Chinese routes to the RAG corpus. Prefer evidence_search for full dual-path evidence.',
    inputSchema: {
      type: 'object', required: ['branch', 'q'],
      properties: { branch: { type: 'string' }, q: { type: 'string' } },
      additionalProperties: false,
    },
    run: async (a) => callApi('GET', '/query', { query: { branch: requireBranch(a), q: a.q } }),
  },
  {
    name: 'evidence_impact',
    description: 'Changed lines (base..HEAD) mapped to the functions they touch, with paging (offset/limit). Answers "what did this diff affect".',
    inputSchema: {
      type: 'object', required: ['branch'],
      properties: { branch: { type: 'string' }, base: { type: 'string', description: 'base ref, default origin/main style' }, offset: { type: 'number' }, limit: { type: 'number' } },
      additionalProperties: false,
    },
    run: async (a) => callApi('GET', '/impact', { query: { branch: requireBranch(a), base: a.base, offset: a.offset, limit: a.limit } }),
  },
  {
    name: 'evidence_merge_risk',
    description: 'Cross-branch merge risk WITHOUT merging: both-side changed files, line-range overlap prediction, authoritative git merge-tree conflict list, conflict blocks, functions touched by conflicts.',
    inputSchema: {
      type: 'object', required: ['branch', 'branch2'],
      properties: { branch: { type: 'string' }, branch2: { type: 'string' } },
      additionalProperties: false,
    },
    run: async (a) => {
      if (!a?.branch2) throw new Error("missing required parameter 'branch2'");
      return callApi('GET', '/merge-risk', { query: { branch: requireBranch(a), branch2: a.branch2 } });
    },
  },
  {
    name: 'evidence_runtime',
    description: 'Paste a log/stack trace; each "file:line" frame is resolved to the exact function on disk + recent commits touching it. Works even while the index is rebuilding.',
    inputSchema: {
      type: 'object', required: ['branch', 'log'],
      properties: { branch: { type: 'string' }, log: { type: 'string', description: 'log/stack text (max 5MB)' } },
      additionalProperties: false,
    },
    run: async (a) => {
      if (typeof a.log === 'string' && a.log.length > 5_000_000) throw new Error('log exceeds the 5MB service limit — truncate before sending');
      return callApi('POST', '/runtime', { body: { branch: requireBranch(a), log: a.log } });
    },
  },
  {
    name: 'evidence_review',
    description: 'Review evidence pack for branch changes (no model calls): changed files, changed lines, changed symbols, head commit. Pair with /review semantics; validate model findings via evidence_review validate=false flow in HTTP if needed.',
    inputSchema: {
      type: 'object', required: ['branch'],
      properties: { branch: { type: 'string' }, base: { type: 'string' } },
      additionalProperties: false,
    },
    run: async (a) => callApi('POST', '/review', { body: { branch: requireBranch(a), base: a.base } }),
  },
  {
    name: 'evidence_rag_search',
    description: 'Direct Chinese-corpus search (comments/docstrings/markdown/pdf/docx chunks), hybrid BM25+vector with OOV salvage. Read rag.status first: loading/unreachable means empty docs ≠ "not present".',
    inputSchema: {
      type: 'object', required: ['repo', 'q'],
      properties: { repo: { type: 'string', description: 'index alias (the /rag repo name)' }, q: { type: 'string' }, top_k: { type: 'number' }, mode: { type: 'string', description: 'hybrid | exact' }, raw: { type: 'string', description: '"1" to bypass relevance filtering (calibration/debug)' } },
      additionalProperties: false,
    },
    run: async (a) => {
      if (!a?.repo) throw new Error("missing required parameter 'repo' (index alias)");
      if (!a?.q) throw new Error("missing required parameter 'q'");
      return callApi('GET', '/rag/search', { query: { repo: a.repo, q: a.q, top_k: a.top_k, mode: a.mode, raw: a.raw } });
    },
  },
  {
    name: 'evidence_artifact',
    description: 'Build-output evidence: sha256 manifest of dist/installer/dir contents (whitelisted paths only), with evidenceId — pairs with evidence_search to link source commit ↔ artifact.',
    inputSchema: {
      type: 'object', required: ['branch', 'path'],
      properties: { branch: { type: 'string' }, path: { type: 'string', description: 'path inside the branch worktree or whitelisted artifact root' } },
      additionalProperties: false,
    },
    run: async (a) => callApi('GET', '/artifact', { query: { branch: requireBranch(a), path: a.path } }),
  },
];

// ---------- dispatch ----------
async function callTool(name, args) {
  const t = TOOLS.find((x) => x.name === name);
  if (!t) throw new Error(`unknown tool: ${name}`);
  const r = await t.run(args || {});
  if (!r.ok) return apiFail(r);
  return trimResult(r.json);
}

// ---------- stdio JSON-RPC loop ----------
const HANDLERS = {
  initialize: (p) => ({
    protocolVersion: p?.protocolVersion || '2024-11-05',
    capabilities: { tools: {} },
    serverInfo: { name: 'code-evidence', version: '1.0.0' },
  }),
  ping: () => ({}),
  'tools/list': () => ({ tools: TOOLS.map(({ name, description, inputSchema }) => ({ name, description, inputSchema })) }),
  'tools/call': async (p) => {
    if (!TOOLS.some((t) => t.name === p?.name)) {
      return { error: { code: -32602, message: 'unknown tool: ' + p?.name } };
    }
    try {
      const content = await callTool(p?.name, p?.arguments);
      return { content: content.content, isError: false };
    } catch (e) {
      return { content: [{ type: 'text', text: `error: ${e.message}` }], isError: true };
    }
  },
};

let buf = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', (chunk) => {
  buf += chunk;
  let idx;
  while ((idx = buf.indexOf('\n')) >= 0) {
    const line = buf.slice(0, idx).trim();
    buf = buf.slice(idx + 1);
    if (!line) continue;
    let msg;
    try { msg = JSON.parse(line); } catch { errLog(`bad json line ignored`); continue; }
    const { id, method, params } = msg;
    if (id === undefined || (typeof method === 'string' && method.startsWith('notifications/'))) continue;
    const handler = HANDLERS[method];
    if (!handler) { out({ jsonrpc: '2.0', id, error: { code: -32601, message: `method not found: ${method}` } }); continue; }
    Promise.resolve(handler(params))
      .then((result) => out({ jsonrpc: '2.0', id, result }))
      .catch((e) => out({ jsonrpc: '2.0', id, error: { code: -32603, message: e.message } }));
  }
});
process.stdin.on('end', () => process.exit(0));
errLog(`code-evidence MCP up → ${BASE} (read-only tools: ${TOOLS.length})`);
