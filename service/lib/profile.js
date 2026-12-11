// 性能/并发「慢」证据：静态疑似热点（零依赖）+ cProfile / node --cpu-prof 按需采样。
//
// 安全边界（C1 加固）：本端点会代跑命令，是整个服务里唯一能执行代码的地方，所以规则收紧为
//   1) 默认关闭（config profile.enabled 必须显式为 true）；
//   2) command[0] 只是「选运行时」（python/node），真正执行的解释器一律取自本机配置的绝对路径；
//   3) command[1] 必须是该 worktree 内**已存在的脚本文件**（相对路径，解析符号链接后仍在 worktree 内），
//      解释器选项（-c/-e/-m…）一律不给；
//      —— 旧实现只看 command[0]，["python","-c","任意代码"] 可直接执行，等于绕过「只读、不改分支」。
//   4) 子进程 cwd 是守护进程自己的 job 目录（不在任何 worktree 内），相对路径写操作落不到分支里；
//   5) 设 PYTHONDONTWRITEBYTECODE=1，不在 worktree 里生成 __pycache__ 把工作区弄脏。
//   6) 子进程异步启动：旧实现用 spawnSync，一次采样会把整个服务卡住最长 2 分钟（期间 /status 都不响应）。
'use strict';

const fs = require('fs');
const path = require('path');
const { spawn } = require('child_process');
const { couplingReport } = require('./coupling');
const { resolveBranch } = require('./branch');

const RUNTIME_BY_EXE = new Set(['python', 'python.exe', 'python3', 'python3.exe', 'node', 'node.exe']);
const SCRIPT_EXTS = new Set(['.py', '.js', '.mjs', '.cjs', '.ts']);
const PROFILERS = ['cprofile', 'nodecpuprof'];
const JOB_TTL_MS = 7 * 24 * 3600 * 1000; // profile 产物保留 7 天
const MAX_OUT = 4 * 1024 * 1024;

// 静态疑似热点：churn×体积（复用变更耦合的统计）。纯读 git 历史，不跑进程。
async function staticHotspots(worktree, limit = 15) {
  const r = await couplingReport(worktree, null, { limit, hotspotsOnly: true });
  if (r.error) return { error: r.error };
  return {
    analyzedCommits: r.analyzedCommits,
    hotspots: r.hotspots.map((h) => ({ ...h, confidence: '疑似热点（churn×体积），需 profile 确认', evidence: 'git 历史' })),
  };
}

function jobDir(cfg, jobId) {
  const d = path.join(cfg.runDir, 'profiles', jobId);
  fs.mkdirSync(d, { recursive: true });
  return d;
}

// 清理过期的 profile 产物目录
function cleanOldJobs(cfg) {
  const root = path.join(cfg.runDir, 'profiles');
  let entries;
  try { entries = fs.readdirSync(root); } catch { return; }
  const cutoff = Date.now() - JOB_TTL_MS;
  for (const name of entries) {
    const d = path.join(root, name);
    try {
      if (fs.statSync(d).mtimeMs < cutoff) fs.rmSync(d, { recursive: true, force: true });
    } catch { /* ignore */ }
  }
}

// 子进程的环境变量只带运行必需的几项：守护进程自己的环境里有向量接口的 key、数据库口令等，
// 被采样的脚本（worktree 里的代码）不需要、也不应该拿到它们。
const ENV_ALLOW = ['path', 'pathext', 'systemroot', 'windir', 'comspec', 'temp', 'tmp', 'homedrive', 'homepath',
  'userprofile', 'username', 'programfiles', 'programfiles(x86)', 'programdata', 'appdata', 'localappdata', 'number_of_processors',
  'processor_architecture', 'os', 'lang', 'pythonpath', 'pythonhome', 'virtual_env', 'node_path'];
function childEnv(extra = {}) {
  const env = {};
  for (const k of Object.keys(process.env)) {
    if (ENV_ALLOW.includes(k.toLowerCase())) env[k] = process.env[k];
  }
  return { ...env, PYTHONDONTWRITEBYTECODE: '1', PYTHONUTF8: '1', ...extra };
}

