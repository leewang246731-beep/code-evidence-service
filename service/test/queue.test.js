'use strict';
// AnalysisQueue 冒烟测试（node:test，零依赖）：并发上限、不丢任务、异常不阻塞后续任务。
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');

const { AnalysisQueue } = require(path.join(__dirname, '..', 'lib', 'queue.js'));

test('AnalysisQueue：并发峰值不超过 concurrency，且不丢任务', async () => {
  const q = new AnalysisQueue(2);
  let running = 0;
  let peak = 0;
  let done = 0;
  await new Promise((resolve) => {
    const makeTask = () => () =>
      new Promise((r) => {
        running += 1;
        peak = Math.max(peak, running);
        setTimeout(() => {
          running -= 1;
          done += 1;
          if (done === 5) resolve();
          r();
        }, 8);
      });
    for (let i = 0; i < 5; i += 1) q.enqueue(makeTask());
  });
  await new Promise((r) => setImmediate(r)); // 等队列 finally 收尾（runningCount / pending 归零）
  assert.equal(done, 5, '五个任务都必须跑完');
  assert.ok(peak <= 2, `并发峰值 ${peak} 超过 concurrency=2`);
  assert.equal(q.pending, 0);
  assert.equal(q.runningCount, 0);
  assert.equal(q.running, false);
});

test('AnalysisQueue：单个任务抛错不阻塞后续任务', async () => {
  const q = new AnalysisQueue(1);
  const ran = [];
  await new Promise((resolve) => {
    q.enqueue(() => {
      throw new Error('boom');
    });
    q.enqueue(() => {
      ran.push('after-error');
      resolve();
    });
  });
  assert.deepEqual(ran, ['after-error']);
});

test('AnalysisQueue：非法 concurrency 回落到 1', () => {
  assert.equal(new AnalysisQueue(0).concurrency, 1);
  assert.equal(new AnalysisQueue('x').concurrency, 1);
  assert.equal(new AnalysisQueue(3).concurrency, 3);
});
