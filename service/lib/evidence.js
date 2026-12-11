// 统一证据：一次查询同时取 GitNexus（代码结构）+ RAG（中文文档/注释），合并成一份证据包。
'use strict';

const { gnxQuery, gnxContextResolved } = require('./branch');
const { ragSearch } = require('./rag');
const { verifySymbolLines, fillCallLines, readLines, scanAll, encloseLine, isSourceFile } = require('./srcloc');
const fs = require('fs');
const path = require('path');

// 索引真正建立的时刻（索引目录元数据里的 indexedAt）；读不到返回 null。
function indexBuiltAt(b) {
  try {
    const meta = JSON.parse(fs.readFileSync(path.join(b.storage, 'gitnexus.json'), 'utf8'));
    return typeof meta.indexedAt === 'string' ? meta.indexedAt : null;
  } catch {
    return null;
  }
}

const DEEP_LIMIT = 4;
const DOC_DEEP_LIMIT = 3; // docs 命中文件最多下钻这么多（避免 /evidence 越来越慢）
const MAX_CONTENT_CHARS = 8000; // 单个下钻符号返回的源码上限；超过则截断并明确标注
const LINE_FLAGS = ['lineVerified', 'lineCorrected', 'lineAmbiguous', 'lineUnverified', 'lineFormFallback'];

// 文件是不是测试：目录段 test/ 或 tests/（任意层级，大小写不敏感）；或文件名是 test_*.py / *_test.py / *.test.* / *.spec.*。
// 注意：test_.*\.py 这类不带文件名锚点的写法会把 fixed_test_models.py、test_utils/ 里的生产模块误判成测试——
// 独立复检实测 app/evaluation/datasets/fixed_test_models.py（WP-09 的 EvalCase/DatasetSnapshot dataclass）因此被误标。
// 所以只认「文件名」开头/结尾，且 test_/_test 区分大小写（TEST_CASE.py 这种大写常量文件不是测试）。
function isTestPath(p) {
  const s = String(p || '').replace(/\\/g, '/');
  if (/(^|\/)tests?(\/|$)/i.test(s)) return true;
  const base = s.split('/').pop() || '';
  return /^test_/.test(base) || /_test\.py$/.test(base) || /\.(test|spec)\./i.test(base);
}

const pickFlags = (d) => {
  const o = {};
  for (const f of LINE_FLAGS) if (d && d[f] !== undefined) o[f] = !!d[f];
  return o;
};

const FLAG_TEXT = {
  lineCorrected: '（行号已按源码修正）',
  lineAmbiguous: '（同文件多处同名，位置待确认）',
  lineUnverified: '（未经核对：源码扫描没认出这个定义，行号来自索引）',
};

// RAG 这一路的状态：AI 窗口必须能区分「语料里确实没有」和「RAG 还没加载完 / 停了 / 落后于分支」。
// 旧版只回一条「RAG 部分失败」的 note，调用方很容易把「加载中」读成「没有中文文档」。
function ragHealth(rag) {
  if (!rag) return { status: 'unreachable', error: 'RAG 未返回' };
  if (rag.error) {
    const loading = rag.loading === true || rag.__status === 503;
    const unreachable = !!rag.__http || /^RAG (不可达|超时)/.test(String(rag.error));
    return { status: loading ? 'loading' : unreachable ? 'unreachable' : 'error', error: rag.error };
  }
  const f = rag.freshness || {};
  const h = { status: 'ok', baseline: f.baseline || null, head: f.head || null, stale: !!f.stale };
  if (rag.vectorError) h.vectorError = rag.vectorError;
  if (Array.isArray(rag.terms)) h.terms = rag.terms;
  // RAG 自己给空结果的原因（「查询词里没有可用于检索的词」/「没有足够相关的结果」）：原样带出去
  if (rag.note && !(rag.results && rag.results.length)) h.note = rag.note;
  return h;
}