// 异步跑子进程，返回 { status, stdout, stderr, timedOut }；输出截断在 MAX_OUT 以内。
function runChild(exe, args, opts) {
  return new Promise((resolve) => {
    let child;
    try {
      child = spawn(exe, args, { cwd: opts.cwd, windowsHide: true, env: childEnv(), stdio: ['ignore', 'pipe', 'pipe'] });
    } catch (e) {
      return resolve({ status: -1, stdout: '', stderr: String((e && e.message) || e), timedOut: false });
    }
    let out = '';
    let err = '';
    let timedOut = false;
    const timer = setTimeout(() => { timedOut = true; child.kill(); }, opts.timeout);
    child.stdout.on('data', (c) => { if (out.length < MAX_OUT) out += c; });
    child.stderr.on('data', (c) => { if (err.length < MAX_OUT) err += c; });
    const done = (r) => { clearTimeout(timer); resolve(r); };
    child.on('error', (e) => done({ status: -1, stdout: out, stderr: err || String((e && e.message) || e), timedOut }));
    child.on('close', (code) => done({ status: code, stdout: out, stderr: err, timedOut }));
  });
}

// cProfile：先采样到 .prof，再 pstats 输出 top-N 文本。
async function runCProfile(cfg, exe, scriptAbs, scriptArgs, dir, maxDurationSec) {
  const prof = path.join(dir, 'profile.prof');
  const t0 = Date.now();
  const r = await runChild(exe, ['-m', 'cProfile', '-o', prof, scriptAbs, ...scriptArgs], { cwd: dir, timeout: maxDurationSec * 1000 });
  if (r.timedOut) return { ok: false, error: `运行超过 ${maxDurationSec} 秒被终止` };
  if (r.status !== 0) return { ok: false, error: String(r.stderr || r.stdout || 'cProfile 运行失败').slice(-500) };
  // 这里的 -c 是本服务自己写死的 pstats 读取脚本；参数只有产物路径（job 目录内）和 topN 整数，不来自请求
  const pstatsScript = 'import pstats,sys; p=pstats.Stats(sys.argv[1]); p.sort_stats("cumtime"); p.print_stats(int(sys.argv[2]))';
  const pr = await runChild(exe, ['-c', pstatsScript, prof, String(cfg.profile.topN || 20)], { cwd: dir, timeout: 60000 });
  const summaryText = pr.status === 0 ? pr.stdout : '(pstats 解析失败)';
  try {
    fs.writeFileSync(path.join(dir, 'summary.json'), JSON.stringify({ profiler: 'cprofile', script: scriptAbs, summaryText }, null, 2));
  } catch { /* ignore */ }
  return { ok: true, durationMs: Date.now() - t0, profiler: 'cprofile', summaryText, artifacts: [prof] };
}

// node --cpu-prof：产出 .cpuprofile JSON（供 speedscope 看）。
async function runNodeCpuProf(exe, scriptAbs, scriptArgs, dir, maxDurationSec) {
  const t0 = Date.now();
  const r = await runChild(exe, ['--cpu-prof', `--cpu-prof-dir=${dir}`, scriptAbs, ...scriptArgs], { cwd: dir, timeout: maxDurationSec * 1000 });
  let cpuprofiles = [];
  try { cpuprofiles = fs.readdirSync(dir).filter((f) => f.endsWith('.cpuprofile')).map((f) => path.join(dir, f)); } catch { /* ignore */ }
  const summaryText = `node --cpu-prof ${r.timedOut ? `超过 ${maxDurationSec} 秒被终止` : `完成（exit=${r.status}）`}。产物 .cpuprofile 可用 speedscope 离线打开。`;
  try {
    fs.writeFileSync(path.join(dir, 'summary.json'), JSON.stringify({ profiler: 'nodecpuprof', script: scriptAbs, summaryText }, null, 2));
  } catch { /* ignore */ }
  return { ok: true, durationMs: Date.now() - t0, profiler: 'nodecpuprof', exitCode: r.status, timedOut: r.timedOut, summaryText, artifacts: cpuprofiles };
}

