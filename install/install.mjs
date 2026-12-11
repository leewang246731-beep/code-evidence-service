#!/usr/bin/env node
// ============================================================================
//  Code Evidence Service — one-click installer (cross-platform, zero deps)
//
//  Usage:
//    node install/install.mjs                     # interactive wizard (TTY)
//    node install/install.mjs --dry-run           # check environment only, write nothing
//    node install/install.mjs --root D:\evidence  # explicit install root
//    node install/install.mjs --branches my.json  # non-interactive, branch list from a file
//
//  What it does:
//    1. preflight checks        : Node >= 24, Git, Python >= 3.11, npm
//    2. npm install -g gitnexus@1.6.12   (public npm package, exact version the service is tested with)
//    3. python venv + pip deps  : jieba rank-bm25 chromadb pymysql pypdf python-docx numpy
//    4. scaffold install root   : daemon/ (service code + rendered config), pyenv/
//    5. render secrets.env      : paths auto-filled; you only paste embedding url/model/key/dims (+ optional MySQL)
//    6. optional                : Windows autostart registration, multi-client skill installation
//                                 (Claude Code / ZCode / Codex / DeepSeek Harness), MCP snippet
//    7. verify                  : node --check on daemon.js, python -m unittest for RAG tests
//
//  It never touches your git repositories (the service itself is strictly read-only too).
// ============================================================================
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import os from 'node:os';
import process from 'node:process';
import readline from 'node:readline';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const REPO = path.resolve(HERE, '..');
const SERVICE_SRC = path.join(REPO, 'service');
const CONFIG_SRC = path.join(REPO, 'config');
const GITNEXUS_VERSION = '1.6.12';

// ---------- tiny CLI arg parser ----------
const argv = process.argv.slice(2);
const flags = {};
for (let i = 0; i < argv.length; i++) {
  const a = argv[i];
  if (a === '--dry-run') flags.dryRun = true;
  else if (a === '--yes' || a === '--non-interactive') flags.yes = true;
  else if (a === '--root') flags.root = argv[++i];
  else if (a === '--branches') flags.branches = argv[++i];
  else if (a === '--port') flags.port = argv[++i];
  else if (a === '--rag-port') flags.ragPort = argv[++i];
  else if (a === '--no-autostart') flags.noAutostart = true;
  else if (a === '--no-skill') flags.noSkill = true;
  else if (a === '--help' || a === '-h') { printHelp(); process.exit(0); }
}
function printHelp() {
  console.log(`Code Evidence Service installer

Options:
  --root <dir>        install root (default: ./evidence-service)
  --branches <file>   JSON file with your branch list (skips the interactive wizard)
  --port <n>          daemon HTTP port (default 9999)
  --rag-port <n>      RAG service port (default 9998)
  --dry-run           check the environment and print the plan; write nothing
  --yes               non-interactive: never prompt, take defaults
  --no-autostart      skip Windows logon-task registration
  --no-skill          skip AI-skill installation (ZCode / Claude Code / Codex / DSH)
`);
}

// ---------- helpers ----------
const isWin = process.platform === 'win32';
function step(n, msg) { console.log(`\n[${n}] ${msg}`); }
function ok(msg) { console.log(`  ✓ ${msg}`); }
function warn(msg) { console.log(`  ! ${msg}`); }
function die(msg) { console.error(`  ✗ ${msg}`); process.exit(1); }
function run(cmd, args, opts = {}) {
  const r = spawnSync(cmd, args, { encoding: 'utf8', shell: isWin, ...opts });
  return { code: r.status, stdout: (r.stdout || '').trim(), stderr: (r.stderr || '').trim() };
}
// Run a fully-formed command string through the shell (safe for quoted paths).
function runShell(cmdString, opts = {}) {
  const r = spawnSync(cmdString, { encoding: 'utf8', shell: true, ...opts });
  return { code: r.status, stdout: (r.stdout || '').trim(), stderr: (r.stderr || '').trim() };
}
function firstLine(s) { return (s || '').split(/\r?\n/)[0].trim(); }
function ask(rl, q, def = '') {
  return new Promise((res) => rl.question(`${q}${def ? ` [${def}]` : ''}: `, (a) => res((a || def).trim())));
}
function checkVersion(v, minMajor, minMinor = 0) {
  const m = /v?(\d+)\.(\d+)\.(\d+)/.exec(v || '');
  if (!m) return false;
  const [maj, min] = [Number(m[1]), Number(m[2])];
  return maj > minMajor || (maj === minMajor && min >= minMinor);
}

