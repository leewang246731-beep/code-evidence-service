// 启动 gitnexus analyze 子进程并治理：超时杀整树、输出落盘、成功后回读 lastCommit。
'use strict';

const { spawn, spawnSync, execFile } = require('child_process');
const fs = require('fs');
const path = require('path');
const { gitShadow } = require('./git');

const LOG_KEEP_DAYS = 14;     // analyze 日志保留天数
const LOG_TAIL_BYTES = 8192;  // 取日志尾部时只读最后这么多字节

function readMetaLastCommit(storage) {
  for (const f of ['gitnexus.json', 'meta.json']) {
    const p = path.join(storage, f);
    try {
      const d = JSON.parse(fs.readFileSync(p, 'utf-8'));
      if (d && typeof d.lastCommit === 'string' && d.lastCommit) return d.lastCommit;
    } catch { /* 不存在或损坏则继续 */ }
  }
  return null;
}

// 当前在跑的 analyze 子进程（可能多个，analyzeConcurrency >= 2 时并行；分支间 storage 互相独立）。
// 守护进程退出/重启时整树杀掉全部，避免孤儿 analyze 与新进程同时写同一个 storage。
const activeChildren = new Set();

function killActiveAnalyze() {
  let killed = 0;
  for (const child of activeChildren) {
    try {
      spawnSync('taskkill', ['/PID', String(child.pid), '/T', '/F'], { windowsHide: true });
      killed++;
    } catch { /* 已退出 */ }
  }
  return killed > 0;
}

// 卡死监控（双信号）：analyze 的日志在 embedding 阶段会**合法地静默十几分钟**（全量 2~3 万节点
// 按批 16 + 100ms 节流慢慢算，不写日志），所以不能只看日志。判定「真卡死」要同时满足：
//   ① 日志大小持续 stallMs 无增长；② 子进程累计 CPU 时间也几乎不涨（采样成功过且窗口增量 < 0.1s）。
// CPU 采样失败/从未成功 → 退化为只看日志前不判定（宁可慢一点杀，也不误杀正常构建）。
// 返回停止函数；onStall 由调用方负责杀进程。
function startStallWatcher(logPath, stallMs, onStall, opts = {}) {
  const getCpu = typeof opts.getCpuSeconds === 'function' ? opts.getCpuSeconds : null;
  let lastSize = -1;
  let lastCpu = null;
  let cpuEverSampled = false;
  let lastProgress = Date.now();
  let busy = false;
  let stopped = false;
  const period = Math.min(30000, Math.max(1000, Math.floor(stallMs / 6)));
  const timer = setInterval(() => {
    if (busy || stopped) return;
    busy = true;
    (async () => {
      let progress = false;
      try {
        const size = fs.statSync(logPath).size;
        if (size !== lastSize) { lastSize = size; progress = true; }
      } catch { /* 日志暂时读不到：不计进展 */ }
      if (getCpu) {
        const cpu = await Promise.resolve().then(getCpu).catch(() => null);
        if (typeof cpu === 'number' && Number.isFinite(cpu)) {
          cpuEverSampled = true;
          if (lastCpu !== null && cpu - lastCpu >= 0.1) progress = true;
          lastCpu = cpu;
        }
      }
      if (!getCpu || cpuEverSampled) {
        // 没有 CPU 探针时退化为只看日志；有探针且至少采样成功一次才允许判卡死
        if (progress) lastProgress = Date.now();
        else if (Date.now() - lastProgress >= stallMs) {
          stopped = true;
          clearInterval(timer);
          onStall();
        }
      }
    })().finally(() => { busy = false; });
  }, period);
  return () => { stopped = true; clearInterval(timer); };
}

// 只读文件最后几个字节（analyze 日志可能有几十 MB，取尾部不必整份读进来）
function tailOf(file, bytes = LOG_TAIL_BYTES) {
  let fd = null;
  try {
    fd = fs.openSync(file, 'r');
    const st = fs.fstatSync(fd);
    const len = Math.min(st.size, bytes);
    if (len <= 0) return '';
    const buf = Buffer.alloc(len);
    fs.readSync(fd, buf, 0, len, st.size - len);
    return buf.toString('utf8');
  } catch {
    return '';
  } finally {
    if (fd != null) { try { fs.closeSync(fd); } catch { /* ignore */ } }
  }
}