function ragNotes(h) {
  const out = [];
  if (h.status === 'loading') {
    out.push(`RAG 语料还在加载：稍后（通常 1~2 分钟）用同一条查询重试，不要换词，也不要据此下「没有中文文档」的结论（${h.error}）`);
  } else if (h.status === 'unreachable') {
    out.push(`RAG 服务不可达：本次只有 GitNexus 代码结构这一路，中文文档/注释缺席；稍后重试同一条查询（${h.error}）`);
  } else if (h.status === 'error') {
    out.push(`RAG 检索失败（不是「没有结果」）：稍后重试同一条查询（${h.error}）`);
  }
  if (h.stale) out.push(`RAG 基线落后于分支：基线 ${h.baseline}，分支 HEAD ${h.head}——最新提交里的中文注释/文档可能还没进库`);
  if (h.vectorError) out.push(`RAG 向量通道失败（本次中文结果只用了 BM25 关键词）: ${h.vectorError}`);
  if (h.note) out.push(`RAG 说明：${h.note}`);
  return out;
}

// 纯函数：合并两路结果，便于单测。deep 为「下钻的源码/调用链」列表（可为空）。
function mergeEvidence(branch, query, gnx, rag, deep) {
  // 只保留带文件路径的命中：没有文件的条目生成不出「文件:行号」，对用户核对没有意义
  const defs = ((gnx && (gnx.definitions || [])) || []).filter((d) => d && d.filePath).slice(0, 20);
  const procs = ((gnx && (gnx.process_symbols || [])) || []).filter((d) => d && d.filePath).slice(0, 10);
  const processes = (gnx && (gnx.processes || [])) || [];
  const docs = ((rag && (rag.results || [])) || []).filter((r) => r && r.file).slice(0, 20);

  // 行号可信度标记原样透传（lineCorrected / lineAmbiguous / lineUnverified / lineVerified / lineFormFallback）：
  // 旧版在这里把标记丢了，上层看到的是一个「看起来确定」的行号。
  const loc = (d) => ({ file: d.filePath, line: d.startLine ?? null, endLine: d.endLine ?? null, symbol: d.name || '', kind: d.type || d.kind || d.scannedKind || '', ...(d.id ? { uid: d.id } : {}), ...pickFlags(d) });
  const code = defs.map((d) => ({ ...loc(d), source: 'code' }));
  const docHits = docs.map((r) => {
    const o = { file: r.file, line: r.line ?? null, text: r.text || '', kind: r.kind || '', score: r.score ?? null, source: 'doc' };
    if (r.exact) o.exact = true;
    if (r.weak) o.weak = true; // 只靠不高的向量相似度进来：可能是噪声，引用前先看原文
    if (Array.isArray(r.matchedTerms) && r.matchedTerms.length) o.matchedTerms = r.matchedTerms;
    return o;
  });
  const health = ragHealth(rag);

  // 按文件聚合，方便 AI 一眼看到「同一文件既有代码符号又有中文文档」
  const byFile = new Map();
  for (const c of code) {
    if (!byFile.has(c.file)) byFile.set(c.file, { file: c.file, code: [], docs: [] });
    byFile.get(c.file).code.push({ line: c.line, endLine: c.endLine, symbol: c.symbol, kind: c.kind, ...pickFlags(c) });
  }
  for (const d of docHits) {
    if (!byFile.has(d.file)) byFile.set(d.file, { file: d.file, code: [], docs: [] });
    byFile.get(d.file).docs.push({ line: d.line, text: d.text, kind: d.kind, score: d.score, ...(d.weak ? { weak: true } : {}) });
  }
  const files = [...byFile.values()].slice(0, 20);

  const mark = (c) => (c.lineCorrected ? FLAG_TEXT.lineCorrected : '') + (c.lineAmbiguous ? FLAG_TEXT.lineAmbiguous : '') + (c.lineUnverified ? FLAG_TEXT.lineUnverified : '');
  const unverified = code.filter((c) => c.lineUnverified).length
    + procs.filter((p) => p.lineUnverified || p.lineTrusted === false).length
    + (deep || []).filter((x) => x && x.lineUnverified).length
    // 调用方 / 被调方的 line=null：源码里没找到同名定义，这个位置给不出来
    + (deep || []).reduce((n, x) => n + [...(x.callers || []), ...(x.callees || [])].filter((c) => c.line == null).length, 0);
  // 只要出现了任何一个行号标记，就在 notes 里附上标记的解释（以前漏了「只有 lineFormFallback」的情况）
  const anyLineWork = code.some((c) => c.lineCorrected || c.lineAmbiguous || c.lineUnverified || c.lineFormFallback)
    || (deep || []).some((x) => x && (x.lineCorrected || x.lineAmbiguous || x.lineUnverified));

  return {
    branch,
    query,
    code: {
      definitions: code,
      processSymbols: procs,
      processes: processes.slice(0, 5),
      status: gnx && gnx.error ? 'error' : 'ok',
      ...(gnx && gnx.error ? { error: gnx.error } : {}),
    },
    docs: docHits,
    deep: deep || [], // 下钻的源码 + 调用链（top 符号）
    files,
    rag: health,
    // 摘要只列拿得到行号的条目（文件伪符号没有行号，列出来只会误导）
    evidence: [
      ...code.filter((c) => c.line != null).slice(0, 10).map((c) => `[图] ${c.file}:${c.line} ${c.symbol}${mark(c)}`),
      ...(deep || []).filter((x) => x && x.file && x.line).slice(0, 6).map((x) => x.viaDoc
        ? `[源码] ${x.file}:${x.line}-${x.endLine ?? x.line} ${x.symbol}（由 docs 命中 ${x.file}:${x.docLine} 的所在定义）`
        : `[源码] ${x.file}:${x.line}${x.endLine ? `-${x.endLine}` : ''} ${x.symbol}（调用方 ${x.callersTotal ?? x.callers.length} / 被调 ${x.calleesTotal ?? x.callees.length}）${mark(x)}`),
      ...docHits.filter((d) => !d.weak).slice(0, 10).map((d) => `[文档] ${d.file}:${d.line} ${String(d.text).slice(0, 60)}`),
    ],
    notes: [
      'code 来自 GitNexus（符号/调用/执行流）；docs 来自 RAG（中文文档/注释/PDF/DOCX）；deep 是 top 符号的完整源码+调用链。',
      'rag.status=ok 且 docs 为空 = 语料里确实没有相关中文内容；rag.status=loading/unreachable/error 时 docs 为空不代表没有。',
      'deep[].contentTruncated=true 时内容不全，精确引用请直接读文件 line-endLine。',
      'deep[].callers/callees 是静态索引里的直接引用边，每个带 isTest（true=测试文件）；callersTotal/calleesTotal 是完整条数，超过 8 条只列前 8。importers 是「谁 import 了它」，不是调用方，单独列出。经 Temporal / DI / 消息队列等框架动态派发的调用方不会出现在静态边里，此时看 processes 或运行时日志。',
      unverified
        ? `有 ${unverified} 个位置的行号未经核对（lineUnverified，或调用方 / 被调方的 line=null：源码扫描没认出这个定义，行号来自索引），其余已按磁盘源码核对。`
          + (anyLineWork ? ' 标记：lineCorrected=索引位置过期、已按磁盘源码修正；lineAmbiguous=同文件多处同名、需人工确认；lineFormFallback=GitNexus 标成函数但源码里是同名的常量定义、已按常量定位。' : '')
        : '返回的全部行号已按磁盘源码核对。' + (anyLineWork ? ' 标记：lineCorrected=索引位置过期、已按磁盘源码修正；lineAmbiguous=同文件多处同名、需人工确认；lineFormFallback=GitNexus 标成函数但源码里是同名的常量定义（行号已核对）。' : ''),
      gnx && gnx.error ? `GitNexus 部分失败（不是「没有这个符号」）: ${gnx.error}` : null,
      ...ragNotes(health),
    ].filter(Boolean),
  };
}

