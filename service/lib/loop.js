// 主循环：并行 fetch → 判定 → 入队；定时器与手动 /sync 共用同一把 roundLock。
// 判定核心：needsSync = remoteCommit !== indexedCommit（indexedCommit 取自 meta.json 的 lastCommit）。
'use strict';

const path = require('path');
const http = require('http');
const { fetchAsync, revParseAsync, runGitAsync, currentBranchAsync, isTrackedCleanAsync, ffOnlyAsync, checkoutDetachAsync } = require('./git');
const { readMetaLastCommit, analyzeBranch } = require('./analyze');

function slug(branch) {
  return branch.replace(/[^a-zA-Z0-9._-]/g, '_');
}

// 纯函数：是否需要同步。只比较「远端 commit」与「已索引 commit」，不比较工作区 HEAD。
// 已索引为 null（首次）且远端存在 → true；两者相等 → false；不同 → true；无远端 → false。
function computeNeedsSync(remoteCommit, indexedCommit) {
  return !!(remoteCommit && remoteCommit !== indexedCommit);
}

// 这些状态下 RAG 并没有真正开始摄取，下一轮要补发（见 Loop._round）
const RAG_RETRYABLE = new Set(['busy', 'unreachable', 'rejected', 'pending']);

// 跟随轮询：分析成功后触发该分支的 RAG 增量重摄取。
// fire-and-forget，但结果必须留痕（写到 b.ragIngest，经 /status 可见）：
// 旧版吞掉 error、不看状态码、没有超时，RAG 没起时会停在旧基线且没有任何提示。
// opts.quiet：补发时不重复打警告（只在状态变化时打），否则 RAG 停机期间每 60 秒刷一行。
function triggerRagIngest(cfg, b, logger, opts = {}) {
  const prev = b.ragIngest ? b.ragIngest.status : null;
  const retries = (b.ragIngest && b.ragIngest.retries) || 0;
  b.ragIngest = { status: 'pending', at: new Date().toISOString(), retries: opts.retry ? retries + 1 : 0 };
  if (!cfg.ragPort) {
    b.ragIngest = { status: 'disabled', at: new Date().toISOString(), retries: 0 };
    return;
  }
  const note = (status, extra) => {
    b.ragIngest = { status, at: new Date().toISOString(), retries: b.ragIngest.retries || 0, ...(extra || {}) };
    if (status !== 'accepted' && logger && !(opts.quiet && status === prev)) {
      logger.warn(`${b.branch}: RAG 增量摄取${status === 'busy' ? '正在进行中（未重复触发）' : '未启动'}`
        + `${extra && extra.detail ? '（' + extra.detail + '）' : ''}——该分支的中文检索可能停在旧基线；之后每轮轮询自动补发，直到被接受`);
    }
  };
  try {
    const body = JSON.stringify({ repo: b.name });
    const req = http.request({
      host: '127.0.0.1',
      port: cfg.ragPort,
      path: '/rag/ingest',
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(body) },
    }, (res) => {
      let data = '';
      res.setEncoding('utf8');
      res.on('data', (c) => { data += c; });
      res.on('end', () => {
        if (res.statusCode >= 400) return note('rejected', { detail: 'HTTP ' + res.statusCode });
        try {
          const j = JSON.parse(data);
          if ((j.started || []).includes(b.name)) note('accepted');
          else if ((j.busy || []).includes(b.name)) note('busy');
          else note('rejected', { detail: 'RAG 未报告该仓库' });
        } catch {
          note('rejected', { detail: 'RAG 返回非 JSON' });
        }
      });
    });
    req.setTimeout(10000, () => req.destroy(new Error('timeout')));
    req.on('error', (e) => note('unreachable', { detail: e.message }));
    req.end(body);
  } catch (e) {
    note('unreachable', { detail: (e && e.message) || String(e) });
  }
}

// 轻量互斥：已在跑则拒绝本次触发（合并语义，不排队叠加）。
class RoundLock {
  constructor() {
    this._running = false;
    this.lastRoundAt = null;
    this.lastRoundError = null;
    this.lastRoundDurationMs = null;
  }

  get isRunning() {
    return this._running;
  }

  run(fn, logger) {
    if (this._running) return false;
    this._running = true;
    const started = Date.now();
    this.lastRoundAt = new Date().toISOString();
    Promise.resolve()
      .then(fn)
      .then(() => { this.lastRoundDurationMs = Date.now() - started; })
      .catch((e) => {
        this.lastRoundError = String((e && e.message) || e);
        if (logger) logger.error(`round 异常: ${this.lastRoundError}`);
      })
      .finally(() => { this._running = false; });
    return true;
  }
}

