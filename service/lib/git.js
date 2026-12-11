// git 操作封装：全部走 execFile + 超时，返回结构化结果，绝不上抛。
// 只使用这些非破坏命令：fetch / rev-parse / status / merge-base / merge --ff-only / checkout --detach /
// log / diff / ls-files / grep。永不 push、reset --hard、checkout -f、clean、删分支。
// 服务开始监听之后一律用异步版 runGitAsync（同步版会卡住整个服务，连 /status 都不响应）；
// 同步版 runGitSync 只在进程启动阶段用。
'use strict';

const { execFileSync, execFile } = require('child_process');
const fs = require('fs');
const path = require('path');

// 解析 git 的**绝对路径**。
// 安全原因：裸命令名 "git" 在 Windows 下会先从子进程的 cwd（= worktree）解析，
// 任一被跟踪分支根目录出现 git.exe/git.cmd 就会被执行。worktree 里是别人的活跃工作，不能信。
function resolveGit() {
  const candidates = [
    'C:\\Program Files\\Git\\cmd\\git.exe',
    'C:\\Program Files\\Git\\bin\\git.exe',
    'C:\\Program Files (x86)\\Git\\cmd\\git.exe',
  ];
  for (const c of candidates) {
    try {
      if (fs.existsSync(c)) return c;
    } catch { /* 继续 */ }
  }
  try {
    const out = execFileSync('where', ['git'], { encoding: 'utf-8', windowsHide: true, timeout: 10000 });
    const first = out.split(/\r?\n/).map((s) => s.trim()).filter(Boolean)[0];
    if (first && path.isAbsolute(first)) return first;
  } catch { /* 继续 */ }
  return 'git'; // 兜底；此时仍可用，但失去了绝对路径的保护
}

const GIT = resolveGit();

// git 公共参数与环境：
// - core.quotepath=false：中文路径不再被输出成 "\346\265\213..." 八进制转义
// - GIT_TERMINAL_PROMPT=0 / GCM_INTERACTIVE=never：凭证过期时立即失败而不是挂到超时
// - --no-optional-locks：status 不去抢 index.lock（别的 git 进程在提交时，抢锁失败会被误判成「工作区有改动」）
function gitArgs(args) {
  return ['--no-optional-locks', '-c', 'core.quotepath=false', ...args];
}

function gitEnv() {
  return { ...process.env, GIT_TERMINAL_PROMPT: '0', GCM_INTERACTIVE: 'never' };
}

const MAX_BUFFER = 64 * 1024 * 1024; // 大 diff / git log 输出会超默认 1MB

function pack(stdout, stderr) {
  return {
    ok: true,
    stdout: String(stdout == null ? '' : stdout).replace(/^\uFEFF/, '').trim(),
    stderr: String(stderr == null ? '' : stderr).trim(),
  };
}

function packErr(e) {
  // 退出码单独带出来：有些命令用非 0 退出码表达正常结果（如 git grep 无匹配 = 1），调用方要能区分
  const status = e && typeof e.status === 'number' ? e.status : (e && typeof e.code === 'number' ? e.code : -1);
  return {
    ok: false,
    code: status,
    stdout: String((e && e.stdout) || '').trim(),
    stderr: String((e && e.stderr) || '').trim(),
    error: (e && e.message) || String(e),
  };
}

// 同步版：只在进程启动阶段用（服务还没开始监听，不存在「卡住请求」的问题）。
// 服务开始监听之后，任何路径（HTTP 请求、轮询同步）都一律用下面的异步版。
function runGitSync(worktree, args, opts = {}) {
  try {
    const r = execFileSync(GIT, gitArgs(args), {
      cwd: worktree,
      encoding: 'utf-8',
      timeout: opts.timeout || 60000,
      maxBuffer: MAX_BUFFER,
      windowsHide: true,
      env: gitEnv(),
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    return { ok: true, stdout: String(r).replace(/^\uFEFF/, '').trim() };
  } catch (e) {
    return packErr(e);
  }
}

// 异步版：同步版 execFileSync 会把整个 Node 事件循环卡住，一个 3 秒的 git diff 期间 /status 也跟着卡 3 秒。
// stdin 直接关闭：SSH/凭证提示拿不到输入，只会失败而不会挂住。
function runGitAsync(worktree, args, opts = {}) {
  return new Promise((resolve) => {
    try {
      execFile(GIT, gitArgs(args), {
        cwd: worktree,
        encoding: 'utf-8',
        timeout: opts.timeout || 60000,
        maxBuffer: MAX_BUFFER,
        windowsHide: true,
        env: gitEnv(),
        stdio: ['ignore', 'pipe', 'pipe'],
      }, (err, stdout, stderr) => {
        if (err) resolve(packErr({ ...err, stdout, stderr, message: err.message }));
        else resolve(pack(stdout, stderr));
      });
    } catch (e) {
      resolve(packErr(e));
    }
  });
}

const fetchAsync = (worktree, branch) => runGitAsync(worktree, ['fetch', 'origin', branch], { timeout: 120000 });

const revParseAsync = async (worktree, ref) => {
  const r = await runGitAsync(worktree, ['rev-parse', '--verify', '--quiet', ref]);
  return r.ok ? r.stdout : null;
};

const currentBranchAsync = async (worktree) => {
  const r = await runGitAsync(worktree, ['rev-parse', '--abbrev-ref', 'HEAD']);
  return r.ok ? r.stdout : null;
};

// 只看「已跟踪文件」是否被改（忽略未跟踪文件）：未跟踪的临时产物不该让分支永久不同步。
// 返回 { ok, clean, detail }：git status 自己失败（不是 git 仓库、索引损坏…）不能被当成「工作区是脏的」。
const isTrackedCleanAsync = async (worktree) => {
  const r = await runGitAsync(worktree, ['status', '--porcelain', '--untracked-files=no']);
  return { ok: r.ok, clean: r.ok && r.stdout === '', detail: r.ok ? '' : (r.stderr || r.error || 'git status 失败') };
};

const ffOnlyAsync = (worktree, ref) => runGitAsync(worktree, ['merge', '--ff-only', ref], { timeout: 180000 });
const checkoutDetachAsync = (worktree, ref) => runGitAsync(worktree, ['checkout', '--detach', ref], { timeout: 180000 });

// worktree 根目录里是否有会顶替 git 的可执行**文件**。
// 守护进程自己用绝对路径调 git，但它以 worktree 为 cwd 启动的 gitnexus CLI 内部用的是裸命令名 "git"，
// Windows 会先从 cwd 解析——仓库里一旦混进 git.exe / git.cmd 就会被执行。发现就拒绝启动 CLI。
// 只看文件：根目录下有个叫 git 的普通目录（比如文档目录）不是影子程序，不能误报。
const SHADOW_NAMES = ['git.exe', 'git.cmd', 'git.bat', 'git.com', 'git'];
function gitShadow(worktree) {
  try {
    for (const name of fs.readdirSync(worktree)) {
      if (!SHADOW_NAMES.includes(name.toLowerCase())) continue;
      try {
        if (fs.statSync(path.join(worktree, name)).isFile()) return name;
      } catch { /* 读不到就当不是 */ }
    }
    return null;
  } catch {
    return null;
  }
}

module.exports = {
  GIT, gitArgs, gitEnv, runGitSync, runGitAsync, gitShadow,
  fetchAsync, revParseAsync, currentBranchAsync, isTrackedCleanAsync, ffOnlyAsync, checkoutDetachAsync,
};
