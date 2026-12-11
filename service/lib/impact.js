// 变更影响面：`git diff -U0` 的新侧变更行 → 「变更行所在的函数」。
// 以磁盘源码为准（读文件、找定义），不经 GitNexus 索引。
//
// 旧实现的问题：按字母序只扫前 N 个文件、每个文件只看 3 行变更，
// 对 origin/dev 这种 1300 个文件的 diff 只能覆盖极小一部分，返回「0 个被改函数」这种假阴性。
// 第二轮：git diff 改异步（同步版会把整个服务卡 2~3 秒）；每个 hunk 的展开上限从 200 行提到 20000 行，
// 真被截断时在响应里标出来（旧版一个 307 行的新文件只报得出前 200 行里的定义，且没有任何提示）。
// 第三轮：扫描本身每 20 个文件让出一次事件循环——同步扫 870 个文件的那 0.4~0.85 秒里 /status 仍然会卡。
'use strict';

const { runGitAsync, revParseAsync } = require('./git');
const { scanDefs, encloseLine, isSourceFile } = require('./srcloc');

const MAX_SCAN_FILES = 4000;      // 最多扫描的源码文件数（扫描有上限，但「被改函数」用 offset/limit 分页拿全，不再设符号总数上限）
const MAX_CHANGED_LINES = 20000;  // 每个 diff hunk 最多展开的行数（超过则记录到 truncated）
const YIELD_EVERY = 20;           // 每扫这么多文件让出一次事件循环
const tick = () => new Promise((resolve) => setImmediate(resolve));

// 解析 `git diff -U0` 输出为 Map<文件, 新侧变更行号数组>。
// Map 上额外挂一个 truncated：[{ file, expanded, total }]，记录因超限没有展开完的 hunk。
function parseDiffChangedLines(diffText) {
  const changed = new Map();
  changed.truncated = [];
  let cur = null;
  for (const rawLine of (diffText || '').split('\n')) {
    // CRLF 文件的 diff 行末尾带 \r：不清掉的话文件路径会变成 "x.py\r"，
    // 后面按扩展名判断源码文件时会被当成非源码而跳过。
    const line = rawLine.replace(/\r+$/, '');
    if (line.startsWith('+++ b/')) { cur = line.slice(6); if (!changed.has(cur)) changed.set(cur, []); continue; }
    const m = line.match(/^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@/);
    if (m && cur) {
      const start = parseInt(m[1], 10);
      const count = m[2] === undefined ? 1 : parseInt(m[2], 10);
      const arr = changed.get(cur);
      for (let i = 0; i < Math.min(count, MAX_CHANGED_LINES); i++) arr.push(start + i);
      if (count > MAX_CHANGED_LINES) changed.truncated.push({ file: cur, start, expanded: MAX_CHANGED_LINES, total: count });
    }
  }
  return changed;
}

// 变更行 → 所在函数。只处理源码文件（md/json/数据文件里扫不出有意义的函数，只会产生噪声）。
// offset/limit：只收集 [offset, offset+limit) 这一页，但 totalSymbols 永远是完整去重后的总数——
// 这样大分支（translation 曾 >3000 个被改函数）用分页也能拿全，不再有「只给 top N」的截断。
async function changedSymbolsFor(worktree, changed, { offset = 0, limit = 0 } = {}) {
  const out = [];
  const seen = new Set();
  let total = 0; // 完整去重后的符号数（不受分页影响）
  let scannedFiles = 0;
  let nonSourceFiles = 0;
  let unreadable = 0;
  let filesSkipped = 0;
  const from = Math.max(0, offset);
  const to = limit > 0 ? from + limit : Infinity;
  const moduleLevel = [];
  const entries = [...changed.entries()];
  for (let idx = 0; idx < entries.length; idx++) {
    if (idx % YIELD_EVERY === YIELD_EVERY - 1) await tick(); // 让出事件循环：期间 /status 等请求照常响应
    const [file, lineList] = entries[idx];
    if (!isSourceFile(file)) { nonSourceFiles++; continue; }
    if (scannedFiles >= MAX_SCAN_FILES) { filesSkipped++; continue; }
    const defs = scanDefs(worktree, file);
    if (!defs) { unreadable++; continue; }
    scannedFiles++;
    const lines = [...new Set(lineList)].sort((a, b) => a - b);
    const hit = new Map(); // 定义行 → { def, changed[] }
    const loose = [];      // 不属于任何函数/类的变更行（模块级常量、import、顶层语句、空行）
    for (const ln of lines) {
      const r = encloseLine(defs, ln);
      if (!r) { loose.push(ln); continue; }
      const d = r.def;
      if (!hit.has(d.line)) hit.set(d.line, { def: d, changed: [] });
      hit.get(d.line).changed.push(ln);
    }
    if (loose.length) {
      moduleLevel.push({ file, changedLineCount: loose.length, changedLines: loose.slice(0, 50) });
    }
    for (const h of hit.values()) {
      const key = `${file}::${h.def.name}:${h.def.line}`;
      if (seen.has(key)) continue;
      seen.add(key);
      if (total >= from && total < to) {
        const sym = {
          file,
          symbol: h.def.name,
          kind: h.def.kind, // def / class / function / method
          startLine: h.def.line, // def / function / class 所在行（与 /context、/query 一致）
          endLine: h.def.endLine,
          changedLines: h.changed.slice(0, 50),
          changedLineCount: h.changed.length,
        };
        if (h.def.decoratorLine) sym.decoratorLine = h.def.decoratorLine; // 上方装饰器：装饰器行上的变更也属于它
        out.push(sym);
      }
      total++;
    }
  }
  return { changedSymbols: out, totalSymbols: total, moduleLevel, scannedFiles, nonSourceFiles, unreadable, filesSkipped };
}