class Loop {
  constructor(cfg, queue, logger) {
    this.cfg = cfg;
    this.queue = queue;
    this.logger = logger;
    this.lock = new RoundLock();
    this._timer = null;
    this._onChange = null;
  }

  setOnChange(fn) { this._onChange = fn; }

  // 触发一轮；返回是否被接受（false = 已有轮次在跑）
  requestRound(dryRun = false) {
    return this.lock.run(() => this._round(dryRun), this.logger);
  }

  async _round(dryRun) {
    this.logger.info(`round start (dryRun=${dryRun})`);
    await Promise.all(this.cfg.branches.map((b) => fetchAndDecide(b, this.logger)));
    for (const b of this.cfg.branches) {
      // 上次失败后进入指数退避：避免一个坏提交让队列每 60 秒空转一次
      if (b.retryAt && Date.now() < b.retryAt && !b.forceReindex) continue;
      // forceReindex：手动 /reindex 打的标记，远端没动也要重跑（跑完清掉）
      const need = b.forceReindex || (b.remoteCommit && b.remoteCommit !== b.indexedCommit);
      if (need && !b.analyzing && !b.queued) {
        b.queued = true;
        this.queue.enqueue(() => runOne(this.cfg, b, this.logger, dryRun));
      }
    }
    if (!dryRun) {
      // 上次 RAG 触发没被接受的分支（当时 RAG 在忙 / 没起来 / 拒绝了）：每轮补发一次，直到被接受。
      // 旧版只在 analyze 成功那一刻触发一次，RAG 恰好不可用时这个分支的中文检索就一直停在旧基线。
      for (const b of this.cfg.branches) {
        const ri = b.ragIngest;
        if (ri && RAG_RETRYABLE.has(ri.status) && !b.analyzing) triggerRagIngest(this.cfg, b, this.logger, { quiet: true, retry: true });
      }
    }
    this._notify();
    this.logger.info('round decided');
  }

  start(intervalSeconds) {
    this.requestRound(false); // 启动立即先跑一轮
    this._timer = setInterval(() => this.requestRound(false), intervalSeconds * 1000);
  }

  stop() {
    if (this._timer) clearInterval(this._timer);
    this._timer = null;
  }

  _notify() {
    if (this._onChange) { try { this._onChange(); } catch { /* ignore */ } }
  }
}

async function fetchAndDecide(b, logger) {
  b.lastCheckedAt = new Date().toISOString();
  try {
    // 异步版：5 支 fetch 真并行，且不阻塞事件循环（旧版用 execFileSync，每轮卡住整个服务 9~10 秒）
    const f = await fetchAsync(b.worktree, b.branch);
    if (!f.ok) {
      b.lastError = `fetch 失败: ${f.stderr || f.error}`;
      logger.warn(`${b.branch} fetch 失败: ${b.lastError}`);
      return;
    }
    b.remoteCommit = await revParseAsync(b.worktree, `origin/${b.branch}`);
    b.worktreeHead = await revParseAsync(b.worktree, 'HEAD');
    b.indexedCommit = readMetaLastCommit(b.storage);
    if (!b.remoteCommit) {
      // fetch 成功但 origin/<分支> 不存在：远端分支被删除或改名了。旧版此时 remoteCommit=null、
      // needsSync=false、lastError=null，/status 里一切看起来都正常，实际已经不再跟随任何分支。
      b.lastError = `远端分支 origin/${b.branch} 不存在（可能被删除或改名），该分支已停止跟随更新`;
      b.lastResult = { status: 'error', reason: 'remote-missing', at: new Date().toISOString() };
      b.needsSync = false;
      logger.warn(`${b.branch}: ${b.lastError}`);
      return;
    }
    let behind = computeNeedsSync(b.remoteCommit, b.indexedCommit);
    if (behind && b.indexedCommit && b.worktreeHead === b.indexedCommit) {
      // 索引已对齐工作区 HEAD：只有远端不是它的祖先才算落后（本地有未推送提交时不算）
      const anc = await runGitAsync(b.worktree, ['merge-base', '--is-ancestor', b.remoteCommit, b.indexedCommit]);
      if (anc.ok) behind = false;
    }
    b.needsSync = b.forceReindex || behind;
    b.lastError = null;
  } catch (e) {
    b.lastError = String(e);
    logger.error(`${b.branch} 判定异常: ${e}`);
  }
}

