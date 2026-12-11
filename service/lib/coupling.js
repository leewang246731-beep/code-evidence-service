// 变更耦合 / 热点：用 git log 离线算「历史上总一起改的文件」与「churn×体积」热点。
'use strict';

const fs = require('fs');
const path = require('path');
const { runGitAsync } = require('./git');

const tick = () => new Promise((resolve) => setImmediate(resolve));

// 解析 git log -N --no-merges --name-only 为 commits[]：{hash, author, date, files[]}。
// 异步：git log 要跑几百毫秒，同步版会卡住整个服务（期间 /status 也没响应）。
async function gitLogFiles(worktree, maxCommits = 2000) {
  const r = await runGitAsync(worktree, ['log', `-${maxCommits}`, '--no-merges', '--name-only', '--pretty=format:@@%H|%an|%ad', '--date=short'], { timeout: 120000 });
  if (!r.ok) return { error: r.stderr || 'git log failed', commits: [] };
  const commits = [];
  let cur = null;
  for (const line of r.stdout.split('\n')) {
    const ln = line.replace(/\r+$/, '');
    if (ln.startsWith('@@')) {
      if (cur) commits.push(cur);
      const [hash, author, date] = ln.slice(2).split('|');
      cur = { hash, author, date, files: [] };
    } else if (ln.trim() && cur) {
      cur.files.push(ln.trim());
    }
  }
  if (cur) commits.push(cur);
  return { commits };
}

// 共变报告：code-maat 公式 shared ÷ min(revisions[a], revisions[b])，≥3 次共变且 ≥0.3 才稳定。
// opts.hotspotsOnly：只要热点（churn×体积）时不算文件两两共变——那一层是平方级的，/hotspots 用不上。
async function couplingReport(worktree, targetFile, opts = {}) {
  const { commits, error } = await gitLogFiles(worktree, opts.maxCommits || 2000);
  if (error) return { error };
  const wantPairs = !opts.hotspotsOnly;
  const revisions = new Map();
  const authors = new Map();
  const pairCount = new Map();
  for (let ci = 0; ci < commits.length; ci++) {
    if (ci % 100 === 99) await tick(); // 让出事件循环：几千个提交的统计不卡住其它请求
    const c = commits[ci];
    const files = [...new Set(c.files)].slice(0, 30); // 跳过超大提交（批量格式化）
    for (const f of files) {
      revisions.set(f, (revisions.get(f) || 0) + 1);
      if (!authors.has(f)) authors.set(f, new Map());
      const am = authors.get(f);
      am.set(c.author, (am.get(c.author) || 0) + 1);
    }
    if (!wantPairs) continue;
    for (let i = 0; i < files.length; i++) {
      for (let j = i + 1; j < files.length; j++) {
        const key = files[i] < files[j] ? `${files[i]}||${files[j]}` : `${files[j]}||${files[i]}`;
        pairCount.set(key, (pairCount.get(key) || 0) + 1);
      }
    }
  }
  const norm = (p) => String(p).replace(/\\/g, '/');
  const pairs = [...pairCount.entries()]
    .map(([k, shared]) => {
      const [a, b] = k.split('||');
      const minRev = Math.min(revisions.get(a) || 1, revisions.get(b) || 1);
      return { a, b, shared, coupling: +(shared / minRev).toFixed(3), minRev };
    })
    .filter((p) => p.shared >= (opts.minShared || 3) && p.coupling >= 0.3)
    .sort((x, y) => y.coupling - x.coupling || y.shared - x.shared);

  if (targetFile) {
    const t = norm(targetFile).toLowerCase();
    const related = pairs
      .filter((p) => norm(p.a).toLowerCase().endsWith(t) || norm(p.b).toLowerCase().endsWith(t))
      .slice(0, opts.limit || 10)
      .map((p) => ({ file: norm(p.a).toLowerCase().endsWith(t) ? p.b : p.a, coupling: p.coupling, sharedCommits: p.shared }));
    const matchedKey = [...authors.keys()].find((k) => norm(k).toLowerCase().endsWith(t)) || '';
    const am = authors.get(matchedKey) || new Map();
    const authorList = [...am.entries()].sort((x, y) => y[1] - x[1]);
    const total = authorList.reduce((s, [, n]) => s + n, 0) || 1;
    return {
      target: targetFile,
      revisions: revisions.get([...revisions.keys()].find((k) => norm(k).toLowerCase().endsWith(t))) || 0,
      coupledFiles: related,
      authors: authorList.slice(0, 5).map(([name, n]) => ({ name, commits: n, share: +(n / total).toFixed(2) })),
      hint: related.length ? '这些文件历史上与目标文件一起被改；排查时可优先看它们的近期提交' : '未发现稳定耦合（可能是新文件或提交数不足）',
    };
  }

  const sizeOf = (rel) => {
    try { return fs.statSync(path.join(worktree, rel)).size; } catch { return 0; }
  };
  const scored = [...revisions.entries()].map(([file, rev]) => {
    const bytes = sizeOf(file); // 每个文件只 stat 一次（旧版算了两遍）
    return { file, revisions: rev, bytes, score: +(rev * Math.log10(1 + bytes)).toFixed(1) };
  });
  scored.sort((a, b) => b.score - a.score);
  const hotspots = scored.slice(0, opts.limit || 15);
  return { analyzedCommits: commits.length, hotspots, topCouplings: wantPairs ? pairs.slice(0, opts.limit || 15) : [] };
}

module.exports = { gitLogFiles, couplingReport };
