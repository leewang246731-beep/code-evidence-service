// 运行时证据：日志/堆栈里的「文件:行号」→ 精确函数 + 该文件近期提交。
//
// 定位完全基于磁盘源码（读文件、找定义），不调用 GitNexus CLI：
// - 旧实现每帧要起 1~2 个 CLI 进程（约 2.5 秒/帧，20 帧就是 50 秒），现在每帧只是读文件；
// - 旧实现把超出文件范围的行号钳到文件末尾，于是把过期日志归因到文件尾的某个函数上；现在如实报告越界；
// - 同一帧常被多个模式重复匹配（路径被截短成尾巴）：按「规范化路径 + 行号」去重。
//   旧版按「文件名 + 行号」去重，会把两个不同目录下同名文件的同一行误并成一帧。
// - git 全部异步，多个文件的近期提交合并成一次 git log（旧版同步执行，20 个文件卡住服务 3 秒）。
'use strict';

const path = require('path');
const { runGitAsync } = require('./git');
const { readLines, scanDefs, encloseLine, defLocation } = require('./srcloc');

const MAX_FRAMES = 20;
const LOG_COMMITS = 600; // 一次 git log 最多回看的提交数

const EXTS = 'py|js|ts|jsx|tsx|vue|java|kt|go|cs|rb|php|rs|swift|c|cc|cpp|h|hpp';
const FRAME_PATTERNS = [
  { lang: 'python', re: /File "([^"]+)", line (\d+), in ([^\s]+)/g, file: 1, line: 2, symbol: 3 },
  { lang: 'java', re: /at\s+([\w.$]+)\(([\w]+\.(?:java|kt)):(\d+)\)/g, file: 2, line: 3, symbol: 1 },
  { lang: 'js', re: /at\s+(?:[^(]*\s+\()?(\/?(?:[A-Za-z]:)?[^():\s]+\.(?:[cm]?[jt]sx?|vue)):(\d+):(\d+)\)?/g, file: 1, line: 2 },
  { lang: 'go', re: /\t(\/?(?:[A-Za-z]:)?[^\s:]+\/[^\s:]+\.go):(\d+)/g, file: 1, line: 2 },
  { lang: 'dotnet', re: /in\s+(\/?(?:[A-Za-z]:)?[^\s:]+\.cs):line\s+(\d+)/g, file: 1, line: 2 },
  // 带盘符的绝对路径允许含空格（C:\Program Files\...）：其它模式遇到空格会把路径截断
  { lang: 'abs', re: new RegExp('([A-Za-z]:[\\\\/][^\\r\\n:()"\']*?\\.(?:' + EXTS + ')):(\\d+)', 'g'), file: 1, line: 2 },
  { lang: 'generic', re: new RegExp('((?<![\\w.])(?:[A-Za-z]:[\\\\/]|[\\\\/])[^\\s:()"\']+\\.(?:' + EXTS + ')):(\\d+)', 'g'), file: 1, line: 2 },
  { lang: 'generic-rel', re: new RegExp('([\\w./\\\\-]+\\.(?:' + EXTS + ')):(\\d+)', 'g'), file: 1, line: 2 },
];

const norm = (p) => String(p || '').replace(/\\/g, '/');

// 路径规范化：去掉 webpack:/// file:/// 之类前缀、开头的斜杠和 `.` 段。
function canon(p) {
  return norm(p).replace(/^[a-z]+:\/\/\/?/i, '').replace(/^\/+/, '').split('/').filter((s) => s && s !== '.').join('/');
}

// b 是否是 a 的路径尾巴（按路径段边界，不是单纯的字符串后缀）。
// 边界除了 /，还包括空格：`C:\Program Files\app\x.py` 被别的模式从空格处截短成 `Files\app\x.py`，那是同一帧。
function isPathSuffix(a, b) {
  if (!b) return false;
  return a === b || a.endsWith('/' + b) || a.endsWith(' ' + b);
}

// 多个文件的近期提交（各 n 条）：[hash, date, author, subject]。一次 git log 拿到全部文件的结果。
// 回看上限按文件数放大：-n 是「所有文件共用」的提交数上限，固定 600 的话，
// 一个只有 1 个提交的文件和一个有 601 个提交的文件一起查时，前者永远返回 []。
const LOG_COMMITS_MAX = 20000;
async function recentCommitsFor(worktree, files, n = 3) {
  const out = new Map(files.map((f) => [f, []]));
  if (!files.length) return out;
  const cap = Math.min(Math.max(LOG_COMMITS * files.length, LOG_COMMITS), LOG_COMMITS_MAX);
  const r = await runGitAsync(worktree, ['log', `-n`, String(cap), '--date=short', '--format=__C__%h|%ad|%an|%s', '--name-only', '--', ...files], { timeout: 60000 });
  if (!r.ok) return out;
  let cur = null;
  let seen = 0;
  for (const raw of r.stdout.split('\n')) {
    const line = raw.replace(/\r+$/, '');
    if (line.startsWith('__C__')) {
      seen++;
      const rest = line.slice(5);
      const p1 = rest.indexOf('|');
      const p2 = rest.indexOf('|', p1 + 1);
      const p3 = rest.indexOf('|', p2 + 1);
      cur = p3 < 0 ? [rest, '', '', ''] : [rest.slice(0, p1), rest.slice(p1 + 1, p2), rest.slice(p2 + 1, p3), rest.slice(p3 + 1)];
      continue;
    }
    if (!line.trim() || !cur) continue;
    const list = out.get(norm(line.trim()));
    if (list && list.length < n) list.push(cur);
  }
  out.capped = seen >= cap; // 回看满了上限：个别提交极多的文件可能还是不够 n 条
  return out;
}

