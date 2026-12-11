// 在配置的每个 branch 上挂运行时状态字段；返回 daemon 级状态。
'use strict';

const { readMetaLastCommit } = require('./analyze');
const { runGitSync } = require('./git');

function initState(cfg) {
  const daemon = {
    pid: process.pid,
    startedAt: new Date().toISOString(),
    // 未捕获异常只记日志、不退出（服务要一直在线）；次数暴露在 /status 里，出了问题看得见
    uncaughtExceptions: 0,
    unhandledRejections: 0,
    lastUncaught: null,
  };
  for (const b of cfg.branches) {
    b.remoteCommit = null;
    b.indexedCommit = null;
    b.worktreeHead = null;
    b.needsSync = false;
    b.analyzing = false;
    b.queued = false;
    b.lastCheckedAt = null;
    b.lastResult = null;
    b.lastError = null;
    b.forceReindex = false;
    b.failCount = 0;
    b.retryAt = 0;
    b.ragIngest = null;
    // 启动时直接从磁盘读索引提交与工作区 HEAD。
    // 否则首轮轮询完成前（重启后 3~13 秒）indexedCommit 是 null，
    // 查询端点会误报「分支尚未索引，先 POST /sync」——而索引在磁盘上其实完好。
    // 这里用同步版没问题：服务还没开始监听，不存在卡住请求的问题。
    try {
      b.indexedCommit = readMetaLastCommit(b.storage);
      const h = runGitSync(b.worktree, ['rev-parse', '--verify', 'HEAD'], { timeout: 15000 });
      b.worktreeHead = h.ok ? h.stdout : null;
    } catch {
      /* 读不到就留给首轮轮询 */
    }
  }
  return daemon;
}

module.exports = { initState };
