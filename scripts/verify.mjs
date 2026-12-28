#!/usr/bin/env node
// 统一验证入口（唯一总入口；本地与 CI 都调用它）。
//
//   node scripts/verify.mjs [--out <file>] [--python <exe>] [--mutation]
//
// 依次执行（任一步失败 → 整体 exit 1，不隐藏）：
//   1) js-syntax   : 仓库内全部 .js/.mjs/.cjs 的 node --check 语法检查
//   2) js-tests    : 仓库内 *.test.{js,mjs,cjs} 的 node --test
//   3) py-evolution: evolution/test 单测（python -m unittest discover -s evolution/test -t evolution/test）
//   4) py-rag      : service/rag 单测（python -m unittest discover -s service/rag -t service/rag -p "test_*.py"）
//   5) secret-scan : node scripts/secret-scan.mjs（密钥/个人路径/内部名扫描）
//   6) mutation-smoke（仅 --mutation）: python scripts/mutation_smoke.py（零依赖变异测试冒烟，docs/adr/0006）
//
// Python 解释器选择：--python 参数 > 环境变量 VERIFY_PYTHON > 候选探测（Windows 先 py -3.11，再 py -3；其他平台 python3/python）。
// 探测方式：跑 `-c "import sys;print(sys.version_info[:2])"` 且 exit 0 才算可用（排除 Windows 应用商店占位符）。
// 设计依据：docs/adr/0002-verify-single-entry-and-tests-in-repo.md
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import process from 'node:process';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const SKIP_DIRS = new Set(['.git', 'node_modules', 'dist', '__pycache__', '.venv', 'venv']);
const NODE = process.execPath;

function parseArgs(argv) {
  const opts = { out: null, python: null, mutation: false };
  for (let i = 0; i < argv.length; i += 1) {
    const a = argv[i];
    if (a === '--out') opts.out = argv[++i];
    else if (a === '--python') opts.python = argv[++i];
    else if (a === '--mutation') opts.mutation = true;
    else if (a === '--help' || a === '-h') {
      console.log('用法：node scripts/verify.mjs [--out <file>] [--python <exe>] [--mutation]');
      process.exit(0);
    }
  }
  return opts;
}

function walk(dir, out) {
  for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
    if (e.isDirectory()) {
      if (SKIP_DIRS.has(e.name)) continue;
      walk(path.join(dir, e.name), out);
    } else if (e.isFile()) {
      out.push(path.join(dir, e.name));
    }
  }
  return out;
}

function run(cmd, args, timeoutMs = 300000) {
  const r = spawnSync(cmd, args, { cwd: ROOT, encoding: 'utf8', timeout: timeoutMs, maxBuffer: 64 * 1024 * 1024 });
  return {
    ok: !r.error && r.status === 0,
    status: r.status,
    error: r.error ? String(r.error.message || r.error) : null,
    stdout: r.stdout || '',
    stderr: r.stderr || '',
  };
}

function tail(text, n = 12) {
  const lines = String(text || '').trimEnd().split(/\r?\n/);
  return lines.slice(-n).join('\n');
}

function pySummary(out) {
  const text = String(out || '').replace(/\r/g, '');
  const m = text.match(/Ran (\d+) tests? in [\d.]+s\s*\n+\s*(OK[^\n]*|FAILED[^\n]*)/);
  if (m) return `Ran ${m[1]} tests · ${m[2].trim()}`;
  return tail(text, 3).replace(/\s+/g, ' ').trim();
}

function pickPython(opts) {
  const candidates = [];
  if (opts.python) candidates.push([opts.python]);
  else if (process.env.VERIFY_PYTHON) candidates.push([process.env.VERIFY_PYTHON]);
  else if (process.platform === 'win32') candidates.push(['py', '-3.11'], ['py', '-3'], ['python'], ['python3']);
  else candidates.push(['python3'], ['python']);
  const probed = [];
  for (const c of candidates) {
    const r = spawnSync(c[0], [...c.slice(1), '-c', 'import sys;print("%d.%d" % sys.version_info[:2])'], {
      cwd: ROOT,
      encoding: 'utf8',
      timeout: 15000,
    });
    const ver = (r.stdout || '').trim();
    if (!r.error && r.status === 0 && /^3\.\d+$/.test(ver)) return { cmd: c[0], args: c.slice(1), version: ver, probed };
    probed.push(`${c.join(' ')} → ${r.error ? 'not-run' : `exit=${r.status} ${ver || (r.stderr || '').trim().split(/\r?\n/)[0] || ''}`.trim()}`);
  }
  return { cmd: null, args: [], version: null, probed };
}