// 仓库内受 git 管理的文件（遵守 .gitignore），用于把日志里的路径（常是绝对路径或构建路径）映射回仓库相对路径。
async function repoFiles(worktree) {
  const r = await runGitAsync(worktree, ['ls-files', '-z', '--cached', '--others', '--exclude-standard'], { timeout: 30000 });
  if (!r.ok) return [];
  return r.stdout.split('\0').map((s) => norm(s).trim()).filter(Boolean);
}

// 把日志里的文件路径解析成仓库相对路径。返回 { rel, lines, ambiguous, mapped } 或 null。
//   ambiguous：仓库里有多个同名文件，按路径匹配选了一个
//   mapped    ：日志路径与仓库路径写法不同（少了顶层目录等），按「结尾匹配」猜的
function resolveFile(worktree, rawFile, fileList) {
  let f = norm(rawFile);
  f = f.replace(/^[a-z]+:\/\/\/?/i, ''); // 去掉 webpack:/// 之类前缀
  const low = canon(f).toLowerCase();
  // 日志路径以仓库相对路径结尾（绝对路径 / 容器路径 / 构建路径都属这种）
  const matches = fileList.filter((rel) => {
    const r = rel.toLowerCase();
    return r === low || (low.length > 3 && low.endsWith('/' + r));
  });
  let rel = null;
  let mapped = false;
  let ambiguous = false;
  if (matches.length === 1) {
    rel = matches[0];
  } else if (matches.length > 1) {
    // 多个同名文件：精确相等优先；否则取路径最长（最具体）的那个，并标记歧义
    const exact = matches.find((r) => r.toLowerCase() === low);
    rel = exact || matches.sort((a, b) => b.length - a.length)[0];
    ambiguous = !exact; // 路径精确命中就是确定的，不能因为仓库里有同名文件就说「有歧义」
  }
  if (!rel) {
    // 日志里是相对路径但写法不同（如少了顶层目录）：再按「结尾匹配」试一次
    const suffix = fileList.filter((r) => low.endsWith('/' + r.toLowerCase()) || r.toLowerCase().endsWith('/' + low));
    if (suffix.length) {
      rel = suffix.sort((a, b) => b.length - a.length)[0];
      mapped = true;
      ambiguous = suffix.length > 1;
    }
  }
  if (!rel) return null;
  const lines = readLines(worktree, rel);
  if (!lines) return null;
  return { rel, lines: lines.raw || lines, ambiguous, mapped }; // .vue 要原文：模板 / 样式里的行也要能显示
}

// 从一段日志/堆栈文本里抽取 {lang, file, line, symbolHint} 帧（按「规范化路径 + 行号」去重）。
// 不同目录下的同名文件（a/models.py 与 b/models.py）即使行号相同也是两帧。
function parseStack(text) {
  return scanFrames(text, MAX_FRAMES);
}

function scanFrames(text, max) {
  const frames = [];
  const seen = new Set();
  for (const p of FRAME_PATTERNS) {
    p.re.lastIndex = 0;
    let m;
    while ((m = p.re.exec(text))) {
      const file = m[p.file ?? 1];
      const line = parseInt(m[p.line ?? 2], 10);
      if (!file || !line) continue;
      const c = canon(file);
      const dup = frames.findIndex((f) => f.line === line && (isPathSuffix(f._c, c) || isPathSuffix(c, f._c)));
      if (dup >= 0) {
        // 保留更具体的那个（路径更长的）：截短的路径是别的模式对同一帧的重复匹配
        if (c.length > frames[dup]._c.length) frames[dup] = { lang: p.lang, file, line, symbolHint: p.symbol ? m[p.symbol] : undefined, _c: c };
        continue;
      }
      frames.push({ lang: p.lang, file, line, symbolHint: p.symbol ? m[p.symbol] : undefined, _c: c });
      if (frames.length >= max) return frames.map(pub);
    }
  }
  return frames.map(pub);
}

const pub = ({ _c, ...f }) => f;

