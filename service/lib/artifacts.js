// 产物 / 二进制证据：把 rea（Reverse Engineer Anything）作为 9999 的「产物侧」证据源。
//
// 为什么需要：9999 的 GitNexus + RAG 只能索引**源码**。发布出去的 dist/min.js、编译产物
// exe/dll、安装包，在 9999 里是盲区。rea 的静态解析（inspect-artifact）与 Ghidra（analyze/
// decompile/list-procedures）正好补这一段，并且它自己也产出 evidence_id，能和 9999 的
// 「分支 + 路径:行号」拼成一条可追溯的证据链。
//
// 安全边界：
//   - 只允许分析**已配置工作区**（branches[].worktree）与 rea.artifactRoots 白名单内的路径；
//     解析符号链接后仍在白名单内（防止 .. 与链接逃逸）；
//   - 拒绝 .git 内部路径；
//   - 只读：inspect/analyze/decompile/list-procedures 都不改目标文件；
//   - 超时、输出上限、失败原因都如实上报（不把「跑不了」说成「没有」）。
'use strict';

const fs = require('fs');
const path = require('path');
const { execFile } = require('child_process');
const { resolveBranch } = require('./branch');

const MAX_FILES = 500;          // 清单最多返回多少个文件
const MAX_BUFFER = 64 * 1024 * 1024;
const DEFAULT_INSPECT_TIMEOUT = 60;   // 秒（静态解析，实测 ~2s）
const DEFAULT_BINARY_TIMEOUT = 180;   // 秒（Ghidra 启动 + 分析，实测 ~20s/次）

const inspectCache = new Map();  // `${abs}|${mtime}|${size}` -> { at, value }
const binaryCache = new Map();   // `${abs}|${mtime}|${action}|${proc}` -> { at, value }

function reaCfg(cfg) {
  return (cfg && cfg.rea) || null;
}

// 纯函数：把路径规范化成白名单内的绝对路径；不合法返回 { error }。
// realpath 之后再比对前缀，避免 `..` 与符号链接逃逸。
function resolveArtifactPath(cfg, branchRef, p) {
  const r = reaCfg(cfg);
  const b = resolveBranch(cfg, branchRef);
  if (!b) return { error: `未知分支: ${branchRef}` };
  if (!p || !String(p).trim()) return { error: '缺少 path' };
  const raw = String(p).trim();
  const cand = path.isAbsolute(raw) ? raw : path.join(b.worktree, raw);
  let abs;
  try {
    abs = fs.realpathSync(cand);
  } catch {
    return { error: `路径不存在或不可读: ${raw}` };
  }
  const roots = [b.worktree, ...((r && r.artifactRoots) || [])]
    .filter(Boolean)
    .map((x) => {
      try { return fs.realpathSync(x); } catch { return null; }
    })
    .filter(Boolean);
  const inside = roots.some((root) => {
    const rel = path.relative(root, abs);
    return rel && !rel.startsWith('..') && !path.isAbsolute(rel);
  });
  if (!inside) {
    return { error: `路径不在允许范围内（只允许分支工作区与 artifactRoots）: ${abs}` };
  }
  if (/(^|[\\/])\.git([\\/]|$)/i.test(abs)) return { error: '拒绝访问 .git 目录' };
  return { abs, branch: b };
}

// provider 可用性（只做文件存在性检查，不启动进程；供 /status 与端点前置判断）。
function reaAvailability(cfg) {
  const r = reaCfg(cfg);
  if (!r) return { configured: false, available: false, reason: 'branches.json 未配置 rea 段' };
  const missing = [];
  if (!r.nodeExe || !fs.existsSync(r.nodeExe)) missing.push('nodeExe');
  if (!r.cli || !fs.existsSync(r.cli)) missing.push('cli');
  const ghidra = { configured: false, available: false, version: null, installDir: r.ghidraInstallDir || null };
  if (r.ghidraInstallDir) {
    ghidra.configured = true;
    const props = path.join(r.ghidraInstallDir, 'Ghidra', 'application.properties');
    const headless = path.join(r.ghidraInstallDir, 'support', 'analyzeHeadless.bat');
    ghidra.available = fs.existsSync(props) && fs.existsSync(headless);
    try {
      const m = /^application\.version=(.+)$/m.exec(fs.readFileSync(props, 'utf8'));
      if (m) ghidra.version = m[1].trim();
    } catch { /* 读不到就只报 available=false */ }
  }
  return { configured: true, available: missing.length === 0, missing, ghidra, tempDir: r.tempDir || null };
}

