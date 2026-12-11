// GitNexus 多分支索引维护 + 深度剖析服务入口（127.0.0.1:9999）。
// 用法：
//   node daemon.js            # 常驻：HTTP + 60s 轮询 + 开机自启用
//   node daemon.js check      # 只校验配置并打印状态，不联网
//   node daemon.js dry-run    # 跑一轮 fetch+判定，不真正 analyze，然后退出
//   node daemon.js once       # 跑一轮真实同步（fetch+analyze），然后退出
'use strict';

const fs = require('fs');
const path = require('path');
const http = require('http');
const { loadConfig } = require('./lib/config');
const { Logger } = require('./lib/logger');
const { initState } = require('./lib/state');
const { AnalysisQueue } = require('./lib/queue');
const { Loop } = require('./lib/loop');
const { makeHandler } = require('./lib/http');
const { killActiveAnalyze } = require('./lib/analyze');
const { verifySymbolLines, fillCallLines } = require('./lib/srcloc');
const { revParseAsync } = require('./lib/git');
const { resolveBranch, gnxQuery, gnxContextResolved } = require('./lib/branch');
const { grepHandler } = require('./lib/grep');
const { evidenceHandler } = require('./lib/evidence');
const { ragSearch, ragHttp, ragPublic } = require('./lib/rag');
const { makeRagStatus, makeRagHealer } = require('./lib/ragstatus');
const { runtimeHandler } = require('./lib/runtime');
const { impactHandler } = require('./lib/impact');
const { couplingReport } = require('./lib/coupling');
const { reviewEvidence, reviewValidate } = require('./lib/review');
const { layeringHandler } = require('./lib/layering');
const { mergeRiskHandler } = require('./lib/merge-risk');
const { privateLeakHandler } = require('./lib/private-leak');
const { inspectArtifact, analyzeBinary, reaAvailability } = require('./lib/artifacts');
const { staticHotspots, profileHandler } = require('./lib/profile');
const { glossaryHandler, addTermHandler } = require('./lib/glossary');

const CONFIG_PATH = path.join(__dirname, 'branches.json');

function buildStatus(cfg, daemon, queue, loop) {
  const uptimeSeconds = Math.round((Date.now() - new Date(daemon.startedAt).getTime()) / 1000);
  return {
    ok: true,
    daemon: {
      pid: daemon.pid,
      startedAt: daemon.startedAt,
      uptimeSeconds,
      pollIntervalSeconds: cfg.pollIntervalSeconds,
      roundRunning: loop.lock.isRunning,
      lastRoundAt: loop.lock.lastRoundAt,
      lastRoundDurationMs: loop.lock.lastRoundDurationMs,
      lastRoundError: loop.lock.lastRoundError,
      // 未捕获异常只记日志不退出（服务要一直在线），次数放在这里让人看得见
      uncaughtExceptions: daemon.uncaughtExceptions,
      unhandledRejections: daemon.unhandledRejections,
      lastUncaught: daemon.lastUncaught,
    },
    queue: { current: queue.running ? 'analyzing' : null, running: queue.runningCount, concurrency: queue.concurrency, pending: queue.pending },
    // 换 key / 向量模型之后核对「服务实际在用什么」：模型和维度是明文，密钥只报来源（env / file / missing）
    config: { embedding: cfg.embedding, secrets: cfg.secrets },
    // 产物侧 provider（rea / Ghidra）是否就绪：只做文件存在性检查，不启动进程
    providers: { rea: reaAvailability(cfg) },
    branches: cfg.branches.map((b) => ({
      branch: b.branch,
      name: b.name,
      mode: b.mode,
      worktree: b.worktree,
      storage: b.storage,
      remoteCommit: b.remoteCommit,
      worktreeHead: b.worktreeHead,
      indexedCommit: b.indexedCommit,
      needsSync: b.needsSync,
      analyzing: b.analyzing,
      syncing: !!b.syncing, // 工作区正在快进 / 检出（几秒）：读 worktree 的接口此时回 409
      queued: b.queued,
      lastCheckedAt: b.lastCheckedAt,
      lastResult: b.lastResult,
      lastError: b.lastError,
      failCount: b.failCount || 0,
      retryAt: b.retryAt || 0,
      ragIngest: b.ragIngest || null,
    })),
  };
}