// 抽帧 + 是否因为超过上限被截断。日志里正好 20 帧不算截断：多扫一帧确认后面确实还有。
function parseStackMeta(text) {
  const frames = parseStack(text || '');
  return { frames, truncated: frames.length >= MAX_FRAMES && scanFrames(text || '', MAX_FRAMES + 1).length > MAX_FRAMES };
}

// /runtime 处理器：完全基于源码，零 CLI 进程；git 异步。
async function runtimeHandler(cfg, b, logText) {
  const { frames, truncated } = parseStackMeta(logText || '');
  const anchors = [];
  if (!frames.length) {
    return {
      branch: b.branch, indexedCommit: b.indexedCommit, frames: 0, anchors: [],
      hint: '日志里没有「文件:行号」形式的帧（支持 Python traceback、JS/Java/Go/.NET 堆栈、以及 path/file.py:123 这类写法）。纯业务文案的日志请改用 /evidence 做语义检索。',
    };
  }
  const fileList = await repoFiles(b.worktree);
  const defCache = new Map();
  // 先把所有帧解析成仓库文件，再用一次 git log 取齐全部文件的近期提交
  const resolvedAll = frames.map((f) => ({ f, r: resolveFile(b.worktree, f.file, fileList) }));
  const commitCache = await recentCommitsFor(b.worktree, [...new Set(resolvedAll.filter((x) => x.r).map((x) => x.r.rel))]);
  for (const { f, r: resolved } of resolvedAll) {
    if (!resolved) {
      anchors.push({ frame: f, symbols: [], recentCommits: [],
        note: '该文件不在这个分支的 worktree 里（路径对不上、已改名，或日志来自别的项目/分支）。可以给仓库相对路径重试。' });
      continue;
    }
    const { rel, lines } = resolved;
    const entry = { frame: f, file: rel, symbols: [], recentCommits: commitCache.get(rel) || [] };
    if (resolved.ambiguous) {
      // 日志路径没能精确对上仓库路径，仓库里又有多个同名文件：是按「最像」挑的一个
      entry.fileAmbiguous = true;
      entry.fileCandidates = fileList.filter((x) => path.basename(x).toLowerCase() === path.basename(rel).toLowerCase()).slice(0, 8);
    }
    if (resolved.mapped) entry.pathMapped = true; // 日志路径与仓库路径写法不同，按结尾匹配映射的
    if (commitCache.capped && entry.recentCommits.length < 3) entry.commitsCapped = true; // 回看上限满了，这个文件的提交列表可能不全
    if (f.line < 1 || f.line > lines.length) {
      entry.outOfRange = true;
      entry.note = `行号 ${f.line} 超出范围（该文件共 ${lines.length} 行）：日志对应的代码版本可能比当前分支新或旧，无法定位到函数。`;
      anchors.push(entry);
      continue;
    }
    let defs = defCache.get(rel);
    if (defs === undefined) {
      defs = scanDefs(b.worktree, rel) || [];
      defCache.set(rel, defs);
    }
    const enc = encloseLine(defs, f.line);
    if (enc) {
      const d = enc.def;
      const loc = defLocation(b.worktree, rel, d.name, d.line);
      const hintName = f.symbolHint ? String(f.symbolHint).split('.').pop() : null;
      entry.symbolHint = hintName || d.name;
      const sym = {
        name: d.name, filePath: rel, startLine: d.line, endLine: d.endLine, kind: d.kind,
        line: f.line, source: 'source-scan',
        lineAmbiguous: !!(loc && loc.ambiguous), // 同文件多处同名定义（如多个类都有 run）
      };
      if (d.decoratorLine) sym.decoratorLine = d.decoratorLine;
      entry.symbols = [sym];
      // 堆栈自带的函数名与源码定位结果不一致时如实标注（通常说明日志对应的代码版本不同）
      if (hintName && hintName !== d.name) entry.symbolMismatch = { fromStack: hintName, fromSource: d.name };
    } else {
      entry.note = '该行不在任何已识别的函数/类定义内（模块级代码，或顶层回调/未识别的定义形式），只能定位到文件。';
      entry.scope = 'module-level-or-unrecognized';
    }
    anchors.push(entry);
  }
  const located = anchors.filter((a) => a.symbols.length).length;
  return {
    branch: b.branch,
    indexedCommit: b.indexedCommit,
    frames: frames.length,
    ...(truncated ? { framesTruncated: true, framesNote: `日志里的帧超过 ${MAX_FRAMES} 个，只处理了前 ${MAX_FRAMES} 个` } : {}),
    anchors,
    hint: located
      ? `已定位 ${located}/${frames.length} 帧：看 anchors[].symbols[0] 的 name / filePath / startLine-endLine；要看调用方再调 GET /context?branch=&name=`
      : '没有帧能定位到函数：确认日志来自这个分支、路径是仓库内文件；也可以把报错文案交给 /evidence 做语义检索。',
  };
}

module.exports = { parseStack, parseStackMeta, recentCommitsFor, runtimeHandler, resolveFile, canon, FRAME_PATTERNS, MAX_FRAMES };