// 校验 profile 请求（安全边界见文件头）。
function validateProfileRequest(cfg, body) {
  if (!body || typeof body !== 'object' || Array.isArray(body)) return { error: 'body 必须是 JSON 对象' };
  if (!cfg.profile || cfg.profile.enabled !== true) return { error: 'profile 未启用（出于安全默认关闭；需要时在 branches.json 显式设 profile.enabled=true）' };
  const b = resolveBranch(cfg, body.project);
  if (!b) return { error: `project ${body.project || '(空)'} 不是已索引分支` };
  const argv = Array.isArray(body.command) ? body.command.filter((x) => typeof x === 'string' && x.length > 0) : [];
  if (argv.length < 2) return { error: 'command 必须形如 ["python"|"node", "<worktree 内脚本相对路径>", ...脚本参数]' };

  const selector = path.basename(argv[0]).toLowerCase();
  if (!RUNTIME_BY_EXE.has(selector)) return { error: `command[0] 只能是 python 或 node（仅用于选择运行时），收到 ${argv[0]}` };

  // 解释器取自配置的绝对路径，不信任请求里的 command[0]
  let exe;
  if (selector.startsWith('python')) {
    exe = cfg.profile.pythonExe;
    if (!exe || !path.isAbsolute(exe)) return { error: '配置错误：profile.pythonExe 必须是绝对路径' };
  } else {
    exe = cfg.nodeExe;
  }
  try { if (!fs.existsSync(exe)) return { error: `运行时不存在：${exe}` }; } catch { return { error: `运行时不可用：${exe}` }; }

  // command[1] 必须是 worktree 内已存在的脚本文件，且不能是解释器选项
  const scriptRel = argv[1].replace(/\\/g, '/');
  if (scriptRel.startsWith('-')) return { error: '不允许传解释器选项（-c/-e/-m 等）；command[1] 必须是脚本文件' };
  if (path.isAbsolute(scriptRel) || /^[a-zA-Z]:/.test(scriptRel)) return { error: '脚本必须用 worktree 内的相对路径' };
  if (scriptRel.split('/').some((seg) => seg === '..')) return { error: '脚本路径不能包含 ..' };
  if (!SCRIPT_EXTS.has(path.extname(scriptRel).toLowerCase())) return { error: `脚本扩展名必须是 ${[...SCRIPT_EXTS].join('/')}` };
  const scriptAbs = path.resolve(b.worktree, scriptRel);
  // 解析符号链接之后再比较：worktree 里的符号链接可以指到目录外面去
  let realScript;
  let realRoot;
  try {
    realScript = fs.realpathSync(scriptAbs);
    realRoot = fs.realpathSync(b.worktree);
    if (!fs.statSync(realScript).isFile()) return { error: '脚本不存在或不是文件' };
  } catch {
    return { error: `脚本不存在：${scriptRel}` };
  }
  if (!realScript.startsWith(realRoot + path.sep)) return { error: '脚本必须位于该分支的 worktree 内（解析符号链接后）' };

  // 脚本参数里不允许 NUL；其余参数原样传给脚本（解释器不会再解释它们）
  const scriptArgs = argv.slice(2);
  if (scriptArgs.some((a) => a.includes('\0'))) return { error: '脚本参数含非法字符' };

  const durationSec = Math.min(Math.max(Number(body.duration_seconds) || 10, 1), cfg.profile.maxDurationSeconds || 120);
  let profiler = body.profiler || 'auto';
  if (profiler === 'auto') profiler = selector.startsWith('python') ? 'cprofile' : 'nodecpuprof';
  if (!PROFILERS.includes(profiler)) return { error: 'profiler 只能是 auto/cprofile/nodecpuprof' };
  return { b, exe, scriptAbs, scriptArgs, profiler, durationSec };
}

// /profile 处理器：采样完成后返回结果（异步执行，不阻塞服务）。
async function profileHandler(cfg, body) {
  const v = validateProfileRequest(cfg, body || {});
  if (v.error) return { __http: v.error.startsWith('profile 未启用') ? 403 : 400, error: v.error };
  const { b, exe, scriptAbs, scriptArgs, profiler, durationSec } = v;
  const jobId = `p-${Date.now()}`;
  const dir = jobDir(cfg, jobId);
  cleanOldJobs(cfg);
  let result;
  try {
    if (profiler === 'cprofile') result = await runCProfile(cfg, exe, scriptAbs, scriptArgs, dir, durationSec);
    else result = await runNodeCpuProf(exe, scriptAbs, scriptArgs, dir, durationSec);
  } catch (e) {
    result = { ok: false, error: String((e && e.message) || e) };
  }
  return {
    jobId,
    project: b.branch,
    worktree: b.worktree,
    profiler,
    reportPath: path.join(dir, 'summary.json'),
    status: result.ok ? 'done' : 'error',
    result,
  };
}

module.exports = { staticHotspots, profileHandler, validateProfileRequest };
