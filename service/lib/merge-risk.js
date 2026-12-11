// 跨分支合并风险评估：两个已索引分支的「改动交集 + 冲突预判 + 真实冲突 + 冲突符号的调用方」。
// 全程只读 git 子命令（merge-base / diff / merge-tree --write-tree），不 checkout、不写 ref、不碰 worktree/index——
// 所以可以在守护进程维护的索引工作区上跑，不破坏任何分支。
'use strict';

const fs = require('fs');
const os = require('os');
const path = require('path');
const { runGitAsync, revParseAsync } = require('./git');
const { parseDiffChangedLines } = require('./impact');
const { gnxContextResolved, resolveBranch } = require('./branch');
const { scanDefs, encloseLine, isSourceFile } = require('./srcloc');
const { isTestPath } = require('./evidence');

const MAX_COMMON_FILES = 100; // 交集文件最多展开这么多（其余只报数量）
const MAX_CONFLICT_FILES = 40; // 真实冲突文件最多叠这么多符号 + 内容（覆盖当前最大的 33 冲突场景）
const MAX_CONFLICT_SYMBOLS = 12; // 冲突符号最多下钻这么多
const MAX_CALLERS_PER_SYMBOL = 6; // 每个符号最多查这么多个调用方
const tick = () => new Promise((resolve) => setImmediate(resolve));

// 变更行号数组 → 相邻/重叠行并成的区间 [start,end]
function toRanges(lines) {
  const arr = [...new Set(lines || [])].sort((a, b) => a - b);
  const ranges = [];
  for (const ln of arr) {
    const last = ranges[ranges.length - 1];
    if (last && ln <= last[1] + 1) last[1] = ln;
    else ranges.push([ln, ln]);
  }
  return ranges;
}

// 两个 Map<文件, 变更行[]> 的交集，带「行区间是否重叠」的冲突预判。
// 行区间重叠 = 两边动了同一处 → 疑似冲突（git 三方合并可能仍能干净合并，以 merge-tree 为准）。
// 源码文件排前、数据文件（html/json/manifest/md）排后：合并风险真正关心的是代码，别让大数据文件顶到最前。
function intersectChanged(aChanged, bChanged) {
  const common = [];
  for (const [file, aLines] of aChanged) {
    const bLines = bChanged.get(file);
    if (!bLines || !bLines.length) continue;
    const ar = toRanges(aLines);
    const br = toRanges(bLines);
    const overlap = ar.some(([s1, e1]) => br.some(([s2, e2]) => s1 <= e2 && s2 <= e1));
    common.push({ file, aChangedLines: aLines.length, bChangedLines: bLines.length, aRanges: ar, bRanges: br, overlap, isSource: isSourceFile(file) });
  }
  common.sort((x, y) => (x.isSource === y.isSource ? 0 : x.isSource ? -1 : 1)
    || (y.aChangedLines + y.bChangedLines) - (x.aChangedLines + x.bChangedLines));
  return common;
}

// 解析 `git merge-tree --write-tree A B` 的输出：第一行是合并出的树；冲突文件从 `CONFLICT (…)` 行取。
// 干净合并只有树那一行；有冲突时树下面会跟 3 行 stage 信息 + Auto-merging + CONFLICT 行。
// 冲突消息有两种格式：
//   CONFLICT (content): Merge conflict in <path>            ← 路径在末尾（content / add/add / rename/add）
//   CONFLICT (modify/delete): <path> deleted in A and ...    ← 路径在消息开头（modify/delete / rename/rename）
function parseMergeTreeConflicts(text) {
  const lines = String(text || '').split('\n');
  const tree = (lines[0] || '').trim();
  const conflicts = [];
  for (const raw of lines) {
    const line = raw.trim();
    const head = /^CONFLICT \(([^)]*)\):\s*(.*)$/.exec(line);
    if (!head) continue;
    const kind = head[1];
    const msg = head[2];
    let path = null;
    if (kind === 'content' || kind === 'add/add' || kind === 'rename/add') {
      const m = / in ([^ ]+)[.]?$/.exec(msg);
      path = m ? m[1] : null;
    } else {
      // modify/delete、delete/modify、rename/rename、rename/delete：路径是 `): ` 后的第一个 token
      const m = /^([^ ]+)/.exec(msg);
      path = m ? m[1] : null;
    }
    if (path) conflicts.push(path);
  }
  return { tree, conflicts: [...new Set(conflicts)] };
}