// 启动一次 rea CLI。返回 { ok, json, code, error, stderr }。
function runRea(cfg, args, timeoutSeconds) {
  const r = reaCfg(cfg);
  if (!r) return Promise.resolve({ ok: false, json: null, error: '未配置 rea' });
  const env = { ...process.env };
  if (r.tempDir) { env.TEMP = r.tempDir; env.TMP = r.tempDir; }
  if (r.ghidraInstallDir) env.GHIDRA_INSTALL_DIR = r.ghidraInstallDir;
  if (r.javaHome) {
    env.JAVA_HOME = r.javaHome;
    env.PATH = path.join(r.javaHome, 'bin') + path.delimiter + (env.PATH || '');
  }
  const timeoutMs = Math.max(5, Number(timeoutSeconds) || DEFAULT_INSPECT_TIMEOUT) * 1000;
  return new Promise((resolve) => {
    execFile(r.nodeExe, [r.cli, ...args], {
      timeout: timeoutMs,
      maxBuffer: MAX_BUFFER,
      windowsHide: true,
      encoding: 'utf8',
      env,
    }, (err, stdout, stderr) => {
      const text = String(stdout || '').trim();
      let json = null;
      if (text) {
        try { json = JSON.parse(text); } catch { json = null; }
      }
      if (err) {
        const timedOut = !!err.killed;
        resolve({
          ok: false,
          json,
          code: typeof err.code === 'number' ? err.code : 1,
          error: timedOut ? `rea 超时（>${Math.round(timeoutMs / 1000)}s）` : err.message,
          stderr: String(stderr || '').slice(-800),
        });
        return;
      }
      if (!json) {
        resolve({ ok: false, json: null, code: 0, error: 'rea 输出不是 JSON', stderr: String(stderr || '').slice(-800) });
        return;
      }
      resolve({ ok: true, json, code: 0, error: null, stderr: String(stderr || '').slice(-800) });
    });
  });
}

// 纯函数：把 inspect-artifact 的完整证据压成「文件清单 + 统计」，便于直接引用。
// 结构来源：normalized_result.substeps[0].evidence.normalized_result.{manifest,nodes,occurrences}
function normalizeInspect(json) {
  const nr = (json && json.normalized_result) || {};
  const sub = (nr.substeps || [])[0] || {};
  const inner = (sub.evidence && sub.evidence.normalized_result) || {};
  const manifest = inner.manifest || {};
  const nodes = new Map((inner.nodes || []).map((n) => [n.artifact_id, n]));
  const files = [];
  const kinds = {};
  let bytes = 0;
  for (const occ of inner.occurrences || []) {
    if (occ.entry_kind === 'directory') continue;
    const node = nodes.get(occ.artifact_id) || {};
    const size = Number.isFinite(occ.declared_size) ? occ.declared_size : (node.size || 0);
    const fmt = occ.artifact_format || node.format || null;
    const item = {
      path: occ.logical_path,
      size,
      sha256: node.sha256 || null,
      kind: fmt,
    };
    files.push(item);
    bytes += size || 0;
    if (fmt) kinds[fmt] = (kinds[fmt] || 0) + 1;
  }
  files.sort((a, b) => String(a.path).localeCompare(String(b.path)));
  const subject = ((json && json.subject) || {}).identity || {};
  return {
    evidenceId: json && json.evidence_id,
    subject: {
      path: subject.local_path || null,
      kind: subject.kind || null,
      format: subject.format || null,
      sha256: subject.sha256 || null,
      algorithm: subject.algorithm || null,
    },
    counts: {
      files: files.length,
      occurrences: manifest.occurrence_count ?? null,
      nodes: manifest.node_count ?? null,
      edges: manifest.edge_count ?? null,
      bytes,
    },
    kinds,
    files: files.slice(0, MAX_FILES),
    filesTruncated: files.length > MAX_FILES,
    coverage: inner.coverage || null,
    limitations: (json && json.limitations) || [],
  };
}

// 纯函数：analyze 的概览。
function normalizeOverview(json) {
  const nr = (json && json.normalized_result) || {};
  const prof = ((json && json.analysis_profile) || {});
  const upstream = (prof.parameters && prof.parameters.upstream_analysis_profile) || {};
  return {
    evidenceId: json && json.evidence_id,
    provider: upstream.provider || null,
    imageBase: nr.image_base || null,
    segments: (nr.segments || []).map((s) => ({ name: s.name, start: s.start, end: s.end, length: s.length })),
    procedureCount: nr.procedure_count ?? null,
    stringCount: nr.string_count ?? null,
    coverage: nr.inventory_coverage || null,
    limitations: (json && json.limitations) || [],
  };
}

// 纯函数：list-procedures 的列表。
function normalizeProcedures(json) {
  const nr = (json && json.normalized_result) || [];
  const list = Array.isArray(nr) ? nr : [];
  return {
    evidenceId: json && json.evidence_id,
    count: list.length,
    procedures: list.map((p) => ({
      address: p.address || null,
      name: p.value || null,
      external: !!(p.procedure && p.procedure.external),
      thunk: !!(p.procedure && p.procedure.thunk),
    })),
  };
}

// 纯函数：decompile 的伪代码（normalized_result 是字符串）。
function normalizeDecompile(json, procedure) {
  return {
    evidenceId: json && json.evidence_id,
    procedure: procedure || null,
    code: typeof (json && json.normalized_result) === 'string' ? json.normalized_result : null,
    confidence: (json && json.confidence) || null,
    limitations: (json && json.limitations) || [],
  };
}