// 失败退避：第 n 次失败后等 2^(n-1) 分钟（1、2、4、8…），上限 60 分钟
function markFailure(b) {
  b.failCount = (b.failCount || 0) + 1;
  const waitMs = Math.min(60000 * 2 ** Math.min(b.failCount - 1, 6), 3600000);
  b.retryAt = Date.now() + waitMs;
}

// 快进/检出失败的原因分类。旧版一律标成 non-fast-forward，
// 把「未跟踪文件会被覆盖」「index.lock 被占用」也说成分叉，会误导人去做 rebase。
function classifyGitFailure(stderr) {
  const s = String(stderr || '');
  if (/index\.lock/i.test(s)) return 'lock-conflict';
  if (/would be overwritten by|untracked working tree files|local changes would be overwritten/i.test(s)) return 'local-changes-conflict';
  if (/fast-forward|diverged|not a commit/i.test(s)) return 'non-fast-forward';
  return 'git-failed';
}

// 快进/检出失败后写状态（原因按 stderr 分类）
function noteMoveFailure(b, r, what, logger) {
  const reason = classifyGitFailure(r.stderr || r.error);
  b.lastResult = { status: 'error', reason, detail: (r.stderr || r.error || '').slice(-600), what };
  markFailure(b);
  const hint = reason === 'local-changes-conflict'
    ? '工作区有会被覆盖的文件（守护进程不会动它们）：请人工处理该 worktree 里的改动/未跟踪文件'
    : reason === 'lock-conflict'
      ? '另一个 git 进程正占用索引（index.lock），稍后会自动重试'
      : reason === 'non-fast-forward' ? '远端被改写或本地有未推送提交，无法快进，需人工介入' : '稍后会按退避自动重试';
  logger.error(`${b.branch} ${what} 失败（${reason}）：${hint}。${(r.stderr || r.error || '').slice(-200)}`);
}