function main() {
  const opts = parseArgs(process.argv.slice(2));
  const t0 = Date.now();
  const lines = [];
  const say = (s = '') => {
    console.log(s);
    lines.push(s);
  };
  const steps = [];
  const addStep = (name, ok, detail, body) => {
    steps.push({ name, ok, detail });
    say(`[${ok ? 'PASS' : 'FAIL'}] ${name} — ${detail}`);
    if (!ok && body) say(indent(tail(body, 40)));
  };
  const indent = (s) => String(s).split(/\r?\n/).map((l) => '    ' + l).join('\n');

  say(`== verify ==  repo: ${ROOT}`);
  say(`node ${process.version} / ${process.platform}`);

  // ---------- Python 解释器 ----------
  const py = pickPython(opts);
  say(`python: ${py.cmd ? `${[py.cmd, ...py.args].join(' ')} (${py.version})` : 'NOT FOUND'}` +
      (py.cmd ? '' : `  [probed: ${py.probed.join(' | ')}]`));
  if (!py.cmd) {
    addStep('python-env', false, '没有可用的 Python 3 解释器', '探测记录：\n' + py.probed.join('\n'));
  }

  // ---------- 1) JS 语法 ----------
  const allFiles = walk(ROOT, []);
  const jsFiles = allFiles.filter((f) => /\.(js|mjs|cjs)$/.test(f));
  const badSyntax = [];
  for (const f of jsFiles) {
    const r = run(NODE, ['--check', f], 60000);
    if (!r.ok) badSyntax.push({ file: path.relative(ROOT, f).replaceAll('\\', '/'), msg: tail(r.stderr || r.stdout || r.error, 6) });
  }
  addStep('js-syntax', badSyntax.length === 0,
    badSyntax.length === 0 ? `${jsFiles.length} 个文件全部 --check 通过` : `${badSyntax.length}/${jsFiles.length} 个文件语法失败`,
    badSyntax.map((b) => `${b.file}\n${b.msg}`).join('\n\n'));

  // ---------- 2) JS 测试 ----------
  const jsTestFiles = allFiles.filter((f) => /\.test\.(js|mjs|cjs)$/.test(f));
  if (jsTestFiles.length === 0) {
    addStep('js-tests', false, '仓库里没有任何 *.test.{js,mjs,cjs} 测试文件', '');
  } else {
    const rels = jsTestFiles.map((f) => path.relative(ROOT, f).replaceAll('\\', '/'));
    const r = run(NODE, ['--test', ...rels], 300000);
    const summary = (r.stdout || '').split(/\r?\n/).filter((l) => /^ℹ (tests|pass|fail|skipped|duration_ms)/.test(l)).join(' · ');
    addStep('js-tests', r.ok, `${rels.length} 个测试文件 · ${summary || `exit=${r.status}`}`, (r.stdout || '') + '\n' + (r.stderr || '') + '\n' + (r.error || ''));
  }

  // ---------- 3) Python：evolution 单测 ----------
  if (py.cmd) {
    const r = run(py.cmd, [...py.args, '-m', 'unittest', 'discover', '-s', 'evolution/test', '-t', 'evolution/test']);
    const summaryLine = pySummary((r.stderr || '') + '\n' + (r.stdout || ''));
    addStep('py-evolution', r.ok, `unittest discover evolution/test · ${summaryLine || `exit=${r.status}`}`, (r.stdout || '') + '\n' + (r.stderr || '') + '\n' + (r.error || ''));
  }
  // ---------- 4) Python：rag 单测 ----------
  if (py.cmd) {
    const r = run(py.cmd, [...py.args, '-m', 'unittest', 'discover', '-s', 'service/rag', '-t', 'service/rag', '-p', 'test_*.py']);
    const summaryLine = pySummary((r.stderr || '') + '\n' + (r.stdout || ''));
    addStep('py-rag', r.ok, `unittest discover service/rag · ${summaryLine || `exit=${r.status}`}`, (r.stdout || '') + '\n' + (r.stderr || '') + '\n' + (r.error || ''));
  }

  // ---------- 5) 密钥扫描 ----------
  {
    const r = run(NODE, [path.join(ROOT, 'scripts', 'secret-scan.mjs')]);
    const last = tail(r.stdout || r.stderr || '', 2).replace(/\s+/g, ' ').trim();
    addStep('secret-scan', r.ok, last || `exit=${r.status}`, (r.stdout || '') + '\n' + (r.stderr || '') + '\n' + (r.error || ''));
  }

  // ---------- 6) 变异测试冒烟（可选：--mutation；默认不跑） ----------
  if (opts.mutation) {
    if (!py.cmd) {
      addStep('mutation-smoke', false, '没有可用的 Python 解释器');
    } else {
      const r = run(py.cmd, [...py.args, path.join(ROOT, 'scripts', 'mutation_smoke.py')], 300000);
      const last = tail(r.stdout || r.stderr || '', 2).replace(/\s+/g, ' ').trim();
      addStep('mutation-smoke', r.ok, last || `exit=${r.status}`, (r.stdout || '') + '\n' + (r.stderr || '') + '\n' + (r.error || ''));
    }
  }

  const passed = steps.filter((s) => s.ok).length;
  const secs = ((Date.now() - t0) / 1000).toFixed(1);
  say('');
  say(`== SUMMARY ==  ${passed}/${steps.length} 步通过 · ${secs}s`);
  for (const s of steps) say(`  ${s.ok ? '✔' : '✖'} ${s.name} — ${s.detail}`);
  const ok = steps.length > 0 && passed === steps.length;

  if (opts.out) {
    const outPath = path.resolve(ROOT, opts.out);
    fs.mkdirSync(path.dirname(outPath), { recursive: true });
    fs.writeFileSync(outPath, lines.join('\n') + '\n', 'utf8');
    say(`report written: ${outPath}`);
  }
  process.exit(ok ? 0 : 1);
}

main();