// 下钻对象的选择：优先「函数 / 方法 / 类」且不在测试文件里。
// 旧版直接取前 3 个 definition，常选中测试函数或属性/变量，deep[] 里没有可用的源码。
// kind 字段：query 结果里是 `type`（TitleCase）或 `scannedKind`（小写 srcloc 形式，Python 函数是 'def'），没有 `kind`；
// 统一转小写再比较，否则 +2/-1 的排序全部失效（独立复检实测因此 deep[] 选错了符号）。
const DEEP_KINDS = new Set(['function', 'method', 'class', 'def']);
function pickDeepCandidates(defs, limit) {
  const list = (defs || []).filter((d) => d && d.filePath && d.name);
  const rank = (d) => {
    const kind = String(d.type || d.kind || d.scannedKind || '').toLowerCase();
    const fp = String(d.filePath || '');
    let score = 0;
    if (DEEP_KINDS.has(kind)) score += 2;
    if (isTestPath(fp)) score -= 3; // 与 isTestPath 同一套测试判断（含 *.spec.*）
    if (kind === 'variable' || kind === 'property' || kind === 'const') score -= 1;
    return score;
  };
  // 稳定排序：保持原有相关度顺序，只在同分时靠前
  return list.map((d, i) => ({ d, i, s: rank(d) })).sort((a, b) => b.s - a.s || a.i - b.i).slice(0, limit).map((x) => x.d);
}