async function runOne(cfg, b, logger, dryRun) {
  b.queued = false;
  b.analyzing = true;
  try {
    // 这里的 git 全部是异步版：快进一个 1300 个文件的分支要几秒，同步执行会把 /status 一起卡住
    // 守卫：已跟踪文件必须干净，否则不碰（防止破坏 WIP）。
    // 未跟踪的临时产物不算脏：否则一个缓存目录就能让该分支永久不同步。
    const st = await isTrackedCleanAsync(b.worktree);
    if (!st.ok) {
      // git status 自己失败（不是 git 仓库、索引损坏…）：旧版把它报成「工作区是脏的」而且不带原因
      b.forceReindex = false;
      b.lastError = `git status 失败，无法判断工作区是否干净：${st.detail}`;
      b.lastResult = { status: 'error', reason: 'status-failed', detail: st.detail };
      markFailure(b);
      logger.error(`${b.branch} git status 失败（不是「工作区是脏的」）：${st.detail}`);
      return;
    }
    if (!st.clean) {
      b.forceReindex = false; // 手动重建标记只豁免一次，不能让它每 60 秒重复进来刷同一条警告
      b.lastResult = { status: 'skipped', reason: 'dirty-tree' };
      logger.warn(`${b.branch} 已跟踪文件有未提交改动，跳过（保护本地改动）`);
      return;
    }

    if (b.mode === 'branch') {
      const cur = await currentBranchAsync(b.worktree);
      if (cur !== b.branch) {
        b.forceReindex = false;
        b.lastResult = { status: 'error', reason: 'wrong-branch', current: cur };
        logger.error(`${b.branch} 当前分支 ${cur} 与配置不符`);
        return;
      }
    }

    // dry-run：只判定 + 上报「将同步 X→Y」，不动 worktree、不 analyze（纯只读模拟）
    if (dryRun) {
      b.lastResult = { status: 'dry-run', wouldSync: true, from: b.indexedCommit, to: b.remoteCommit };
      logger.info(`${b.branch} dry-run: ${b.indexedCommit || '(首次)'} -> ${b.remoteCommit}`);
      return;
    }

    // 快进 / 检出期间工作区文件正在被替换：读 worktree 的接口（/impact /review /runtime…）在这几秒里回 409，
    // 不能让人读到换到一半的文件还以为是对的。
    b.syncing = true;
    try {
      if (b.mode === 'branch') {
        if (b.worktreeHead !== b.remoteCommit) {
          const m = await ffOnlyAsync(b.worktree, `origin/${b.branch}`);
          if (!m.ok) {
            b.forceReindex = false;
            noteMoveFailure(b, m, '快进', logger);
            return;
          }
        }
      } else {
        // detached 模式：HEAD 直接移到 origin/<branch>（不动任何分支指针）
        if (b.worktreeHead !== b.remoteCommit) {
          const c = await checkoutDetachAsync(b.worktree, `origin/${b.branch}`);
          if (!c.ok) {
            b.forceReindex = false;
            noteMoveFailure(b, c, 'checkout --detach', logger);
            return;
          }
        }
      }
      b.worktreeHead = await revParseAsync(b.worktree, 'HEAD');
    } finally {
      b.syncing = false;
    }

    // 幂等：索引已经是这个 HEAD 建的 → 没有任何变化，不重跑。
    // （本地分支领先远端时 remote !== indexed 每轮都成立，旧版会每 60 秒 analyze 一次）
    if (!b.forceReindex && b.indexedCommit && b.indexedCommit === b.worktreeHead) {
      b.needsSync = false;
      b.failCount = 0;
      b.retryAt = 0;
      return;
    }

    const logPath = path.join(cfg.logDir, `analyze-${slug(b.branch)}-${Date.now()}.log`);
    const wasManual = !!b.forceReindex;
    logger.info(`${b.branch} 开始 analyze（含向量，增量）...`);
    const r = await analyzeBranch(cfg, b, logPath);
    // 手动重建只豁免一次：无论成败都清掉标记。
    // （旧版只在成功时清，失败后标记一直在 → 退避判断被绕过，每 60 秒重跑一次失败的 analyze，
    //   全局单 worker 队列会被它一直占着，别的分支的更新排在后面。）
    b.forceReindex = false;
    if (r.ok) {
      b.indexedCommit = r.lastCommit || readMetaLastCommit(b.storage);
      b.failCount = 0;
      b.retryAt = 0;
      b.lastResult = { status: 'ok', at: new Date().toISOString(), durationMs: r.durationMs };
      logger.info(`${b.branch} analyze 成功（${Math.round(r.durationMs / 1000)}s）`);
      // embeddings=false + syncEmbeddings=true 的分支：analyze 本体不带向量（绕开 CLI 冻结 bug），
      // 成功后走 `embeddings sync` 独立通路补向量（带检查点、可断点续跑）。失败只告警不判失败：
      // 图谱已更新，向量暂旧，下轮分析成功后会再补。
      if (b.syncEmbeddings === true) {
        const { syncEmbeddings } = require('./analyze');
        const syncLog = path.join(cfg.logDir, `embedsync-${slug(b.branch)}-${Date.now()}.log`);
        const s = await syncEmbeddings(cfg, b, syncLog);
        b.lastResult.syncEmbeddings = { ok: !!s.ok, durationMs: s.durationMs, ...(s.error ? { error: s.error } : {}), ...(s.timedOut ? { timedOut: true } : {}) };
        if (s.ok) logger.info(`${b.branch} embeddings sync 完成（${Math.round(s.durationMs / 1000)}s）`);
        else logger.warn(`${b.branch} embeddings sync 未完成（向量暂旧，下轮分析成功后自动补）: ${s.error || (s.timedOut ? 'timeout' : 'exit ' + s.exitCode)}`);
      }
      // 分支更新后同步刷新 RAG 数据库/向量库（自身兜底，不会覆盖上面的成功状态）
      triggerRagIngest(cfg, b, logger);
    } else {
      markFailure(b);
      const kind = r.stalled ? 'stalled' : r.timedOut ? 'timeout' : 'error';
      b.lastResult = { status: kind, exitCode: r.exitCode, tail: r.tail, manualRetry: wasManual };
      // stalled = 日志长时间无增长被卡死监控杀掉（阈值见 analyzeStallSeconds），比总超时快得多
      logger.error(`${b.branch} analyze 失败（${kind}, exit=${r.exitCode}），${Math.round(((b.retryAt || Date.now()) - Date.now()) / 60000)} 分钟后自动重试`);
    }
    b.needsSync = computeNeedsSync(b.remoteCommit, b.indexedCommit);
  } catch (e) {
    b.forceReindex = false;
    markFailure(b);
    b.lastResult = { status: 'error', detail: String(e) };
    logger.error(`${b.branch} analyze 异常: ${e}`);
  } finally {
    b.analyzing = false;
  }
}

module.exports = { Loop, fetchAndDecide, runOne, triggerRagIngest, RoundLock, computeNeedsSync, RAG_RETRYABLE, classifyGitFailure };