// /status 里附带的 RAG 真实状态、以及「基线落后」自愈，见 lib/ragstatus.js

// 同步取 /status 里的 daemon.pid（启动早期、监听端口之前使用）
function statusPidSync(port, timeoutMs = 1200) {
  let out = null;
  const sab = new Int32Array(new SharedArrayBuffer(4));
  const req = http.get({ host: '127.0.0.1', port, path: '/status', timeout: timeoutMs }, (res) => {
    let d = '';
    res.setEncoding('utf8');
    res.on('data', (c) => { d += c; });
    res.on('end', () => {
      try { out = JSON.parse(d).daemon.pid; } catch { out = null; }
      Atomics.notify(sab, 0);
    });
  });
  req.on('timeout', () => { req.destroy(); Atomics.notify(sab, 0); });
  req.on('error', () => { Atomics.notify(sab, 0); });
  Atomics.wait(sab, 0, 0, timeoutMs + 400);
  return out;
}

function pidAlive(pid) {
  try { process.kill(pid, 0); return true; } catch { return false; }
}

function waitIdleAndExit(loop, queue, exitCode, beforeExit) {
  const t = setInterval(() => {
    if (!loop.lock.isRunning && !queue.running && queue.pending === 0) {
      clearInterval(t);
      if (beforeExit) beforeExit();
      process.exit(exitCode);
    }
  }, 2000);
}

// 读分层规则配置。文件缺失 / 不是合法 JSON / 结构不对时带 error：/layering 要据此回 502，
// 不能回一个「0 条违规、rules: 0」——那看起来像「检查通过」。
function loadLayers(p) {
  if (!p) return { layers: [], forbidden: [], error: '没有配置 layers.json 的路径' };
  let raw;
  try {
    raw = fs.readFileSync(p, 'utf8');
  } catch (e) {
    return { layers: [], forbidden: [], error: `读不到 ${p}：${(e && e.message) || e}` };
  }
  try {
    const d = JSON.parse(raw);
    if (d && Array.isArray(d.layers) && Array.isArray(d.forbidden)) return d;
    return { layers: [], forbidden: [], error: 'layers.json 结构不对（需要 layers[] 与 forbidden[]）' };
  } catch (e) {
    return { layers: [], forbidden: [], error: `layers.json 不是合法 JSON：${(e && e.message) || e}` };
  }
}

