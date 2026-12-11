// 审查证据准备：diff + 变更文件 + 「变更行所在的函数」+ 每文件变更行集合。
// 注意：LLM 推理不在本服务内做——由 AI 窗口用它自己的模型审（本服务只负责产出证据，不调用任何 chat 模型）。
'use strict';

const { runGitAsync, revParseAsync } = require('./git');
const { parseDiffChangedLines, changedSymbolsFor, changedLinesMap } = require('./impact');
const { isSourceFile } = require('./srcloc');

const SEVERITIES = ['critical', 'high', 'medium', 'low', 'info'];
const CATEGORIES = ['bug', 'security', 'performance', 'business-logic', 'architecture'];

const DIFF_TOTAL_BUDGET = 60000; // 送审的 diff 总字符预算
const DIFF_PER_FILE_CAP = 6000;  // 单个文件最多送审的字符数

function normalizeSeverity(s) {
  const v = String(s || '').toLowerCase();
  return SEVERITIES.includes(v) ? v : 'medium';
}
function normalizeCategory(c) {
  const v = String(c || '').toLowerCase();
  return CATEGORIES.includes(v) ? v : 'bug';
}

// 行号校验：file 必须精确命中变更文件，line 必须是该文件真实的变更行。
// 模型会编行号，所以这是后置的硬校验，不信任模型输出。
function validateFinding(f, changedLines, changedFiles) {
  if (!f || !f.file) return { ok: false, reason: 'missing-file' };
  const norm = (p) => String(p).replace(/\\/g, '/');
  const file = norm(f.file);
  if (!(changedFiles || []).some((cf) => norm(cf) === file)) return { ok: false, reason: 'outside-change-set' };
  const line = Number(f.line);
  if (!Number.isInteger(line)) return { ok: false, reason: 'missing-line' };
  const lines = changedLines && changedLines[file];
  if (!lines || lines.length === 0) return { ok: false, reason: 'no-changed-lines-for-file' };
  if (!lines.includes(line)) return { ok: false, reason: 'line-not-in-diff' };
  return { ok: true };
}

// 挑选送审的 diff：按文件切段，源码文件优先、单文件限长、总量限预算。
// 旧实现从 diff 头部盲截 20000 字符，大 diff 下只剩第一个数据文件的内容。
function selectDiff(diffText, totalBudget = DIFF_TOTAL_BUDGET, perFileCap = DIFF_PER_FILE_CAP) {
  const sections = [];
  let cur = null;
  for (const ln of String(diffText || '').split('\n')) {
    if (ln.startsWith('diff --git ')) {
      if (cur) sections.push(cur);
      cur = { head: ln, body: [] };
    } else if (cur) {
      cur.body.push(ln);
    }
  }
  if (cur) sections.push(cur);
  const parsed = sections.map((s) => {
    const m = /^diff --git a\/(.+?) b\/(.+)$/.exec(s.head);
    return { file: m ? m[2] : s.head, text: [s.head, ...s.body].join('\n') };
  });
  const code = parsed.filter((s) => isSourceFile(s.file));
  const other = parsed.filter((s) => !isSourceFile(s.file));
  const kept = [];
  const cappedFiles = [];
  let used = 0;
  let omitted = 0;
  for (const s of [...code, ...other]) {
    if (used >= totalBudget) { omitted++; continue; }
    let text = s.text;
    if (text.length > perFileCap) {
      text = text.slice(0, perFileCap) + `\n…（该文件的 diff 超过 ${perFileCap} 字符，已截断）`;
      cappedFiles.push(s.file);
    }
    if (kept.length && used + text.length > totalBudget) { omitted++; continue; }
    kept.push(text);
    used += text.length;
  }
  return {
    diffText: kept.join('\n'),
    totalFiles: parsed.length,
    codeFiles: code.length,
    omittedFiles: omitted,
    cappedFiles,
  };
}