// /impact 处理器：branch 相对 base 的 diff 变更行 → 被改的函数。
// offset/limit：分页。totalSymbols 是完整去重后的总数（不受分页影响），symbolsTruncated 只在
// 「这一页没翻到底」或「有文件超出扫描上限」时为 true——大分支用 offset/limit 翻到底就能拿全。
async function impactHandler(cfg, b, base, { offset = 0, limit = 0 } = {}) {
  const [diff, head] = await Promise.all([
    runGitAsync(b.worktree, ['diff', '-U0', `${base}...HEAD`], { timeout: 60000 }),
    revParseAsync(b.worktree, 'HEAD'),
  ]);
  if (!diff.ok) return { __http: 502, error: diff.stderr || diff.error || 'git diff failed' };
  const changed = parseDiffChangedLines(diff.stdout);
  const files = [...changed.keys()];
  const r = await changedSymbolsFor(b.worktree, changed, { offset, limit });
  const truncated = changed.truncated;
  const from = Math.max(0, offset);
  const symbolsTruncated = (limit > 0 && from + limit < r.totalSymbols) || r.filesSkipped > 0;
  return {
    branch: b.branch,
    base,
    head, // 这份结果对应的提交：分支被快进后，拿旧结果去对新代码下结论会错
    files,
    filesTotal: files.length,
    codeFiles: files.filter(isSourceFile).length,
    changedSymbols: r.changedSymbols,
    totalSymbols: r.totalSymbols, // 完整去重后总数；翻页到 offset>=totalSymbols 即拿全
    offset: from,
    moduleLevel: r.moduleLevel, // 模块级代码的变更（不属于任何函数/类），按文件列出
    symbolsTruncated,
    filesSkipped: r.filesSkipped,
    linesTruncated: truncated.length > 0,
    truncatedHunks: truncated.slice(0, 20),
    note: 'changedSymbols 是「变更行所在的函数」，按磁盘源码定位（不经索引）；totalSymbols 是完整去重总数，用 offset/limit 分页即可拿全。' +
      `共 ${files.length} 个变更文件，其中源码文件已扫描 ${r.scannedFiles} 个` +
      (r.filesSkipped ? `（另有 ${r.filesSkipped} 个超出扫描上限未看，总数因此偏少）` : '') +
      (truncated.length ? `；有 ${truncated.length} 个超大改动块只展开了前 ${MAX_CHANGED_LINES} 行（见 truncatedHunks）` : '') + '。',
  };
}

// 每个文件的变更行集合（给 /review 做行号校验用）
function changedLinesMap(changed) {
  const out = {};
  for (const [file, lines] of changed) {
    if (!Array.isArray(lines)) continue; // 跳过挂在 Map 上的 truncated 属性（for…of 不会枚举它，保险起见）
    const arr = [...new Set(lines)].sort((a, b) => a - b);
    out[file.replace(/\\/g, '/')] = arr;
  }
  return out;
}

module.exports = { parseDiffChangedLines, changedSymbolsFor, impactHandler, changedLinesMap, MAX_CHANGED_LINES };