// 冲突文件里「落在变更行上的符号」。只用 srcloc 扫磁盘源码，不依赖索引（行号可信）。
function conflictSymbolsFor(worktree, file, aLines, bLines) {
  if (!isSourceFile(file)) return [];
  const defs = scanDefs(worktree, file);
  if (!defs) return [];
  const hit = new Map();
  for (const ln of [...new Set([...(aLines || []), ...(bLines || [])])]) {
    const r = encloseLine(defs, ln);
    if (!r) continue;
    const d = r.def;
    if (!hit.has(d.line)) hit.set(d.line, { symbol: d.name, kind: d.kind, startLine: d.line, endLine: d.endLine, changedLineCount: 0 });
    hit.get(d.line).changedLineCount++;
  }
  return [...hit.values()].sort((x, y) => y.changedLineCount - x.changedLineCount);
}

// 一个符号的调用方（带 isTest），供冲突符号下钻。
async function callersOf(cfg, b, name, file) {
  const ctx = await gnxContextResolved(cfg, b, name, file);
  if (!ctx || ctx.error || ctx.status !== 'found') return { symbol: name, file, unresolved: true };
  const inc = (ctx.incoming && ctx.incoming.calls) || [];
  return {
    symbol: name,
    file: (ctx.symbol || {}).filePath || file,
    line: (ctx.symbol || {}).startLine ?? null,
    callers: inc.slice(0, MAX_CALLERS_PER_SYMBOL).map((c) => ({ name: c.name, file: c.filePath, line: c.line ?? null, isTest: isTestPath(c.filePath) })),
    callersTotal: inc.length,
  };
}

// 从 merge-file 的合并输出里只抽「冲突块」（<<<<<<< … >>>>>>>，前后各带 context 行），
// 不返回整个合并后的文件——冲突可能在文件深处，直接截前 N 字符会把冲突标记截掉。
// 相邻冲突块（间隔 < context）不能被上一个块的「后置上下文」吞掉：后置上下文到下一个 <<<<<<< 为止。
function extractConflictHunks(text, context = 4) {
  const lines = String(text || '').split('\n');
  const hunks = [];
  let prevEnd = -1; // 上一个块的 >>>>>>> 行号：下一个块的 pre-context 不能越过它（否则上下文重叠、标记重复）
  for (let i = 0; i < lines.length; i++) {
    if (!/^<<<<<<</.test(lines[i])) continue;
    // 按嵌套深度找配对：文件内容里可能已经有「提交过的冲突标记」，嵌套的 <<<<<<< 也是一层，
    // 不能把它当成外层块的结束
    let depth = 0;
    let end = -1;
    for (let j = i; j < lines.length; j++) {
      if (/^<<<<<<</.test(lines[j])) depth++;
      else if (/^>>>>>>>/.test(lines[j])) { depth--; if (depth === 0) { end = j; break; } }
    }
    if (end < 0) { i++; continue; } // 不配对的 <<<<<<<（内容里的残缺标记），跳过
    const start = Math.max(i - context, prevEnd + 1);
    // 后置上下文：最多 context 行，但到下一个 <<<<<<< 为止（别吞相邻块）
    let afterEnd = Math.min(lines.length, end + 1 + context);
    for (let k = end + 1; k < afterEnd; k++) {
      if (/^<<<<<<</.test(lines[k])) { afterEnd = k; break; }
    }
    hunks.push(lines.slice(start, afterEnd).join('\n'));
    prevEnd = end;
    i = afterEnd - 1; // for 的 i++ 会落到 afterEnd，正好是下一个 <<<<<<<（或其后）
  }
  return hunks.join('\n\n…\n\n');
}

