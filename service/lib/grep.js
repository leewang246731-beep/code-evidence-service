// 精确文本检索：对分支 worktree 做固定字符串匹配（git grep -F），只搜已跟踪文件。
//
// 为什么需要它：报错文案、枚举值、日志格式串大多写在代码里（f-string / 常量），不是注释也不是文档，
// GitNexus 的符号检索和 RAG 的中文文档检索都覆盖不到。这里用 `git grep -n -F -e <原文>` 做逐字匹配，
// 返回「相对路径:行号:该行内容」，用户可以直接去核对。
'use strict';

const { runGitAsync } = require('./git');

const DEFAULT_MAX_LINES = 200;
const HARD_MAX_LINES = 1000;
const PER_FILE_MAX = 30;       // 单个文件最多报多少处（避免一个词在一个大文件里刷屏）
// 默认不搜的数据/生成物（要搜可以传 all=1）
const DEFAULT_EXCLUDES = ['*.json', '*.lock', '*.csv', '*.svg', '*.map', '*.min.js'];

// 解析 git grep 的 "path:line:content"。路径里一般不含冒号，但为了稳妥用非贪婪匹配到第一个「:数字:」。
function parseGitGrep(out) {
  const matches = [];
  for (const raw of String(out || '').split('\n')) {
    // git grep 会原样输出文件的行尾：CRLF 文件的每一行末尾带 \r，不清掉的话 (.*)$ 匹配不上，整行被静默丢弃
    const line = raw.replace(/\r+$/, '');
    if (!line) continue;
    const m = /^(.+?):(\d+):(.*)$/.exec(line);
    if (!m) continue;
    matches.push({ file: m[1].replace(/\\/g, '/'), line: parseInt(m[2], 10), text: m[3].trim().slice(0, 300) });
  }
  return matches;
}

async function grepHandler(cfg, b, q, opts = {}) {
  if (!q || !String(q).trim()) return { __http: 400, error: '缺少 q' };
  if (/[\u0000-\u0008\u000e-\u001f]/.test(String(q))) return { __http: 400, error: 'q 不能含控制字符' };
  const query = String(q).replace(/\r?\n$/, '');
  const maxLines = Math.min(Math.max(parseInt(opts.maxLines, 10) || DEFAULT_MAX_LINES, 1), HARD_MAX_LINES);
  const path = opts.path ? String(opts.path) : null;
  if (path && (path.startsWith('-') || path.includes('..') || /[\u0000-\u001f]/.test(path))) {
    return { __http: 400, error: 'path 参数不合法' };
  }
  const args = ['grep', '-n', '-F', '--max-count', String(PER_FILE_MAX), '-e', query, '--'];
  if (path) args.push(path);
  if (opts.all !== true) {
    for (const pat of DEFAULT_EXCLUDES) args.push(`:(exclude)${pat}`);
  }
  const r = await runGitAsync(b.worktree, args, { timeout: 30000 });
  if (!r.ok && r.code !== 1) {
    // git grep：0=有匹配，1=无匹配，其它才是错误
    return { __http: 502, error: r.stderr || r.error || 'git grep failed' };
  }
  const all = parseGitGrep(r.stdout);
  const matches = all.slice(0, maxLines);
  const files = [...new Set(all.map((m) => m.file))];
  return {
    branch: b.branch,
    query,
    path: path || null,
    total: all.length,
    files: files.slice(0, 100),
    filesTotal: files.length,
    truncated: all.length > matches.length,
    matches,
    note: '逐字精确匹配（区分大小写），只搜该分支已跟踪的文件；每条是「相对路径:行号:该行内容」。'
      + (opts.all === true ? '' : '默认不搜 json/lock/csv/svg/map/min.js（要搜请加 all=1）。'),
  };
}

module.exports = { grepHandler, parseGitGrep };
