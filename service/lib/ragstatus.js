// /status 里附带的 RAG 真实状态（直接问 9998 的 /rag/state），以及「RAG 基线落后」的自愈补发。
'use strict';

const { ragState } = require('./rag');
const { triggerRagIngest } = require('./loop');

// 后台刷新 + 缓存：/status 本身永远不等 9998（它被 AI 窗口高频轮询，还要给启动时的 pid 握手用）。
// 旧版只显示「上次触发请求是否被接受」——accepted 只说明 RAG 收了请求，摄取到哪一步、
// 基线是否落后于分支、是否失败待重试，全都看不到。
function makeRagStatus(cfg) {
  let cache = { status: 'unknown' };
  let inflight = null;
  let lastBg = 0;
  const mark = (o) => { cache = { ...o, at: new Date().toISOString() }; return cache; };
  async function refresh() {
    if (inflight) return inflight;
    inflight = (async () => {
      const st = await ragState(cfg, 4000);
      if (!st.reachable) return mark({ status: 'unreachable', error: st.error });
      const state = st.state || {};
      const corpus = st.corpus || {};
      const ingest = st.ingest || {};
      const repos = cfg.branches.map((b) => {
        const ing = ingest[b.name] || {};
        const baseline = (state[b.name] || {}).commit || null;
        const head = b.worktreeHead || null;
        return {
          repo: b.name,
          branch: b.branch,
          ready: Object.prototype.hasOwnProperty.call(corpus, b.name),
          chunks: corpus[b.name] ?? 0,
          baseline,
          head,
          // 还没有基线（从没摄取过）也算落后：这时库里的内容不可信（与 9998 的 freshness.stale 同一口径）
          stale: !!(head && head !== baseline),
          ingest: {
            status: ing.status || null,
            startedAt: ing.startedAt || null,
            finishedAt: ing.finishedAt || null,
            error: ing.error || null,
            failCount: ing.failCount || 0,
            nextRetryAt: ing.nextRetryAt || null,
            result: ing.result || null,
          },
        };
      });
      return mark({ status: st.loading ? 'loading' : 'ok', loading: !!st.loading, repos });
    })().catch((e) => mark({ status: 'unreachable', error: String((e && e.message) || e) }))
      .finally(() => { inflight = null; });
    return inflight;
  }
  return {
    get: () => cache,
    refresh,
    // /status 用：缓存还没建立时最多等这一次；之后一律立即返回缓存。
    // 但遇到「语料加载中 / 9998 不可达 / 缓存超过 10 秒」就在后台刷新一次（不阻塞本次响应），
    // 否则启动那一刻抓到的「加载中」快照会一直挂到下一轮轮询（最长 60 秒）。
    // 后台刷新至少间隔 2 秒：9998 不可达时 AI 窗口每来一次 /status 都去敲一下它，没有意义。
    async first() {
      if (cache.status === 'unknown') { await refresh(); return cache; }
      const age = Date.now() - Date.parse(cache.at || 0);
      if (cache.loading || cache.status === 'unreachable' || age > 10000) {
        if (!inflight && Date.now() - lastBg > 2000) { lastBg = Date.now(); refresh().catch(() => {}); }
      }
      return cache;
    },
  };
}

// 纯函数：哪些分支需要补发 RAG 摄取。
// 条件：RAG 可达、该仓库基线落后于分支 HEAD、GitNexus 没在重建该分支、RAG 没在摄取该仓库、
//       上次摄取不是「失败待重试」（RAG 自己会按退避重试）、最近 30 秒内没触发过。
function ragHealTargets(branches, snap, now = Date.now()) {
  if (!snap || snap.status === 'unreachable' || snap.status === 'unknown') return [];
  const out = [];
  for (const b of branches) {
    const r = (snap.repos || []).find((x) => x.repo === b.name);
    if (!r || !r.stale || b.analyzing) continue;
    if (r.ingest && (r.ingest.status === 'running' || r.ingest.status === 'error')) continue;
    if (b.ragIngest && now - Date.parse(b.ragIngest.at) < 30000) continue;
    out.push({ branch: b, rag: r });
  }
  return out;
}

// 自愈：RAG 基线落后于分支 HEAD、且当前没在摄取 → 补发一次增量摄取。
// 覆盖「守护进程重启过」「analyze 成功那一刻 RAG 恰好不可用」「RAG 服务重启过」这些情况——
// 只靠 analyze 成功后触发一次的话，这些情况下该分支的中文检索会一直停在旧基线。
function makeRagHealer(cfg, logger, ragStatus) {
  let running = false;
  return async function heal() {
    if (running || !cfg.ragPort) return;
    running = true;
    try {
      const snap = await ragStatus.refresh();
      for (const t of ragHealTargets(cfg.branches, snap)) {
        logger.info(`${t.branch.branch}: RAG 基线落后于分支（${t.rag.baseline} → ${t.rag.head}），补发增量摄取`);
        triggerRagIngest(cfg, t.branch, logger, { quiet: true, retry: true });
      }
    } catch (e) {
      logger.warn(`RAG 自愈检查异常: ${(e && e.message) || e}`);
    } finally {
      running = false;
    }
  };
}

module.exports = { makeRagStatus, ragHealTargets, makeRagHealer };