// 截断时切在「完整的冲突块」边界：找到最后一个完整的 >>>>>>>，只保留到它为止，别把标记切一半。
// 单个冲突块就超过 cap（典型是 modify/delete：一方整个文件 vs 空）时，不给不配对的截断内容，改给一句说明。
function clipAtBlock(text, cap) {
  if (text.length <= cap) return text;
  const head = text.slice(0, cap);
  const lastEnd = head.lastIndexOf('>>>>>>>');
  if (lastEnd >= 0) {
    const end = lastEnd + '>>>>>>>'.length;
    return head.slice(0, end) + '\n…（更多冲突块已截断）';
  }
  return `（该冲突块超过 ${cap} 字符——通常是「一方删除/大段改动」这类整个文件级的冲突；完整改动见 aDiff / bDiff）`;
}

// 一个冲突文件的「两侧改动」+ 带冲突标记的模拟合并结果。
//   aDiff / bDiff：`git diff -U3 base A/B -- file`，看 A 加了哪几行、B 加了哪几行。
//   conflictBlock：把 base/A/B 三个 blob 写进临时目录，`git merge-file -p --diff3` 模拟三方合并，
//                  输出带 `<<<<<<<` / `|||||||` / `=======` / `>>>>>>>` 标记的冲突块——只写临时文件，不碰任何分支/worktree/ref。
async function conflictContentFor(worktree, base, aBranch, bBranch, file, cap = 6000) {
  const clip = (t) => (t.length > cap ? t.slice(0, cap) + '\n…（已截断）' : t);
  const [aDiff, bDiff] = await Promise.all([
    runGitAsync(worktree, ['diff', '-U3', base, aBranch, '--', file], { timeout: 60000 }),
    runGitAsync(worktree, ['diff', '-U3', base, bBranch, '--', file], { timeout: 60000 }),
  ]);
  const out = {
    aDiff: aDiff.ok ? clip(aDiff.stdout) : null,
    bDiff: bDiff.ok ? clip(bDiff.stdout) : null,
    conflictBlock: null, // 一律有键（modify/delete 等模拟不出来的冲突为 null，调用方不用判断键是否存在）
  };
  const [ab, bb, baseB] = await Promise.all([
    runGitAsync(worktree, ['show', `${aBranch}:${file}`]),
    runGitAsync(worktree, ['show', `${bBranch}:${file}`]),
    runGitAsync(worktree, ['show', `${base}:${file}`]),
  ]);
  // 一方删除（modify/delete）：git show 失败，用空串代替——仍能模拟出「A 删除 / B 修改」的冲突块。
  // base 必须存在（merge-base 里文件还在），否则模拟不出来。
  if (baseB.ok) {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'gnx-merge-'));
    try {
      fs.writeFileSync(path.join(dir, 'ours'), ab.ok ? ab.stdout : '');
      fs.writeFileSync(path.join(dir, 'theirs'), bb.ok ? bb.stdout : '');
      fs.writeFileSync(path.join(dir, 'base'), baseB.stdout);
      const la = aBranch.split('/').pop();
      const lb = bBranch.split('/').pop();
      const m = await runGitAsync(dir, ['merge-file', '-p', '--diff3', '-L', la, '-L', 'base', '-L', lb, 'ours', 'base', 'theirs'], { timeout: 30000 });
      // 注意：merge-file 有冲突时退出码非 0，但冲突标记写在 stdout——冲突是正常结果，照样取 stdout。
      // 只抽冲突块（不是整个合并文件），截断也截在「完整的冲突块」边界，别把 >>>>>>> 标记切掉
      if (m.stdout && m.stdout.trim()) out.conflictBlock = clipAtBlock(extractConflictHunks(m.stdout), cap);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  }
  return out;
}

// 带并发上限的 map（限制同时运行的 git 子进程数，避免 32 个冲突文件 × 6 条 git 命令同时开 ~192 个进程）
async function mapLimit(items, concurrency, fn) {
  const out = new Array(items.length);
  let idx = 0;
  const workers = Array.from({ length: Math.min(concurrency, items.length) }, async () => {
    while (idx < items.length) {
      const i = idx++;
      out[i] = await fn(items[i], i);
    }
  });
  await Promise.all(workers);
  return out;
}