function buildHandlers(cfg, daemon, queue, loop, logger, ragStatus) {
  let layersConfig = loadLayers(cfg.layersPath);
  const resolve = (ref) => resolveBranch(cfg, ref);
  const notFound = (ref) => ({ __http: 404, error: `未知分支/项目：${ref || '(空)'}。可用：${cfg.branches.map((b) => b.branch).join(', ')}` });
  const noBranch = () => ({ __http: 400, error: '缺少 branch。多分支场景必须显式指定（可用分支见 GET /status），不会静默默认' });
  // 索引由守护进程在后台自动同步，AI 窗口不应该（也不需要）自己去触发：409 的提示是「等一会儿再查」
  const notIndexed = (b) => ({ __http: 409, error: `分支 ${b.branch} 还没有索引：守护进程正在后台建立（首次通常几分钟），稍后用同一条请求重试；进度看 GET /status` });
  const busy = (b) => ({ __http: 409, error: `分支 ${b.branch} 正在重建索引（通常 1~5 分钟），稍后用同一条请求重试；进度看 GET /status` });
  // 分支工作区正在快进 / 检出（几秒钟）：文件正被替换，读 worktree 的接口这时回 409，不能让人读到换到一半的文件
  const syncing = (b) => (b.syncing ? { __http: 409, error: `分支 ${b.branch} 的工作区正在更新到最新提交（通常几秒），稍后用同一条请求重试` } : null);
  // 解析分支并做前置检查，返回 { b } 或 { __http, error }。
  //   index=true：这个接口要读 GitNexus 索引——没有索引 / 正在重建时回 409。
  //   所有读 worktree 的接口（含只读 git 的）在分支快进 / 检出的几秒里回 409。
  //   /impact /review /runtime /grep /coupling /hotspots 不依赖索引，重建期间照常可用。
  const pre = (branch, { index = false } = {}) => {
    if (!branch || !String(branch).trim()) return noBranch();
    const b = resolve(branch);
    if (!b) return notFound(branch);
    if (index && !b.indexedCommit) return notIndexed(b);
    if (index && b.analyzing) return busy(b);
    if (b.syncing) return syncing(b);
    return { b };
  };
  const baseOr = async (b, base) => {
    if (base && (String(base).startsWith('-') || /[\u0000-\u001f]/.test(String(base)))) {
      return { __http: 400, error: 'base 不能以 - 开头，也不能含控制字符' };
    }
    const target = base || 'origin/dev';
    const commit = await revParseAsync(b.worktree, `${target}^{commit}`);
    if (!commit) {
      return { __http: 400, error: `base ${target} 不存在。请给已存在的参照，如 origin/feature/root-cause-agent-workspace（不带 base 时默认 origin/dev）` };
    }
    return { target };
  };

  return {
    status: async () => ({ ...buildStatus(cfg, daemon, queue, loop), rag: await ragStatus.first() }),
    sync: () => loop.requestRound(false),

    query: async (branch, q) => {
      const p = pre(branch, { index: true });
      if (p.__http) return p;
      const b = p.b;
      // 中文 query → 直接路由到 RAG（与 /rag/search 一致），避免 GitNexus none 分词下中文 FTS 失效
      if (/[\u4e00-\u9fff]/.test(q)) {
        const r = await ragSearch(cfg, b.name, q);
        const code = ragHttp(r);
        // 旧版把 RAG 的加载中/不可达也当成 200 返回，调用方看到 count=0 会以为「没有」
        if (code !== 200) {
          return {
            __http: code, error: r.error || 'RAG 检索失败', repo: b.name,
            retry: code === 503 ? '语料还在加载（通常 1~2 分钟）：稍后重试同一条查询，不要换词'
              : '这是检索服务故障、不是「没有结果」：稍后重试同一条查询',
          };
        }
        return { ...ragPublic(r), source: 'rag', note: '中文 query 已自动路由到 RAG（jieba BM25 + 向量）' };
      }
      const d = await gnxQuery(cfg, b, q);
      if (d.error) return { __http: 502, error: `GitNexus 查询失败（不是「没有结果」）：${d.error}`, branch: b.branch };
      return d;
    },
    context: async (branch, name, file) => {
      const p = pre(branch, { index: true });
      if (p.__http) return p;
      const b = p.b;
      if (!name) return { __http: 400, error: '缺少 name（符号名）' };
      const res = await gnxContextResolved(cfg, b, name, file);
      if (!res || res.error || !res.status) {
        const msg = String((res && res.error) || 'GitNexus context 没有返回结果');
        // 「类名.成员名」这种写法解析失败：单独给一个更对症的 404（普通 404 的提示只讲裸名 / uid）
        if (res && res.status === 'not-found' && res.className) {
          return {
            __http: 404, error: `在分支 ${b.branch} 里没找到「${name}」：${res.error}`, name,
            className: res.className, methodName: res.methodName,
            hint: '查方法/成员用「类名.成员名」；类名不对就先 /evidence 找到类；同名成员太多时把歧义候选里的 uid 当 name 精确查',
          };
        }
        // 「符号不存在」才是 404；索引库打不开 / 仓库别名未注册 / 超时是 502——不能混为一谈
        if (/^Symbol .* not found/i.test(msg)) {
          return {
            __http: 404, error: `在分支 ${b.branch} 里未找到符号「${name}」`, name,
            hint: '确认符号名拼写（区分大小写）；模糊查找用 /evidence?branch=&q=，精确搜文本用 /grep?branch=&q=；重名歧义时把候选的 uid 作为 name 重查',
          };
        }
        if (/Repository .* not found/i.test(msg)) {
          return { __http: 502, error: `分支 ${b.branch} 的索引别名未注册（索引可能被移走），这是环境问题，需要维护者重新注册 / 重建该分支的索引；调用方不要自行重试写接口`, name, detail: msg };
        }
        return { __http: 502, error: `GitNexus context 调用失败（不是「符号不存在」，稍后重试）：${msg}`, name };
      }
      // 返回的每个位置都以磁盘源码为准核对/补全（歧义时给出的候选也一样）
      if (res.symbol) verifySymbolLines(b.worktree, [res.symbol], 1);
      if (Array.isArray(res.candidates) && res.candidates.length) verifySymbolLines(b.worktree, res.candidates, 20);
      fillCallLines(b.worktree, res);
      return res;
    },
    // 精确文本检索（报错文案 / 枚举值 / 日志串在代码里，符号检索和中文文档检索都覆盖不到）
    grep: async (branch, q, opts) => {
      const p = pre(branch);
      if (p.__http) return p;
      return grepHandler(cfg, p.b, q, opts || {});
    },
    runtime: async (branch, log) => {
      const p = pre(branch);
      if (p.__http) return p;
      return runtimeHandler(cfg, p.b, log);
    },
    evidence: async (branch, q) => {
      const p = pre(branch, { index: true });
      if (p.__http) return p;
      return evidenceHandler(cfg, p.b, q);
    },
    impact: async (branch, base, opts) => {
      const p = pre(branch);
      if (p.__http) return p;
      const baseRes = await baseOr(p.b, base);
      if (baseRes.__http) return baseRes;
      return impactHandler(cfg, p.b, baseRes.target, opts || {});
    },
    coupling: async (branch, file, limit) => {
      const p = pre(branch);
      if (p.__http) return p;
      const r = await couplingReport(p.b.worktree, file, { limit });
      return { branch: p.b.branch, ...r };
    },
    review: async (branch, base) => {
      const p = pre(branch);
      if (p.__http) return p;
      const baseRes = await baseOr(p.b, base);
      if (baseRes.__http) return baseRes;
      return reviewEvidence(cfg, p.b, baseRes.target);
    },
    // head：证据包（/review）返回的提交。带上它，分支在审查期间被快进时会回 409，而不是拿新代码复核旧结论
    reviewValidate: async (branch, base, findings, head) => {
      const p = pre(branch);
      if (p.__http) return p;
      const baseRes = await baseOr(p.b, base);
      if (baseRes.__http) return baseRes;
      return reviewValidate(cfg, p.b, baseRes.target, findings, head);
    },
    reindex: async (branch) => {
      const targets = branch ? [resolve(branch)] : cfg.branches;
      if (branch && !targets[0]) return notFound(branch);
      // 打「强制重跑」标记：runOne 看到就无条件 analyze（只豁免一次，无论成败都会清掉）。
      // （旧做法只把 indexedCommit 置空，下一轮 fetchAndDecide 会立刻从 meta.json 读回真值，
      //   needsSync 又变 false，远端没动时 analyze 根本不会跑。）
      for (const b of targets) {
        if (b) {
          b.forceReindex = true;
          b.needsSync = true;
          logger.info(`${b.branch} 手动触发重建（增量）`);
        }
      }
      loop.requestRound(false);
      return { accepted: true, branches: targets.filter(Boolean).map((b) => b.branch), note: '已触发同步，索引会在本轮重跑（增量）' };
    },
    layering: async (branch) => {
      const p = pre(branch, { index: true });
      if (p.__http) return p;
      return layeringHandler(cfg, p.b, layersConfig);
    },
    // 跨分支合并风险评估：只读 git（merge-base/diff/merge-tree）+ srcloc + 冲突符号调用方，不碰任何分支
    mergeRisk: async (branch, branch2) => {
      const p = pre(branch);
      if (p.__http) return p;
      if (!branch2 || !String(branch2).trim()) return { __http: 400, error: '缺少 branch2（要和 branch 对比的另一个分支）' };
      return mergeRiskHandler(cfg, p.b, branch2);
    },
    // 私有符号反向依赖：_ 前缀符号被跨文件调用（__all__ 白名单豁免）
    privateLeak: async (branch) => {
      const p = pre(branch, { index: true });
      if (p.__http) return p;
      return privateLeakHandler(cfg, p.b);
    },
    layeringReload: () => {
      layersConfig = loadLayers(cfg.layersPath);
      if (layersConfig.error) return { __http: 502, ok: false, error: `分层规则配置不可用：${layersConfig.error}` };
      return { ok: true, layers: layersConfig.layers.length, forbidden: layersConfig.forbidden.length };
    },
    hotspots: async (branch) => {
      const p = pre(branch);
      if (p.__http) return p;
      return { branch: p.b.branch, ...(await staticHotspots(p.b.worktree)) };
    },
    profile: async (body) => profileHandler(cfg, body),
    glossary: async (q) => glossaryHandler(cfg, cfg.glossaryPath, q),
    glossaryAdd: (entry) => addTermHandler(cfg, cfg.glossaryPath, entry),
    // 产物侧证据（rea）：静态清单不启 Ghidra（~2s），二进制分析启 Ghidra（~20s，慢但一次可缓存）
    artifact: async (branch, artifactPath) => {
      const p = pre(branch);
      if (p.__http) return p;
      return inspectArtifact(cfg, branch, artifactPath);
    },
    binary: async (body) => {
      const branch = body && body.branch;
      const p = pre(branch);
      if (p.__http) return p;
      const action = String((body && body.action) || 'overview');
      return analyzeBinary(cfg, branch, body && body.path, action, {
        procedure: body && body.procedure,
        cacheSeconds: body && body.cache_seconds,
      });
    },
  };
}