// 从磁盘读 [line, endLine] 的真实源码。GitNexus 留存的 content 是索引建立时的文本（换行可能被压成空格、
// 且随增量分析可能过期），而用户要拿行号去核对——所以以磁盘为准，并带上真实行号。
function diskContent(worktree, file, line, endLine) {
  const got = readLines(worktree, file);
  const lines = got && (got.raw || got); // .vue 的 readLines 只留 <script>：给用户看的必须是原文
  if (!lines || !Number.isInteger(line) || line < 1 || line > lines.length) return null;
  const to = Math.min(Number.isInteger(endLine) && endLine >= line ? endLine : line, lines.length);
  const text = lines.slice(line - 1, to).join('\n');
  return { text, truncated: text.length > MAX_CONTENT_CHARS, totalLines: to - line + 1 };
}

// 对 top 符号下钻 context --content，拿完整源码 + 调用链（incoming/outgoing）。
// 调用方/被调方的行号：CALLS 边不带行号，统一由 fillCallLines 去源码里找定义补全。
// deps.context：可注入的 context 实现（单测用），默认走 GitNexus CLI
async function deepDive(cfg, b, defs, limit = DEEP_LIMIT, deps = {}) {
  const ctxFn = deps.context || gnxContextResolved;
  // 本次检索结果里的（已按磁盘核对过的）行号优先：比「文件里第一个同名定义」更准
  const lineIndex = new Map();
  for (const d of (defs || [])) {
    if (!d || !d.filePath || !d.name || d.startLine == null) continue;
    const key = `${String(d.filePath).replace(/\\/g, '/')}::${d.name}`;
    if (!lineIndex.has(key)) lineIndex.set(key, { line: d.startLine, endLine: d.endLine ?? null });
  }
  const compact = (c) => {
    const file = c.filePath || c.file || null;
    const known = file ? lineIndex.get(`${String(file).replace(/\\/g, '/')}::${c.name}`) : null;
    const line = known && known.line != null ? known.line : (c.line ?? null);
    const end = known && known.endLine != null ? known.endLine : c.endLine;
    const out = { name: c.name, file, line };
    if (end != null) out.endLine = end;
    if (file) out.isTest = isTestPath(file);
    // 可信度：检索结果里已有该符号 → 那边的行号已核对过；否则沿用 fillCallLines 的判断
    if (!known && c.lineAmbiguous) out.lineAmbiguous = true;
    if (!known && c.lineUnverified) out.lineUnverified = true;
    return out;
  };

  const candidates = pickDeepCandidates(defs, limit);
  const results = await Promise.all(candidates.map(async (d) => {
    const name = d.name;
    // 检索结果里带了 uid（id 字段）：直接按 uid 精确下钻，绕开「裸名歧义 / 候选截断」——
    // 旧版传裸名 + file 提示，像 `run` 这种重名会 ambiguous，deep[] 里拿不到源码
    const ctx = d.id ? await ctxFn(cfg, b, d.id) : await ctxFn(cfg, b, name, d.filePath);
    if (!ctx || ctx.error || !ctx.status) {
      return { symbol: name, file: d.filePath, line: d.startLine ?? null, ...(d.id ? { uid: d.id } : {}), status: 'unresolved', error: (ctx && ctx.error) || 'context failed', callers: [], callees: [] };
    }
    if (ctx.status === 'ambiguous') {
      // 候选的行号同样按磁盘源码核对（索引里的候选位置可能是旧的）
      verifySymbolLines(b.worktree, ctx.candidates || [], 20);
      return {
        symbol: name, file: d.filePath, line: d.startLine ?? null, status: 'ambiguous',
        candidateCount: ctx.candidateCount || 0,
        candidates: (ctx.candidates || []).slice(0, 5).map((c) => ({ name: c.name, file: c.filePath, line: c.startLine ?? null, endLine: c.endLine ?? null, uid: c.uid, ...pickFlags(c) })),
        callers: [], callees: [],
      };
    }
    const sym = ctx.symbol || {};
    // 返回的每个位置都以磁盘源码为准核对/补全
    verifySymbolLines(b.worktree, [sym], 1);
    fillCallLines(b.worktree, ctx);
    const incCalls = (ctx.incoming && ctx.incoming.calls) || [];
    const outCalls = (ctx.outgoing && ctx.outgoing.calls) || [];
    const incImports = (ctx.incoming && ctx.incoming.imports) || [];
    const out = {
      symbol: sym.name,
      file: sym.filePath,
      line: sym.startLine ?? null,
      endLine: sym.endLine ?? null,
      ...(d.id ? { uid: d.id } : {}),
      ...pickFlags(sym),
      callers: incCalls.slice(0, 8).map(compact),
      callees: outCalls.slice(0, 8).map(compact),
      callersTotal: incCalls.length,
      calleesTotal: outCalls.length,
      processes: (ctx.processes || []).slice(0, 3),
      disambiguated: !!ctx.disambiguated,
      ...(ctx.className ? { className: ctx.className } : {}),
    };
    // import 边 ≠ 调用边：谁 import 了这个文件，不是谁调用了这个符号。单列出来，别混进 callers 当噪声
    if (incImports.length) {
      out.importers = incImports.slice(0, 8).map((e) => ({ file: e.filePath || e.file || null, name: e.name || null, isTest: isTestPath(e.filePath || e.file || '') }));
      out.importersTotal = incImports.length;
    }
    if (out.callersTotal === 0 && (sym.kind || sym.type) && /Method|Function/i.test(String(sym.kind || sym.type))) {
      out.note = '静态索引里没有直接调用方：它通常经 Temporal / DI / 消息队列等框架动态派发，真正触发它的入口要看 processes 或运行时日志';
    }
    const disk = diskContent(b.worktree, sym.filePath, sym.startLine, sym.endLine);
    if (disk) {
      out.content = disk.truncated ? disk.text.slice(0, MAX_CONTENT_CHARS) : disk.text;
      out.contentSource = 'disk';
      if (disk.truncated) out.contentTruncated = true;
      out.contentLines = disk.totalLines;
    } else if (sym.content) {
      // 源码里定位不到（动态生成/已改名/非源码文件）：退回 GitNexus 留存的文本，并明确说明它不可靠
      out.content = sym.content.length > MAX_CONTENT_CHARS ? sym.content.slice(0, MAX_CONTENT_CHARS) : sym.content;
      out.contentSource = 'gitnexus';
      out.contentNote = '磁盘源码里定位不到该符号的行范围，这段是 GitNexus 索引留存的文本，可能过期';
      if (sym.content.length > MAX_CONTENT_CHARS) out.contentTruncated = true;
    }
    return out;
  }));
  return results;
}