// /merge-risk 处理器。
// base 参数：merge-base（默认，看「分叉以来各自改了什么」）+ origin/dev（看「相对主线各自改了什么」）都会分析，两者都给的更全。
async function mergeRiskHandler(cfg, b, branch2Ref) {
  const b2 = resolveBranch(cfg, branch2Ref);
  if (!b2) return { __http: 400, error: `branch2「${branch2Ref}」不是已索引分支。可用分支：${cfg.branches.map((x) => x.branch).join('、')}` };
  if (b2.name === b.name) return { __http: 400, error: 'branch 和 branch2 不能是同一个分支' };
  // 同仓库判定：从 b 的 worktree 能不能解析到 b2 的 ref（4 个 skills 分支是同一仓库的 linked worktree，共享 refs）。
  // 回退顺序：本地分支名 → origin/远程跟踪 ref（branch2 没有本地检出时）→ branch2 自己工作区的 HEAD
  // （detached 索引工作区没有本地分支；git 命令全部改用解析出的 b2Ref / HEAD，不再依赖本地分支名）。
  let b2Ref = b2.branch;
  let b2Commit = await revParseAsync(b.worktree, `${b2.branch}^{commit}`);
  if (!b2Commit) {
    b2Commit = await revParseAsync(b.worktree, `origin/${b2.branch}^{commit}`);
    if (b2Commit) {
      b2Ref = `origin/${b2.branch}`;
    } else {
      b2Commit = await revParseAsync(b2.worktree, 'HEAD^{commit}');
      if (b2Commit) b2Ref = b2Commit;
    }
  }
  if (!b2Commit) return { __http: 400, error: `branch2「${b2.branch}」和 branch「${b.branch}」不在同一个仓库（解析不到该 ref）。跨分支合并只支持同一仓库的分支` };

  const [headA, mb] = await Promise.all([
    revParseAsync(b.worktree, 'HEAD^{commit}'),
    runGitAsync(b.worktree, ['merge-base', 'HEAD', b2Ref], { timeout: 60000 }),
  ]);
  if (!mb.ok) return { __http: 502, error: '算不出两个分支的公共祖先：' + (mb.stderr || mb.error || 'merge-base failed') };
  const mergeBase = mb.stdout.trim();

  // 两个基准都分析：merge-base + origin/dev（dev 和 merge-base 相同就只算一次）
  const bases = [{ label: 'merge-base', ref: mergeBase }];
  const dev = await revParseAsync(b.worktree, 'origin/dev^{commit}');
  if (dev && dev !== mergeBase) bases.push({ label: 'origin/dev', ref: dev });

  const perBase = [];
  // merge-base 基准的「完整变更行」（不是裁剪过的区间）：给冲突符号下钻用，不能用响应里 slice 过的
  const fullLinesByFile = new Map();
  for (const base of bases) {
    const [da, db] = await Promise.all([
      runGitAsync(b.worktree, ['diff', '-U0', `${base.ref}...${b.branch}`], { timeout: 120000 }),
      runGitAsync(b.worktree, ['diff', '-U0', `${base.ref}...${b2Ref}`], { timeout: 120000 }),
    ]);
    if (!da.ok || !db.ok) {
      perBase.push({ label: base.label, error: (da.ok ? '' : '分支 A diff 失败：' + da.stderr) || (db.ok ? '' : '分支 B diff 失败：' + db.stderr) });
      continue;
    }
    const aChanged = parseDiffChangedLines(da.stdout);
    await tick(); // 两个大 diff 的解析合计 ~200ms 同步 CPU，让出一次事件循环，别把 /status 卡住
    const bChanged = parseDiffChangedLines(db.stdout);
    const common = intersectChanged(aChanged, bChanged);
    if (base.label === 'merge-base') {
      // 遍历 A/B 两边的并集：一方删除（不在 aChanged 里，parseDiffChangedLines 只认 +++ b/）时，
      // 另一方仍在 bChanged 里——只按 aChanged 建索引会把「A 删 B 改」方向的 modify/delete 冲突丢掉行号
      for (const file of new Set([...aChanged.keys(), ...bChanged.keys()])) {
        fullLinesByFile.set(file, { aLines: aChanged.get(file) || [], bLines: bChanged.get(file) || [] });
      }
    }
    perBase.push({
      label: base.label,
      aChangedFiles: aChanged.size,
      bChangedFiles: bChanged.size,
      commonFiles: common.length,
      commonTruncated: common.length > MAX_COMMON_FILES,
      // 响应里只给前 8 个区间（太大没意义）；但符号下钻用的是上面的 fullLinesByFile
      common: common.slice(0, MAX_COMMON_FILES).map((c) => ({ ...c, aRanges: c.aRanges.slice(0, 8), bRanges: c.bRanges.slice(0, 8) })),
    });
  }

  // 真实冲突（git 权威判定），只读。
  // 注意：git merge-tree --write-tree **有冲突时退出码是 1**，且冲突清单写在 stdout（stderr 为空）——
  // 冲突是正常结果，必须照样解析 stdout；只有 stdout 里解析不出 tree 才算失败。
  const mt = await runGitAsync(b.worktree, ['merge-tree', '--write-tree', 'HEAD', b2Ref], { timeout: 180000 });
  const mergeTree = (mt.stdout && mt.stdout.trim()) ? parseMergeTreeConflicts(mt.stdout) : { tree: null, conflicts: [], error: mt.stderr || mt.error || 'merge-tree failed' };

  // 冲突文件叠加符号 + 两侧改动行号区间 + 两侧 diff + 模拟合并块（并发限 6，避免 32 个文件 × 6 条 git 命令同时开 ~192 个子进程拖垮 CPU）
  const conflictFiles = mergeTree.conflicts.slice(0, MAX_CONFLICT_FILES);
  const conflictDetails = await mapLimit(conflictFiles, 6, async (f) => {
    const c = fullLinesByFile.get(f);
    // 行级归属：A 侧改了哪些行、B 侧改了哪些行（行号区间），配合 conflictBlock 的内容就能一行行对上，不用再去比 aDiff/bDiff
    const aRanges = c ? toRanges(c.aLines) : [];
    const bRanges = c ? toRanges(c.bLines) : [];
    const symbols = conflictSymbolsFor(b.worktree, f, c ? c.aLines : [], c ? c.bLines : []).slice(0, MAX_CONFLICT_SYMBOLS);
    const content = await conflictContentFor(b.worktree, mergeBase, 'HEAD', b2Ref, f);
    return { file: f, aRanges, bRanges, symbols, ...content };
  });
  // 对冲突符号下钻调用方（总数限量，避免把请求拖成几十秒）
  let drilled = 0;
  for (const cf of conflictDetails) {
    for (const sym of cf.symbols) {
      if (drilled >= MAX_CONFLICT_SYMBOLS) break;
      sym.callers = await callersOf(cfg, b, sym.symbol, cf.file);
      drilled++;
    }
    if (drilled >= MAX_CONFLICT_SYMBOLS) break;
  }

  return {
    branch: b.branch,
    branch2: b2.branch,
    // 结果对应的两端提交：分支在这期间被快进，拿旧结果下结论会错
    heads: { branch: headA, branch2: b2Commit },
    mergeBase,
    bases: perBase,
    mergeTree,
    conflictDetails,
    note: 'mergeTree.conflicts 是 git 三方合并的权威冲突清单；bases[].common[].overlap=true 是「两边改了同一行区间」的预判（overlap 未必真冲突、不 overlap 一般干净）。conflictDetails[].aRanges/bRanges 是 A/B 两侧相对公共祖先各自改动行的行号区间（行级归属，只含新增/修改行；纯删除的改动没有新侧行号，那一侧 ranges 为空，看 aDiff/bDiff 里的 - 行），conflictDetails[].aDiff/bDiff 是两侧改动文本（+3 上下文），conflictDetails[].conflictBlock 是模拟三方合并出的冲突块（<<<<<<< 标记，标签为分支短名；截断也截在完整冲突块边界）。删除 / 二进制文件的改动不会进 bases[].common（解析只认新增行），这类冲突以 mergeTree.conflicts 为准。冲突符号的 callers 是静态索引里的直接调用边（带 isTest），框架动态派发的调用方不在此列。注：git merge-tree --write-tree 会在索引工作区的 .git/objects 里写少量不可达松散对象（gc 会回收），不改任何 ref/worktree/index/分支。',
  };
}

module.exports = { mergeRiskHandler, intersectChanged, toRanges, parseMergeTreeConflicts, conflictSymbolsFor, conflictContentFor, extractConflictHunks };