// ========================================================================
async function main() {
  console.log('=== Code Evidence Service installer ===');
  console.log(`repo: ${REPO}`);
  const plan = {};

  // ---- [1] preflight -----------------------------------------------------
  step(1, 'Environment preflight');
  const nodeV = process.version;
  if (!checkVersion(nodeV, 24)) die(`Node.js >= 24 required, found ${nodeV}. Install from https://nodejs.org`);
  ok(`Node ${nodeV}`);
  plan.nodeExe = process.execPath;

  const git = run('git', ['--version']);
  if (git.code !== 0) die('git not found on PATH. Install from https://git-scm.com');
  ok(`git: ${firstLine(git.stdout)}`);

  // find a suitable python (>= 3.11; 3.13 tested). Prefer explicit minor versions:
  // chromadb wheels are best covered on 3.11–3.13, avoid a brand-new default 3.x.
  const pyCandidates = isWin
    ? ['py -3.13', 'py -3.12', 'py -3.11', 'python3.13', 'python3.12', 'python3.11', 'python', 'python3']
    : ['python3.13', 'python3.12', 'python3.11', 'python3', 'python'];
  let pyCmd = null, pyV = '';
  for (const c of pyCandidates) {
    const r = runShell(`${c} --version`);
    const m = /(\d+)\.(\d+)\.(\d+)/.exec(firstLine(r.stdout));
    if (r.code === 0 && m && checkVersion(`${m[1]}.${m[2]}.${m[3]}`, 3, 11)) {
      pyCmd = c;
      pyV = firstLine(r.stdout).replace(/^Python\s*/i, '');
      break;
    }
  }
  if (!pyCmd) die('Python >= 3.11 not found (3.13 tested). Install from https://www.python.org/downloads/');
  ok(`python: ${pyV} (${pyCmd})`);
  plan.pyCmd = pyCmd;

  const npm = run(isWin ? 'npm.cmd' : 'npm', ['--version']);
  if (npm.code !== 0) die('npm not found (should ship with Node.js).');
  ok(`npm ${firstLine(npm.stdout)}`);

  // ---- [2] install root + port sanity -------------------------------------
  for (const [label, v] of [['--port', flags.port], ['--rag-port', flags.ragPort]]) {
    if (v !== undefined && (!Number.isInteger(Number(v)) || Number(v) < 1 || Number(v) > 65535)) {
      die(label + ' must be an integer 1..65535, got: ' + v);
    }
  }
  if (flags.port && flags.ragPort && Number(flags.port) === Number(flags.ragPort)) die('--port and --rag-port must differ');
  step(2, 'Install root');
  // reject shell metacharacters in --root: parts of it end up inside quoted shell
  // command strings (venv/pip/node-check); spaces are fine, these chars are not.
  if (flags.root && /[&|;$<>"'`]/.test(flags.root)) {
    die("--root contains shell metacharacters (& | ; $ < > quote backtick) — choose a plain path (spaces are fine)");
  }
  const root = path.resolve(flags.root || path.join(process.cwd(), 'evidence-service'));
  console.log(`  root: ${root}`);
  if (fs.existsSync(path.join(root, 'daemon', 'daemon.js')) && !flags.dryRun) {
    warn('target already looks installed; proceeding will overwrite rendered files (source files are re-copied)');
  }
  const daemonHome = path.join(root, 'daemon');
  const pyenv = path.join(root, 'pyenv');
  plan.root = root; plan.daemonHome = daemonHome; plan.pyenv = pyenv;

  // ---- [3] GitNexus CLI (public npm) -------------------------------------
  step(3, `GitNexus CLI ${GITNEXUS_VERSION} (public npm package)`);
  const chk = run(isWin ? 'npm.cmd' : 'npm', ['view', `gitnexus@${GITNEXUS_VERSION}`, 'version']);
  if (chk.code !== 0) die(`npm registry unreachable or gitnexus@${GITNEXUS_VERSION} missing: ${firstLine(chk.stderr)}`);
  ok(`available on npm: ${firstLine(chk.stdout)}`);
  let cliJs = null;
  if (!flags.dryRun) {
    const inst = run(isWin ? 'npm.cmd' : 'npm', ['install', '-g', `gitnexus@${GITNEXUS_VERSION}`]);
    if (inst.code !== 0) die(`npm install -g gitnexus failed: ${firstLine(inst.stderr)}`);
    ok('npm install -g gitnexus@' + GITNEXUS_VERSION);
    const rootOut = run(isWin ? 'npm.cmd' : 'npm', ['root', '-g']);
    const npmRoot = firstLine(rootOut.stdout);
    cliJs = path.join(npmRoot, 'gitnexus', 'dist', 'cli', 'index.js');
    if (!fs.existsSync(cliJs)) die(`gitnexus CLI entry not found at ${cliJs}`);
    ok(`cli entry: ${cliJs}`);
  } else {
    ok('(dry-run) would run: npm install -g gitnexus@' + GITNEXUS_VERSION);
  }
  plan.cliJs = cliJs;

  // ---- [4] python venv + deps -------------------------------------------
  step(4, 'Python virtual environment + dependencies');
  if (!flags.dryRun) {
    fs.mkdirSync(root, { recursive: true });
    // pyCmd may be multi-token (e.g. "py -3.11") — never wrap the whole thing in quotes;
    // it either resolves from PATH ('py', 'python') or was matched from PATH with no spaces.
    const venv = runShell(`${pyCmd} -m venv "${pyenv}"`);
    if (venv.code !== 0) die(`python -m venv failed: ${firstLine(venv.stderr)}`);
    ok(`venv: ${pyenv}`);
  } else ok('(dry-run) would create venv at ' + pyenv);
  const pyExe = isWin ? path.join(pyenv, 'Scripts', 'python.exe') : path.join(pyenv, 'bin', 'python');
  plan.pyExe = pyExe;
  const reqs = path.join(REPO, 'service', 'rag', 'requirements.txt');
  if (!flags.dryRun) {
    const pip = runShell(`"${pyExe}" -m pip install --upgrade pip -q`);
    if (pip.code !== 0) warn('pip self-upgrade failed (continuing)');
    const r2 = fs.existsSync(reqs)
      ? runShell(`"${pyExe}" -m pip install -q -r "${reqs}"`)
      : runShell(`"${pyExe}" -m pip install -q jieba rank-bm25 chromadb==1.5.9 pymysql pypdf python-docx numpy`);
    if (r2.code !== 0) die(`pip install failed: ${firstLine(r2.stderr)} (hint: behind a proxy, try no_proxy=pypi.org,files.pythonhosted.org or PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple)`);
    ok('python deps installed (jieba, rank-bm25, chromadb, pymysql, pypdf, python-docx, numpy)');
  } else ok('(dry-run) would pip install jieba rank-bm25 chromadb==1.5.9 pymysql pypdf python-docx numpy');

  // ---- [5] scaffold + render configs ------------------------------------
  step(5, 'Scaffold install root and render configuration');
  const port = flags.port || '9999';
  const ragPort = flags.ragPort || '9998';
  plan.port = port; plan.ragPort = ragPort;
  // effective ports: CLI flag wins, then branches file, then default
  let effPort = Number(flags.port || branches?.port || port);
  let effRagPort = Number(flags.ragPort || branches?.ragPort || ragPort);

  let branches = null;
  if (flags.branches) {
    try {
      branches = JSON.parse(fs.readFileSync(flags.branches, 'utf8'));
    } catch (e) {
      die(`cannot read --branches file "${flags.branches}": ${e.message}`);
    }
    if (!branches || !Array.isArray(branches.branches)) die('--branches file must be an object like branches.example.json');
  } else if (!flags.yes && !flags.dryRun && process.stdin.isTTY) {
    const rl = readline.createInterface({ input: process.stdin, output: process.stdout });
    branches = JSON.parse(fs.readFileSync(path.join(CONFIG_SRC, 'branches.example.json'), 'utf8'));
    branches.branches = [];
    console.log('  Interactive branch wizard (empty branch name to finish).');
    let slot = 65; // 'A'
    for (;;) {
      const br = await ask(rl, `branch name (e.g. origin branch like feature/x) [slot ${String.fromCharCode(slot)}]`, '');
      if (!br) break;
      const wt = await ask(rl, '  index worktree (absolute path, MUST be a dedicated dir)', '');
      const alias = await ask(rl, '  index alias (used as /rag repo param)', '');
      const mode = await ask(rl, '  mode: branch|detached', 'branch');
      branches.branches.push({ branch: br, worktree: wt, storage: path.join(root, 'index', String.fromCharCode(slot).toLowerCase()), name: alias || `repo_${String.fromCharCode(slot).toLowerCase()}`, mode });
      slot++;
    }
    rl.close();
    if (branches.branches.length === 0) { warn('no branches given — rendering the example file for manual editing'); branches = null; }
  }
  plan.branchCount = branches ? branches.branches.length : 0;

  if (!flags.dryRun) {
    fs.mkdirSync(daemonHome, { recursive: true });
    for (const d of ['logs', 'run', 'data']) fs.mkdirSync(path.join(daemonHome, d), { recursive: true });
    // preserve user-edited files when reinstalling over an existing deployment
    for (const keep of ['secrets.env', 'branches.json']) {
      const p = path.join(daemonHome, keep);
      if (fs.existsSync(p)) fs.copyFileSync(p, p + '.user.bak');
    }
    // copy service code
    fs.cpSync(path.join(SERVICE_SRC, 'daemon.js'), path.join(daemonHome, 'daemon.js'));
    fs.cpSync(path.join(SERVICE_SRC, 'lib'), path.join(daemonHome, 'lib'), { recursive: true });
    fs.cpSync(path.join(SERVICE_SRC, 'rag'), path.join(daemonHome, 'rag'), { recursive: true });
    if (isWin) {
      fs.cpSync(path.join(SERVICE_SRC, 'load-env.cmd'), path.join(daemonHome, 'load-env.cmd'));
      fs.cpSync(path.join(SERVICE_SRC, 'secrets-dump.js'), path.join(daemonHome, 'secrets-dump.js'));
    }
    fs.cpSync(path.join(SERVICE_SRC, 'glossary.json'), path.join(daemonHome, 'glossary.json'));
    // render branches.json — the example template is the BASE (it carries the env block
    // and all validation-required fields); a --branches file only overrides branches[]
    // (plus optional top-level scalars), never deletes required sections.
    const brTemplate = JSON.parse(fs.readFileSync(path.join(CONFIG_SRC, 'branches.example.json'), 'utf8'));
    const rendered = JSON.parse(JSON.stringify(brTemplate));
    if (branches) {
      for (const k of ['host', 'port', 'pollIntervalSeconds', 'ragPort', 'analyzeTimeoutSeconds', 'analyzeConcurrency', 'analyzeStallSeconds']) {
        if (branches[k] !== undefined) rendered[k] = branches[k];
      }
      rendered.branches = branches.branches;
    }
    // storage parent directories must exist (config validation requires it)
    for (const b of rendered.branches || []) {
      if (b.storage && !b.storage.includes('<')) fs.mkdirSync(path.dirname(path.resolve(b.storage)), { recursive: true });
    }
    rendered.host = '127.0.0.1';
    rendered.port = effPort;
    rendered.ragPort = effRagPort;
    rendered.nodeExe = '${GITNEXUS_NODE_EXE}';
    rendered.gitnexusCli = '${GITNEXUS_CLI_JS}';
    rendered.logDir = '${GITNEXUS_DAEMON_HOME}/logs';
    rendered.runDir = '${GITNEXUS_DAEMON_HOME}/run';
    rendered.layersPath = '${GITNEXUS_DAEMON_HOME}/layers.json';
    rendered.glossaryPath = '${GITNEXUS_DAEMON_HOME}/glossary.json';
    if (rendered.profile?.pythonExe !== undefined) rendered.profile.pythonExe = '${GITNEXUS_PYTHON_EXE}';
    if (rendered.rea) rendered.rea.nodeExe = '${GITNEXUS_NODE_EXE}';
    fs.writeFileSync(path.join(daemonHome, 'branches.json'), JSON.stringify(rendered, null, 2) + '\n');
    // render rag_config.json
    const ragT = JSON.parse(fs.readFileSync(path.join(CONFIG_SRC, 'rag_config.example.json'), 'utf8'));
    ragT.port = effRagPort;
    ragT.chromaDir = '${GITNEXUS_DAEMON_HOME}/rag/chroma-data';
    if (branches) ragT.repos = branches.branches.map((b) => ({ repo: b.name, worktree: b.worktree, branch: b.branch }));
    fs.writeFileSync(path.join(daemonHome, 'rag', 'rag_config.json'), JSON.stringify(ragT, null, 2) + '\n');
    // layers + glossary seed
    fs.cpSync(path.join(CONFIG_SRC, 'layers.example.json'), path.join(daemonHome, 'layers.json'));
    // render secrets.env (paths filled; keys left as placeholders)
    let sec = fs.readFileSync(path.join(CONFIG_SRC, 'secrets.env.example'), 'utf8');
    sec = sec
      .replace(/^GITNEXUS_NODE_EXE=.*$/m, `GITNEXUS_NODE_EXE=${plan.nodeExe}`)
      .replace(/^GITNEXUS_CLI_JS=.*$/m, `GITNEXUS_CLI_JS=${plan.cliJs}`)
      .replace(/^GITNEXUS_OFFLINE_HOME=.*$/m, `GITNEXUS_OFFLINE_HOME=${path.join(root, 'gn-offline')}`)
      .replace(/^GITNEXUS_DAEMON_HOME=.*$/m, `GITNEXUS_DAEMON_HOME=${daemonHome}`)
      .replace(/^GITNEXUS_PYTHON_EXE=.*$/m, `GITNEXUS_PYTHON_EXE=${plan.pyExe}`);
    fs.writeFileSync(path.join(daemonHome, 'secrets.env'), sec);
    // windows launchers
    if (isWin) {
      const ragCmd = fs.readFileSync(path.join(CONFIG_SRC, 'rag-server.example.cmd'), 'utf8')
        .replaceAll('<DAEMON_HOME>', daemonHome).replaceAll('<PYTHON_EXE>', plan.pyExe);
      fs.writeFileSync(path.join(daemonHome, 'rag', 'rag-server.cmd'), ragCmd);
      // GitNexus MCP launcher for the npm-install layout (node + resolved cli.js).
      // The offline-package template in config/ is only for offline GitNexus distributions.
      const gnLauncher = [
        '@echo off',
        'rem GitNexus MCP stdio launcher (npm install layout). The embedding key comes from',
        'rem secrets.env next to this script via load-env.cmd - never stored here.',
        'setlocal disableDelayedExpansion',
        'set "DAEMON_HOME=' + daemonHome + '"',
        'if exist "%DAEMON_HOME%\\load-env.cmd" call "%DAEMON_HOME%\\load-env.cmd"',
        'set "GITNEXUS_NO_UPDATE_NOTIFIER=1"',
        'set "GITNEXUS_FTS_CJK_SEGMENTATION=none"',
        'if not "%~1"=="" set "GITNEXUS_MCP_DEFAULT_REPO=%~1"',
        '"' + plan.nodeExe + '" "' + plan.cliJs + '" mcp %*',
        'endlocal',
      ].join('\r\n');
      fs.writeFileSync(path.join(daemonHome, 'gitnexus-mcp.cmd'), gnLauncher);
    }
    ok(`service deployed to ${daemonHome}`);
    if (!branches) warn('branches.json is still the EXAMPLE file — edit it, then rerun: node daemon.js check');
    warn('secrets.env: paste your embedding url / model / key / dims (any OpenAI-compatible /embeddings). MySQL is optional. See docs/EMBEDDING.zh-CN.md');
  } else {
    ok('(dry-run) would deploy service + rendered branches.json / rag/rag_config.json / secrets.env to ' + daemonHome);
  }

  // ---- [6] optional extras ----------------------------------------------
  step(6, 'Optional extras');
  const isWinReal = isWin && !flags.dryRun;
  if (isWinReal && !flags.noAutostart) {
    const ps = path.join(root, 'install-autostart.ps1');
    const tpl = fs.readFileSync(path.join(CONFIG_SRC, 'install-autostart.example.ps1'), 'utf8');
    fs.writeFileSync(ps, tpl);
    ok(`autostart script copied: ${ps} (run it with -DaemonHome -NodeExe -PythonExe to register logon tasks)`);
  }
  if (!flags.noSkill && !flags.dryRun) {
    // multi-client skill installation: Claude Code / ZCode / Codex / DeepSeek Harness
    const skillSrc = path.join(REPO, 'skills', 'code-evidence');
    const targets = [
      ['Claude Code', path.join(os.homedir(), '.claude', 'skills', 'code-evidence')],
      ['ZCode', path.join(os.homedir(), '.zcode', 'skills', 'code-evidence')],
      ['Codex', path.join(os.homedir(), '.codex', 'skills', 'code-evidence')],
    ];
    // DeepSeek Harness: detect common install roots, copy into its skills dir when found
    const dshCandidates = [
      process.env.DSH_HOME,
      path.join(process.env.USERPROFILE || os.homedir(), 'DeepSeekHarness'),
      'D:\\DeepSeekHarness',
    ].filter(Boolean);
    for (const c of dshCandidates) {
      if (fs.existsSync(c)) targets.push(['DeepSeek Harness', path.join(c, 'skills', 'code-evidence')]);
    }
    let done = 0;
    const installed = [];
    for (const [label, t] of targets) {
      try { fs.cpSync(skillSrc, t, { recursive: true }); done++; installed.push(label); } catch { /* ignore */ }
    }
    ok(done ? `skill copied to ${done} client(s): ${installed.join(', ')}` : 'skill copy skipped (no known skills dir)');
    if (!installed.includes('DeepSeek Harness')) {
      console.log(`  (DeepSeek Harness: skills dir not auto-detected — copy ${skillSrc} into your DSH skills directory manually, see docs/CLIENTS.zh-CN.md)`);
    }
  }
  if (!flags.dryRun) {
    fs.cpSync(path.join(REPO, 'mcp', 'evidence-mcp.mjs'), path.join(daemonHome, 'evidence-mcp.mjs'));
    const mcpJson = JSON.stringify({
      mcpServers: {
        'code-evidence': {
          command: plan.nodeExe,
          args: [path.join(daemonHome, 'evidence-mcp.mjs')],
          env: { EVIDENCE_BASE_URL: `http://127.0.0.1:${effPort}` },
        },
      },
    }, null, 2);
    fs.writeFileSync(path.join(root, 'mcp-config-snippet.json'), mcpJson + '\n');
    console.log(`  MCP (full dual-path evidence) — snippet written to ${path.join(root, 'mcp-config-snippet.json')}`);
    console.log(`  Per-client wiring (Claude Code / ZCode / Codex / DeepSeek Harness): docs/CLIENTS.zh-CN.md`);
  }

  // ---- [7] verify --------------------------------------------------------
  step(7, 'Verification');
  const daemonJs = path.join(daemonHome, 'daemon.js');
  if (!flags.dryRun) {
    const c1 = runShell(`"${plan.nodeExe}" --check "${daemonJs}"`);
    if (c1.code !== 0) die(`daemon.js syntax check failed: ${firstLine(c1.stderr)}`);
    ok('daemon.js syntax OK');
    const c2 = runShell(`"${plan.pyExe}" -m unittest discover -s "${path.join(daemonHome, 'rag')}" -p "test_*.py"`);
    ok(c2.code === 0 ? 'RAG python unit tests passed' : `RAG unit tests exited ${c2.code} (see output above; test_rag auto-skips before deployment)`);
    console.log(`
=== NEXT STEPS ===
  1) edit ${path.join(daemonHome, 'secrets.env')}  → paste GITNEXUS_EMBEDDING_URL / MODEL / API_KEY / DIMS (docs/EMBEDDING.zh-CN.md; MySQL optional)
  2) edit ${path.join(daemonHome, 'branches.json')}  → your branches (skip if the wizard already wrote it)
  3) validate:  node daemon.js check         (in ${daemonHome})
  4) start RAG (win):  rag\\rag-server.cmd     (or: ${plan.pyExe} rag\\rag_server.py)
  5) start daemon:     node daemon.js         (or register autostart)
  6) verify:  curl http://127.0.0.1:${effPort}/status
              curl -G --data-urlencode "branch=<your-branch>" --data-urlencode "q=<keyword>" http://127.0.0.1:${effPort}/evidence
  7) MCP config snippet: ${path.join(root, 'mcp-config-snippet.json')}  (per-client: docs/CLIENTS.zh-CN.md)
`);
  } else {
    ok('(dry-run) verification would run: node --check daemon.js + python -m unittest (rag)');
    console.log('\n(dry-run) no files were written. Re-run without --dry-run to install.');
  }

  console.log(`\n=== ${flags.dryRun ? 'DRY-RUN COMPLETE' : 'INSTALL COMPLETE'} ===`);
}

main().catch((e) => { console.error(e); process.exit(1); });