// docs 命中的源码文件也下钻一次：给出命中文档行所在的函数/类源码，把「中文讲为什么」直接接到「代码在哪」。
// 只对源码文件（docstring / comment）下钻；md / pdf / docx 没有「所在定义」，跳过。限量，避免 /evidence 越来越慢。
function docDeepDive(b, docs, limit = DOC_DEEP_LIMIT) {
  const out = [];
  const seen = new Set();
  for (const r of (docs || [])) {
    if (out.length >= limit) break;
    const file = r.file, line = r.line;
    if (!file || line == null || seen.has(file)) continue;
    if (!isSourceFile(file) || isTestPath(file)) continue; // 只钻生产源码：测试文件里的注释说明的是测试本身，不是要定位的主线代码
    const sc = scanAll(b.worktree, file);
    if (!sc) continue;
    const encl = encloseLine(sc.defs, line);
    if (!encl) continue; // 命中的行不在任何函数/类里（模块级 docstring / 注释）
    const d = encl.def;
    seen.add(file);
    const entry = { symbol: d.name, file, line: d.line, endLine: d.endLine, viaDoc: true, docLine: line, docKind: r.kind || '', callers: [], callees: [] };
    const disk = diskContent(b.worktree, file, d.line, d.endLine);
    if (disk) {
      entry.content = disk.truncated ? disk.text.slice(0, MAX_CONTENT_CHARS) : disk.text;
      entry.contentSource = 'disk';
      if (disk.truncated) entry.contentTruncated = true;
      entry.contentLines = disk.totalLines;
    }
    out.push(entry);
  }
  return out;
}