function cacheGet(map, key, ttlSeconds, now = Date.now()) {
  const hit = map.get(key);
  if (!hit) return null;
  if (now - hit.at > ttlSeconds * 1000) { map.delete(key); return null; }
  return hit.value;
}

function cachePut(map, key, value, now = Date.now(), cap = 64) {
  if (map.size > cap) map.clear();
  map.set(key, { at: now, value });
}

function statKey(abs) {
  try {
    const st = fs.statSync(abs);
    return `${abs}|${st.mtimeMs}|${st.size}`;
  } catch {
    return `${abs}|?`;
  }
}

// 对外：产物清单（静态，不启 Ghidra）。
async function inspectArtifact(cfg, branchRef, p, opts = {}) {
  const avail = reaAvailability(cfg);
  if (!avail.available) {
    return { __http: 503, error: `产物分析不可用（rea 未就绪${avail.missing ? '：缺少 ' + avail.missing.join(', ') : ''}）`, detail: avail.reason || null };
  }
  const t = resolveArtifactPath(cfg, branchRef, p);
  if (t.error) return { __http: 404, error: t.error };
  const r = reaCfg(cfg);
  const ttl = Number(opts.cacheSeconds || r.artifactCacheSeconds || 300);
  const key = statKey(t.abs);
  const cached = cacheGet(inspectCache, key, ttl);
  if (cached) return { ...cached, cached: true, branch: t.branch.branch };
  const res = await runRea(cfg, ['inspect-artifact', t.abs, '--detail', 'complete', '--json', '--no-retain'],
    r.inspectTimeoutSeconds || DEFAULT_INSPECT_TIMEOUT);
  if (!res.ok || !res.json) {
    return { __http: 502, error: `产物分析失败（不是「没有内容」）：${res.error || '无输出'}`, branch: t.branch.branch, path: t.abs, detail: res.stderr || null };
  }
  const value = normalizeInspect(res.json);
  cachePut(inspectCache, key, value);
  return { branch: t.branch.branch, path: t.abs, ...value };
}

// 对外：Ghidra 三类操作（overview / procedures / decompile）。慢，单独缓存。
async function analyzeBinary(cfg, branchRef, p, action, opts = {}) {
  const avail = reaAvailability(cfg);
  if (!avail.available) {
    return { __http: 503, error: `二进制分析不可用（rea 未就绪${avail.missing ? '：缺少 ' + avail.missing.join(', ') : ''}）` };
  }
  if (!avail.ghidra.available) {
    return { __http: 503, error: '二进制深度分析不可用：Ghidra provider 未就绪（检查 rea.ghidraInstallDir）' };
  }
  const t = resolveArtifactPath(cfg, branchRef, p);
  if (t.error) return { __http: 404, error: t.error };
  const r = reaCfg(cfg);
  const ttl = Number(opts.cacheSeconds || r.binaryCacheSeconds || 600);
  const proc = opts.procedure ? String(opts.procedure) : '';
  const key = `${statKey(t.abs)}|${action}|${proc}`;
  const cached = cacheGet(binaryCache, key, ttl);
  if (cached) return { ...cached, cached: true, branch: t.branch.branch };

  let args;
  if (action === 'overview') args = ['analyze', t.abs, '--json', '--no-retain'];
  else if (action === 'procedures') args = ['list-procedures', t.abs, '--json', '--no-retain'];
  else if (action === 'decompile') {
    if (!proc) return { __http: 400, error: '缺少 procedure（函数名或地址）' };
    args = ['decompile', t.abs, '--procedure', proc, '--json', '--no-retain'];
  } else if (action === 'xrefs') {
    if (!proc) return { __http: 400, error: '缺少 procedure（函数名或地址）' };
    args = ['xrefs', t.abs, '--procedure', proc, '--json', '--no-retain'];
  } else {
    return { __http: 400, error: `未知 action: ${action}（可用 overview / procedures / decompile / xrefs）` };
  }

  const res = await runRea(cfg, args, r.binaryTimeoutSeconds || DEFAULT_BINARY_TIMEOUT);
  if (!res.ok || !res.json) {
    return { __http: 502, error: `二进制分析失败（不是「没有这个函数」）：${res.error || '无输出'}`, branch: t.branch.branch, path: t.abs, detail: res.stderr || null };
  }
  let value;
  if (action === 'overview') value = normalizeOverview(res.json);
  else if (action === 'procedures') value = normalizeProcedures(res.json);
  else if (action === 'decompile') value = normalizeDecompile(res.json, proc);
  else value = { evidenceId: res.json.evidence_id, procedure: proc, references: res.json.normalized_result || null, limitations: res.json.limitations || [] };
  cachePut(binaryCache, key, value);
  return { branch: t.branch.branch, path: t.abs, action, ...value };
}

function clearCaches() {
  inspectCache.clear();
  binaryCache.clear();
}

module.exports = {
  inspectArtifact,
  analyzeBinary,
  reaAvailability,
  resolveArtifactPath,
  normalizeInspect,
  normalizeOverview,
  normalizeProcedures,
  normalizeDecompile,
  clearCaches,
  MAX_FILES,
};