// 清理过期的 analyze 日志（每次 analyze 结束后顺带做一次，避免日志目录无限增长）
function cleanupAnalyzeLogs(logDir, keepDays = LOG_KEEP_DAYS, now = Date.now()) {
  let removed = 0;
  let names;
  try { names = fs.readdirSync(logDir); } catch { return removed; }
  const cutoff = now - keepDays * 86400000;
  for (const name of names) {
    if (!/^((analyze|embedsync)-.*\.log)$/.test(name)) continue;
    const p = path.join(logDir, name);
    try {
      if (fs.statSync(p).mtimeMs < cutoff) { fs.unlinkSync(p); removed++; }
    } catch { /* ignore */ }
  }
  return removed;
}

// analyze 参数：--skip-fts / --embeddings 由每分支 skipFts / embeddings 配置控制。
//   skipFts: 个别仓库的 FTS 构建在本机死锁（代价：失去 GitNexus 关键词通道）。
//   embeddings=false: CLI 1.6.12 对部分仓库的全量构建会在 embedding 阶段冻结（2026-12-09
//     translation-merge 实测 7/7 冻结、CPU 零活动且无网络连接；关掉 embedding 后 6 分钟建成）。
//     代价是该分支失去 GitNexus 向量语义通道；/grep、RAG 中文检索、图查询均不受影响。
function analyzeArgs(cfg, branch) {
  const args = [
    cfg.gitnexusCli, 'analyze', '.',
    '--index-only', '--no-stats',
    '--name', branch.name,
  ];
  if (branch.embeddings !== false) args.push('--embeddings', '0');
  if (branch.skipFts === true) args.push('--skip-fts');
  // 解析缓存回放在本机存在冻结形态（ops-console 2026-12-09 实测：--no-parse-cache 后一次通过），
  // 反复强杀后缓存状态可疑的分支建议开启；代价是全量重解析，构建变慢。
  if (branch.noParseCache === true) args.push('--no-parse-cache');
  return args;
}

function analyzeBranch(cfg, branch, logPath) {
  return new Promise((resolve) => {
    // worktree 根目录里有会顶替 git 的可执行文件时不启动：CLI 内部用裸命令名 "git"，cwd 就是 worktree
    const shadow = gitShadow(branch.worktree);
    if (shadow) {
      resolve({ ok: false, exitCode: null, durationMs: 0, tail: `worktree 根目录存在 ${shadow}（会顶替 git 被执行），已拒绝启动 analyze`, error: 'git-shadow' });
      return;
    }
    const args = analyzeArgs(cfg, branch);
    const env = {
      ...process.env,
      ...cfg.env,
      GITNEXUS_STORAGE_PATH: branch.storage,
    };
    const started = Date.now();
    let out;
    try {
      fs.mkdirSync(path.dirname(logPath), { recursive: true });
      out = fs.openSync(logPath, 'a');
    } catch (e) {
      resolve({ ok: false, exitCode: null, durationMs: 0, error: e.message, tail: String(e) });
      return;
    }
    const child = spawn(cfg.nodeExe, args, {
      cwd: branch.worktree,
      env: { ...env, GIT_TERMINAL_PROMPT: '0' },
      stdio: ['ignore', out, out],
      windowsHide: true,
    });
    activeChildren.add(child);
    const timeoutMs = cfg.analyzeTimeoutSeconds * 1000;
    let timedOut = false;
    let stalled = false;
    const killTree = () => {
      // 杀整棵进程树：analyze 会派生 embedding worker，只 kill 主进程杀不干净
      try {
        spawnSync('taskkill', ['/PID', String(child.pid), '/T', '/F'], { windowsHide: true });
      } catch { /* ignore */ }
    };
    const timer = setTimeout(() => {
      timedOut = true;
      killTree();
    }, timeoutMs);
    // 日志停滞 + CPU 冻结双信号才算卡死：阈值 analyzeStallSeconds（秒），0 = 关闭监控。
    // CPU 采样：TotalProcessorTime 能区分「安静但在算 embedding」和「真挂死」。
    const getCpuSeconds = () => new Promise((resolve) => {
      execFile('powershell', ['-NoProfile', '-Command',
        `(Get-Process -Id ${child.pid} -ErrorAction Stop).TotalProcessorTime.TotalSeconds`],
        { timeout: 8000, windowsHide: true }, (err, stdout) => {
          if (err) return resolve(null);
          const v = parseFloat(String(stdout || '').trim());
          resolve(Number.isFinite(v) ? v : null);
        });
    });
    const stopStallWatcher = Number(cfg.analyzeStallSeconds) > 0
      ? startStallWatcher(logPath, Number(cfg.analyzeStallSeconds) * 1000, () => {
          stalled = true;
          killTree();
        }, { getCpuSeconds })
      : () => {};
    const finish = (r) => {
      clearTimeout(timer);
      stopStallWatcher();
      activeChildren.delete(child);
      try { fs.closeSync(out); } catch { /* ignore */ }
      cleanupAnalyzeLogs(path.dirname(logPath));
      resolve(r);
    };
    child.on('error', (err) => {
      finish({ ok: false, exitCode: null, durationMs: Date.now() - started, error: err.message, tail: String(err) });
    });
    child.on('close', (code) => {
      const tail = tailOf(logPath).split('\n').map((l) => l.replace(/\r+$/, '')).filter(Boolean).slice(-6).join('\n');
      const durationMs = Date.now() - started;
      const ok = !timedOut && !stalled && code === 0;
      const lastCommit = ok ? readMetaLastCommit(branch.storage) : null;
      finish({ ok, timedOut, stalled, exitCode: code, durationMs, tail, lastCommit });
    });
  });
}