// /evidence 处理器：GitNexus 与 RAG 真并行；再对 top 符号下钻源码+调用链；任一路失败不影响另一路。
async function evidenceHandler(cfg, b, q) {
  const [gnx, rag] = await Promise.all([
    gnxQuery(cfg, b, q).catch((e) => ({ error: `GitNexus 调用异常: ${(e && e.message) || e}` })),
    ragSearch(cfg, b.name, q),
  ]);
  const deep = await deepDive(cfg, b, (gnx && gnx.definitions) || [], DEEP_LIMIT);
  const docDeep = docDeepDive(b, (rag && rag.results) || [], DOC_DEEP_LIMIT);
  const out = mergeEvidence(b.branch, q, gnx, rag, [...deep, ...docDeep]);
  // 溯源块：每条结论都能回答「基于哪个提交、中文语料是否跟上」。
  // indexedCommit 是索引真正建立的提交；worktreeHead 是当前检出；两者不一致说明正在更新。
  const freshness = (rag && rag.freshness) || {};
  out.provenance = {
    branch: b.branch,
    indexedCommit: b.indexedCommit || null,
    worktreeHead: b.worktreeHead || null,
    ragBaseline: freshness.baseline || null,
    ragHead: freshness.head || null,
    ragStale: !!freshness.stale,
    indexBuiltAt: indexBuiltAt(b) || (b.lastResult && b.lastResult.at) || null,
  };
  return out;
}

module.exports = { mergeEvidence, evidenceHandler, deepDive, docDeepDive, pickDeepCandidates, isTestPath, ragHealth, diskContent };