function main() {
  let cfg;
  try {
    cfg = loadConfig(CONFIG_PATH);
  } catch (e) {
    // 配置错（缺环境变量 / 维度和索引不一致 / secrets 文件读不到）→ 启动就失败。计划任务是直接起 node.exe 的，
    // stderr 没人看：原因必须落到日志文件里，否则服务「开机没起来」却查不到为什么。
    const msg = `${new Date().toISOString()} [ERROR] 守护进程启动失败（配置没有通过校验）：${e.message}\n`;
    try { fs.appendFileSync(path.join(__dirname, 'logs', 'daemon.log'), msg); } catch { /* 日志目录都没有：只剩 stderr */ }
    process.stderr.write(msg);
    process.exit(1);
  }
  const logger = new Logger(cfg.logDir);
  const daemon = initState(cfg);
  const queue = new AnalysisQueue(cfg.analyzeConcurrency);
  const loop = new Loop(cfg, queue, logger);
  const ragStatus = makeRagStatus(cfg);
  const handlers = buildHandlers(cfg, daemon, queue, loop, logger, ragStatus);
  const healRag = makeRagHealer(cfg, logger, ragStatus);
  const mode = process.argv[2] || 'serve';

  if (mode === 'check') {
    const st = buildStatus(cfg, daemon, queue, loop);
    console.log(JSON.stringify({ ...st, rag: { status: 'unknown', note: 'check 模式不联网，不查询 9998' } }, null, 2));
    return;
  }

  if (mode === 'dry-run' || mode === 'once') {
    loop.requestRound(mode === 'dry-run');
    waitIdleAndExit(loop, queue, 0, () => {
      console.log(JSON.stringify(buildStatus(cfg, daemon, queue, loop), null, 2));
    });
    return;
  }

  if (mode !== 'serve') {
    console.error(`未知模式: ${mode}（支持 serve/check/dry-run/once）`);
    process.exit(1);
  }

  // --- serve 模式 ---
  fs.mkdirSync(cfg.runDir, { recursive: true });
  const pidFile = path.join(cfg.runDir, 'daemon.pid');
  try {
    const existing = Number(fs.readFileSync(pidFile, 'utf-8').trim());
    if (existing && existing !== process.pid && pidAlive(existing)) {
      // PID 可能被别的进程复用：向本端口握手确认，对方真是守护进程才拒绝双开
      const owner = statusPidSync(cfg.port);
      if (owner === existing) {
        logger.error(`已有守护进程在运行 (pid=${existing})，拒绝双开`);
        process.exit(3);
      }
      logger.warn(`pid 文件指向的进程 ${existing} 不是守护进程（PID 被复用），覆盖 pid 文件`);
    }
  } catch { /* 无 pid 文件，继续 */ }
  // pid 文件等 listen 成功之后再写：端口被占用时进程会退出，提前写下的 pid 会指向一个已经不存在的进程

  const server = http.createServer(makeHandler(handlers, cfg.ragPort));
  server.on('clientError', (err, socket) => {
    // 非法请求行（含无法解析的裸字节）必须销毁连接并回 400；空监听器会让连接一直挂着
    if (socket && socket.writable && !socket.destroyed) {
      socket.end('HTTP/1.1 400 Bad Request\r\nConnection: close\r\nContent-Length: 0\r\n\r\n');
    } else if (socket) {
      socket.destroy();
    }
  });
  server.on('error', (e) => {
    if (e.code === 'EADDRINUSE') {
      logger.error(`端口 ${cfg.port} 已被占用，退出`);
      process.exit(2);
    }
    logger.error('HTTP 服务错误: ' + (e && e.message));
  });
  server.listen(cfg.port, cfg.host, () => {
    fs.writeFileSync(pidFile, String(process.pid)); // 端口已经拿到，这时写才不会留下指向「已退出进程」的 pid
    logger.info(`GitNexus daemon 已启动 http://${cfg.host}:${cfg.port} (pid=${process.pid})，深度剖析端点已挂载`);
    // 每轮判定后刷新 RAG 真实状态，并对「基线落后且没在摄取」的分支补发摄取
    loop.setOnChange(healRag);
    loop.start(cfg.pollIntervalSeconds);
  });

  const shutdown = () => {
    logger.info('收到退出信号，正在关闭...');
    loop.stop();
    killActiveAnalyze();
    server.close(() => {
      try { fs.unlinkSync(pidFile); } catch { /* ignore */ }
      process.exit(0);
    });
    setTimeout(() => process.exit(0), 3000).unref();
  };
  process.on('SIGINT', shutdown);
  process.on('SIGTERM', shutdown);
  // 未捕获异常只记日志、不退出：每个请求处理器都有自己的 try/catch，进程状态不受单个请求影响；
  // 计数与最近一条暴露在 /status 的 daemon 字段里，出了问题看得见。
  process.on('uncaughtException', (e) => {
    daemon.uncaughtExceptions++;
    daemon.lastUncaught = { at: new Date().toISOString(), message: String((e && e.message) || e) };
    logger.error('uncaughtException: ' + ((e && e.stack) || e));
  });
  process.on('unhandledRejection', (e) => {
    daemon.unhandledRejections++;
    logger.error('unhandledRejection: ' + ((e && e.stack) || e));
  });
}

// 直接运行（node daemon.js）才启动；被测试 require 时只导出纯函数，不起服务。
if (require.main === module) main();

module.exports = { buildHandlers, buildStatus, loadLayers, statusPidSync, pidAlive };