// embeddings sync：独立于 analyze 的向量补齐通路。CLI 1.6.12 的 analyze embedding 阶段在本机
// 存在启动即冻结的 bug（2026-12-09 translation-merge 实测 7/7，CPU 零活动且无网络连接），
// 而 `gitnexus embeddings sync` 带检查点、可断点续跑、实测稳定（23,516 节点全程无冻结）。
// 用于 embeddings=false 的分支：analyze 成功后补向量，保住语义检索通道。
function syncEmbeddings(cfg, branch, logPath) {
  return new Promise((resolve) => {
    const args = [cfg.gitnexusCli, 'embeddings', 'sync', '.'];
    const env = { ...process.env, ...cfg.env, GITNEXUS_STORAGE_PATH: branch.storage };
    const started = Date.now();
    let out;
    try {
      fs.mkdirSync(path.dirname(logPath), { recursive: true });
      out = fs.openSync(logPath, 'a');
    } catch (e) {
      resolve({ ok: false, durationMs: 0, error: e.message });
      return;
    }
    const child = spawn(cfg.nodeExe, args, {
      cwd: branch.worktree,
      env: { ...env, GIT_TERMINAL_PROMPT: '0' },
      stdio: ['ignore', out, out],
      windowsHide: true,
    });
    activeChildren.add(child);
    const timeoutMs = (cfg.analyzeTimeoutSeconds || 3600) * 1000;
    let timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      try { spawnSync('taskkill', ['/PID', String(child.pid), '/T', '/F'], { windowsHide: true }); } catch { /* ignore */ }
    }, timeoutMs);
    const finish = (r) => {
      clearTimeout(timer);
      activeChildren.delete(child);
      try { fs.closeSync(out); } catch { /* ignore */ }
      resolve(r);
    };
    child.on('error', (err) => finish({ ok: false, durationMs: Date.now() - started, error: err.message }));
    child.on('close', (code) => {
      finish({ ok: !timedOut && code === 0, timedOut, exitCode: code, durationMs: Date.now() - started });
    });
  });
}

module.exports = { readMetaLastCommit, analyzeBranch, analyzeArgs, syncEmbeddings, killActiveAnalyze, startStallWatcher, tailOf, cleanupAnalyzeLogs };