// /review 处理器：返回「审查证据包」，不调用任何模型。
async function reviewEvidence(cfg, b, base) {
  const [u3, u0, head] = await Promise.all([
    runGitAsync(b.worktree, ['diff', '--no-color', '-U3', `${base}...HEAD`], { timeout: 60000 }),
    runGitAsync(b.worktree, ['diff', '--no-color', '-U0', `${base}...HEAD`], { timeout: 60000 }),
    revParseAsync(b.worktree, 'HEAD'),
  ]);
  if (!u3.ok) return { __http: 502, error: u3.stderr || u3.error || 'git diff failed' };
  if (!u0.ok) return { __http: 502, error: u0.stderr || u0.error || 'git diff failed' };

  const changed = parseDiffChangedLines(u0.stdout);
  const files = [...changed.keys()];
  const r = await changedSymbolsFor(b.worktree, changed);
  const sel = selectDiff(u3.stdout);
  return {
    branch: b.branch,
    base,
    head, // 证据包对应的提交：/review/validate 带上它，分支被快进后会回 409 而不是拿新代码复核旧结论
    files,
    filesTotal: files.length,
    codeFiles: files.filter(isSourceFile).length,
    changedSymbols: r.changedSymbols,
    moduleLevel: r.moduleLevel,
    symbolsTruncated: r.symbolsTruncated,
    changedLines: changedLinesMap(changed), // 文件 → 变更行号数组，用于校验模型给出的行号
    diffText: sel.diffText,
    diffTruncated: sel.omittedFiles > 0 || sel.cappedFiles.length > 0,
    omittedFiles: sel.omittedFiles,
    cappedFiles: sel.cappedFiles,
    note: '这是审查证据包：请用你（AI 窗口）自己的模型审 diffText，输出 findings[]'
      + '（severity/category/file/line/symbol/issue/suggestion）。每条 finding 的 file 必须在 files 里、'
      + 'line 必须在 changedLines[file] 里，编出来的行号一律丢弃；优先对照 changedSymbols（被改的函数）。'
      + '写完结论后 POST /review/validate {branch, base, head, findings[]} 让服务逐条核对行号（带上这里的 head）。'
      + (sel.omittedFiles ? `另有 ${sel.omittedFiles} 个文件的 diff 未纳入（超出预算），结论不覆盖它们。` : ''),
  };
}

// POST /review/validate：AI 窗口写完 findings 后，逐条核对 file 是否在变更集、line 是否真是该文件的变更行。
// 模型会编行号——让「编出来的行号一律丢弃」这条规则由机器执行，而不是靠自觉。
// head：可选。证据包（/review）返回的提交；和当前 HEAD 不一致时回 409——
// 审查期间分支可能被守护进程快进，拿按旧 diff 写的 findings 去对新 diff 复核，会出现假通过 / 假拒绝。
const MAX_FINDINGS = 200;
async function reviewValidate(cfg, b, base, findings, head) {
  if (!Array.isArray(findings)) return { __http: 400, error: 'findings 必须是数组，每项 {severity, category, file, line, symbol, issue, suggestion}' };
  const current = await revParseAsync(b.worktree, 'HEAD');
  if (head && current && String(head) !== current) {
    return {
      __http: 409, error: `分支 HEAD 已经从 ${head} 前进到 ${current}：你的 findings 是按旧提交的 diff 写的，不能拿新代码复核`,
      head: current, expected: head, retry: '重新 POST /review 取证据包（带新的 head），再复核',
    };
  }
  const u0 = await runGitAsync(b.worktree, ['diff', '--no-color', '-U0', `${base}...HEAD`], { timeout: 60000 });
  if (!u0.ok) return { __http: 502, error: u0.stderr || u0.error || 'git diff failed' };
  const changed = parseDiffChangedLines(u0.stdout);
  const files = [...changed.keys()];
  const changedLines = changedLinesMap(changed);
  const results = findings.slice(0, MAX_FINDINGS).map((f, i) => {
    const v = validateFinding(f, changedLines, files);
    const out = { index: i, ok: v.ok, reason: v.reason || null };
    if (!v.ok && f && f.file) {
      // 行号不在变更行里：给出离它最近的几条真实变更行，方便改对而不是重查
      const lines = changedLines[String(f.file).replace(/\\/g, '/')];
      if (lines && lines.length && Number.isInteger(Number(f.line))) {
        const n = Number(f.line);
        out.nearestChangedLines = [...lines].sort((x, y) => Math.abs(x - n) - Math.abs(y - n)).slice(0, 3).sort((x, y) => x - y);
      }
      if (!lines && files.includes(String(f.file).replace(/\\/g, '/'))) out.hint = '该文件在本次变更里只有删除行，没有新增/修改行：finding 的 line 应指向新侧（变更后）的行号';
    }
    return out;
  });
  const rejected = results.filter((r) => !r.ok);
  // 超过上限、没有核对到的条目：ok 不能是 true（否则 note 里的「全部都落在变更行上」是假的）
  const unchecked = Math.max(0, findings.length - results.length);
  return {
    branch: b.branch,
    base,
    head: current,
    total: findings.length,
    checked: results.length,
    unchecked,
    ok: rejected.length === 0 && unchecked === 0,
    okCount: results.length - rejected.length,
    rejected: rejected.length,
    results,
    note: rejected.length
      ? `有 ${rejected.length} 条 finding 的 file/line 不在真实变更里：这些条目必须丢弃或改对后再写进结论（reason 含义见 results[]）。`
      : unchecked
        ? `已核对的 ${results.length} 条都落在真实变更行上；另有 ${unchecked} 条超出单次上限（${MAX_FINDINGS}）没有核对，不能算通过——分批提交。`
        : '全部 finding 的 file/line 都落在真实变更行上。',
  };
}

module.exports = { reviewEvidence, reviewValidate, validateFinding, normalizeSeverity, normalizeCategory, selectDiff };
