// analyze 队列：同一时刻至多 N 个 analyze 在跑（N = analyzeConcurrency，默认 2）。
// 每个分支的 worktree / 索引 storage 互相独立，并行分析在数据层是安全的；
// 限制并发数是为了不把 embedding 配额（批 16 + 100ms 间隔的节流是按进程算的）和 CPU/磁盘打满。
// 核心不变量：不丢任务、单个任务异常不阻塞后续任务、并发峰值 <= concurrency。
'use strict';

class AnalysisQueue {
  constructor(concurrency = 1) {
    const n = Math.floor(Number(concurrency));
    this._concurrency = Number.isFinite(n) && n >= 1 ? n : 1;
    this._items = [];
    this._runningCount = 0;
    this._onChange = null;
  }

  setOnChange(fn) {
    this._onChange = fn;
  }

  get concurrency() {
    return this._concurrency;
  }

  get pending() {
    return this._items.length;
  }

  // 兼容旧布尔语义：有任何任务在跑就算 running（waitIdleAndExit 等处使用）
  get running() {
    return this._runningCount > 0;
  }

  get runningCount() {
    return this._runningCount;
  }

  enqueue(fn) {
    this._items.push(fn);
    this._notify();
    this._pump();
  }

  _pump() {
    while (this._runningCount < this._concurrency && this._items.length > 0) {
      const fn = this._items.shift();
      this._runningCount += 1;
      this._notify();
      Promise.resolve()
        .then(fn)
        .catch(() => {
          // 异常由任务自身记录；这里吞掉以保证队列继续
        })
        .finally(() => {
          this._runningCount -= 1;
          this._notify();
          this._pump();
        });
    }
  }

  _notify() {
    if (this._onChange) {
      try { this._onChange(); } catch { /* ignore */ }
    }
  }
}

module.exports = { AnalysisQueue };
