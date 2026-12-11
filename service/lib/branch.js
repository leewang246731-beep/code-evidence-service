// 分支解析 + 统一跑 gitnexus 子进程（注入 storage path + -r 唯一别名，避免读错索引）。
//
// 全部是**异步**接口：旧实现用 spawnSync，子进程运行期间整个 Node 事件循环被卡住，
// 一个慢请求会让其它所有请求（包括 /status）排队。现在等待子进程时事件循环是空闲的。
// 同时用一个容量为 2 的信号量限制并发的 gitnexus 进程数（每个进程都会把几百 MB 的索引库打开）。
'use strict';

const { execFile } = require('child_process');
const { verifySymbolLines } = require('./srcloc');
const { gitShadow } = require('./git');

// 按 git 分支名或索引别名 name 解析到 cfg.branches[] 条目；找不到返回 null。
// 注意：ref 为空时返回 null（不静默落到第一条分支）——多分支场景下静默默认会让人查错分支还不自知。
function resolveBranch(cfg, ref) {
  if (!ref || !String(ref).trim()) return null;
  const r = String(ref).trim().toLowerCase();
  return (
    cfg.branches.find((b) => String(b.branch).toLowerCase() === r) ||
    cfg.branches.find((b) => String(b.name).toLowerCase() === r) ||
    null
  );
}

// 简单信号量：限制同时运行的 gitnexus 进程数
class Semaphore {
  constructor(n) {
    this.free = n;
    this.queue = [];
  }
  async acquire() {
    if (this.free > 0) {
      this.free--;
      return;
    }
    await new Promise((resolve) => this.queue.push(resolve));
  }
  release() {
    const next = this.queue.shift();
    if (next) next();
    else this.free++;
  }
}

const GNX_SEM = new Semaphore(2);
const QUERY_TIMEOUT_MS = 60000; // 旧版 180 秒：索引被写锁占用时会让请求挂很久

function gnxEnv(cfg, b) {
  // GITNEXUS_STORAGE_PATH 放最后：优先级最高，确保读的是 daemon 维护的外部索引
  return { ...process.env, ...cfg.env, GITNEXUS_STORAGE_PATH: b.storage };
}

// 跑一次 gitnexus CLI（异步）。返回 { code, out, err, error }。
async function gnxRun(cfg, b, args, opts = {}) {
  const env = gnxEnv(cfg, b);
  // gitnexus CLI 内部用的是裸命令名 "git"，而它的 cwd 就是 worktree：根目录里一旦有 git.exe/git.cmd 就会被执行。
  // 守护进程自己用绝对路径调 git 管不到它，所以启动前先看一眼（发现就拒绝启动，不替用户删任何文件）。
  const shadow = gitShadow(b.worktree);
  if (shadow) {
    return { code: -1, out: '', err: '', error: `worktree 根目录存在 ${shadow}（会顶替 git 被执行），已拒绝启动 GitNexus CLI` };
  }
  await GNX_SEM.acquire();
  try {
    return await new Promise((resolve) => {
      try {
        execFile(cfg.nodeExe, [cfg.gitnexusCli, ...args], {
          cwd: b.worktree,
          encoding: 'utf8',
          timeout: opts.timeout || QUERY_TIMEOUT_MS,
          maxBuffer: 64 * 1024 * 1024,
          env,
          windowsHide: true,
        }, (err, stdout, stderr) => {
          if (err) {
            resolve({ code: typeof err.code === 'number' ? err.code : -1, out: String(stdout || '').trim(),
              err: String(stderr || '').trim(), error: err.message || String(err) });
          } else {
            resolve({ code: 0, out: String(stdout || '').trim(), err: String(stderr || '').trim(), error: null });
          }
        });
      } catch (e) {
        resolve({ code: -1, out: '', err: '', error: (e && e.message) || String(e) });
      }
    });
  } finally {
    GNX_SEM.release();
  }
}

// 纯函数：校正 process_symbols 的行号。
// GitNexus 的 process（执行流）节点存的是索引建立时的位置，增量分析后可能落后于符号节点；
// definitions 里的位置是新的。用 同文件同符号名 从 definitions 回填。
// 同一文件里同名定义不止一处（多个类都有 run）时**不改**：旧版一律改成行号最小的那一个，
// 把本来正确的行号改错了，还标成 lineTrusted。这种情况留给 verifySymbolLines 按就近原则处理并标歧义。
function reconcileProcessSymbolLines(defs, procSyms) {
  const index = new Map();
  for (const d of defs || []) {
    if (!d || !d.filePath || !d.name) continue;
    const key = `${String(d.filePath).replace(/\\/g, '/')}::${d.name}`;
    const e = index.get(key) || [];
    e.push(d);
    index.set(key, e);
  }
  const out = [];
  const corrected = [];
  for (const p of procSyms || []) {
    if (!p) continue;
    const key = `${String(p.filePath || '').replace(/\\/g, '/')}::${p.name}`;
    const cands = index.get(key);
    if (!cands || !cands.length) {
      out.push({ ...p, lineTrusted: false });
      continue;
    }
    if (cands.some((d) => d.startLine != null && d.startLine === p.startLine)) {
      out.push({ ...p, lineTrusted: true });
      continue;
    }
    if (cands.length > 1) {
      out.push({ ...p, lineTrusted: false, lineAmbiguous: true });
      continue;
    }
    const d = cands[0];
    corrected.push({ name: p.name, file: p.filePath, from: p.startLine, to: d.startLine });
    out.push({ ...p, startLine: d.startLine, endLine: d.endLine ?? p.endLine, lineTrusted: true, lineCorrected: true });
  }
  return { processSymbols: out, corrected };
}

// 纯函数：把一次 CLI 运行结果归类成「业务 JSON / 失败」。
// 先看 stdout 里的 JSON：CLI 的业务错误（如 "Symbol 'x' not found"）也是 JSON，但退出码是 1。
// 旧版先判退出码、只从 stderr 取错误信息，结果把「符号不存在」和「索引库打不开」都变成一句
// "context failed"，上层无法区分「真没有」和「查不了」。
function classifyRun(what, r) {
  const i = r.out.indexOf('{');
  if (i >= 0) {
    let d = null;
    try {
      d = JSON.parse(r.out.slice(i));
    } catch {
      d = null;
    }
    if (d && typeof d === 'object') {
      // 业务错误：以 JSON 里的 error 为准
      if (typeof d.error === 'string' && d.error) return { ...d, __rc: r.code };
      if (r.code === 0) return d;
    }
    // 退出码非 0，或 stdout 以 { 开头却不是合法 JSON（旧版把后者当成 {error: null} 原样返回，
    // /query 于是 200 回了一个看起来像「没结果」的响应）
  }
  if (r.code !== 0) {
    // 失败时 stdout 里可能是 CLI 的 usage / 提示（不是 JSON），不要原样塞进 error
    const msg = (r.err || r.error || '').split('\n').filter((l) => l.trim() && !/^\s*GitNexus\b/.test(l)).join(' ').slice(-300);
    return { error: msg || `${what} failed`, __rc: r.code };
  }
  return { error: `${what} 输出不是 JSON`, __rc: r.code };
}

// 跑一次 CLI 并解析 stdout 里的 JSON；banner 行（"GitNexus Query (1.6.12)"）在 JSON 之前，要跳过。
async function gnxJson(cfg, b, args, opts, what) {
  return classifyRun(what, await gnxRun(cfg, b, args, opts));
}

// 混合检索：转发 gitnexus query，返回 definitions/processes 原始 JSON（process_symbols 行号已校正）。
async function gnxQuery(cfg, b, q) {
  const d = await gnxJson(cfg, b, ['query', q, '-r', b.name], {}, 'query');
  if (d.error) return { ...d, branch: b.branch };
  d.branch = b.branch;
  const rc = reconcileProcessSymbolLines(d.definitions, d.process_symbols);
  d.process_symbols = rc.processSymbols;
  // 以磁盘源码为准再核对一遍：process_symbols 里可能有 definitions 中不存在的符号，
  // 只靠 definitions 回填覆盖不到它们（实测用 run id 查询时仍返回旧行号）。
  const fixed = verifySymbolLines(b.worktree, d.definitions, 30) + verifySymbolLines(b.worktree, d.process_symbols, 40);
  // lineTrusted 是回填阶段的中间标记；核对之后以 lineVerified / lineCorrected / lineUnverified 为准，
  // 留着一个 lineTrusted=false 会让人以为这个位置没核对过。
  for (const p of d.process_symbols) if (p) delete p.lineTrusted;
  if (rc.corrected.length || fixed) {
    d.lineCorrections = rc.corrected;
    d.lineNote = '返回的行号已按磁盘源码核对；lineCorrected=true 表示原始索引位置已过期并被修正';
  }
  return d;
}

// 360° 符号全景：完整源码 + 调用方/被调方 + 执行流（对应 gitnexus context --content）。
// opts.uid 直接按 uid 精确查；opts.file 用文件路径消歧。
async function gnxContext(cfg, b, name, opts = {}) {
  const args = ['context'];
  if (opts.uid) args.push('-u', opts.uid);
  else {
    args.push(name);
    if (opts.file) args.push('-f', opts.file);
  }
  args.push('-r', b.name, '--content');
  return gnxJson(cfg, b, args, {}, 'context');
}

// 形如 "Function:app/x.py:foo" 的字符串是符号 uid（歧义候选里给的就是它），按 uid 精确查
const UID_RE = /^(Function|Method|Class|Property|Variable|Const|Struct|Enum|Trait|Impl|File):(.+):([^:]+)$/;
function looksLikeUid(name) {
  return UID_RE.test(String(name || ''));
}

// 形如 "EvolutionRoundWorkflow.run"（或 "module.Class.run"）的「类名.成员名」写法：开发者按心智模型这么写，
// 但 GitNexus 的符号名只是 `run`，带类前缀不是一个符号名，CLI 直接 404。这里把它解析成「类 → 成员 uid → 精确查」。
const DOTTED_RE = /^[A-Za-z_$][\w$]*(\.[A-Za-z_$][\w$]*)+$/;
function looksLikeDotted(name) {
  return DOTTED_RE.test(String(name || ''));
}

// file 提示的规范化：去两端的引号 / 空格，统一分隔符和大小写，去掉开头的 ./；给的是 worktree 下的绝对路径时换成相对路径
// （CLI 的文件过滤是大小写敏感的「子串匹配」，原样传过去匹配不上）。
function normalizeFileHint(hint, worktree) {
  let h = String(hint || '').trim().replace(/^["']+|["']+$/g, '').replace(/\\/g, '/').replace(/\/+/g, '/');
  if (/^[A-Za-z]:\//i.test(h) && worktree) {
    const wt = String(worktree).replace(/\\/g, '/').replace(/\/+$/, '').toLowerCase();
    if (h.toLowerCase().startsWith(wt + '/')) h = h.slice(wt.length + 1);
  }
  return h.replace(/^\.\//, '');
}

// 符号是不是就在提示的文件里：相对路径 / 只给文件名 / 绝对路径（符号路径可能带或不带 worktree 前缀）都算，
// 但要按路径段对齐（`un.py` 不算命中 `run.py`）。
function sameFile(filePath, hint) {
  const p = String(filePath || '').replace(/\\/g, '/').toLowerCase();
  const h = normalizeFileHint(hint).toLowerCase();
  if (!h) return true;
  if (!h.includes('/')) return p.split('/').pop() === h;
  return p === h || p.endsWith('/' + h) || h.endsWith('/' + p);
}

// 把「类名.成员名」解析成符号。从右往左逐级找类（module.Class.method → 先试 module.Class，再试 Class），
// 定位到类后从它的 outgoing.has_method / has_property 里找成员 uid，再按 uid 精确查一次。
// 返回：找到 → context 结果（带 disambiguated + className + resolvedVia）；找不到 → { status:'not-found', error, className, methodName }。
async function resolveDotted(cfg, b, name, hint, query) {
  const parts = String(name).split('.');
  const method = parts.pop();
  for (let k = parts.length; k >= 1; k--) {
    const cls = parts.slice(-k).join('.'); // 从右往左逐级找类：module.Class.method → 先试 module.Class，再试 Class
    const classCtx = await query(cfg, b, cls, hint ? { file: hint } : {});
    // 索引别名没注册 / 索引库打不开是环境问题（不是「类不存在」）：原样交回上层按 502 处理，别吞成 404
    if (classCtx && classCtx.error && /Repository .* not found|index.*(?:not found|missing|open)/i.test(classCtx.error)) {
      return classCtx;
    }
    if (!classCtx || classCtx.error || classCtx.status !== 'found') continue;
    const outgoing = classCtx.outgoing || {};
    const edges = []
      .concat(outgoing.has_method || [], outgoing.has_property || [], outgoing.methods || [], outgoing.has_static_method || []);
    const hit = edges.find((e) => e && e.name === method && e.uid);
    if (!hit) {
      return { status: 'not-found', error: `类「${cls}」里没有名为「${method}」的方法/属性（可能是字段 / 内部变量，或拼写不同）`, className: cls, methodName: method };
    }
    const second = await query(cfg, b, method, { uid: hit.uid });
    if (second && second.status === 'found') {
      return { ...second, disambiguated: true, resolvedVia: 'class-method', className: cls };
    }
    return { status: 'not-found', error: `成员「${name}」按 uid（${hit.uid}）查询失败`, className: cls, methodName: method };
  }
  return { status: 'not-found', error: `没有找到类「${parts.join('.')}」（查类成员用「类名.成员名」；直接查方法用裸名，或把 /context 歧义候选里的 uid 当 name）`, className: parts.join('.'), methodName: method };
}

// 带消歧的 context。
//   ① 带 file 查 → 找到且就在这个文件里 → 返回；② 不带 file 查；③ 歧义时按 file 挑候选，用 uid 精确再查一次。
//   最后返回的符号不在提示的文件里 → 带 fileHintIgnored: true。
async function gnxContextResolved(cfg, b, name, hintFile, query = gnxContext) {
  const hint = normalizeFileHint(hintFile, b.worktree);
  if (looksLikeUid(name)) return query(cfg, b, name, { uid: name });
  if (looksLikeDotted(name)) return resolveDotted(cfg, b, name, hint, query);
  let res = hint ? await query(cfg, b, name, { file: hint }) : null;
  // 带 file 查到了、却在别的文件里（CLI 的文件过滤没生效）：不能当成「就是这个文件里的它」
  if (hint && res && !res.error && res.status === 'found' && !sameFile((res.symbol || {}).filePath, hint)) res = null;
  if (!res || res.error || res.status === 'ambiguous') {
    const plain = await query(cfg, b, name);
    if (!res || res.error || res.status === 'ambiguous') res = plain;
    if (res && res.status === 'ambiguous') {
      const cands = res.candidates || [];
      const pick = (hint && cands.find((c) => sameFile(c.filePath, hint))) || null;
      if (pick && pick.uid) {
        const second = await query(cfg, b, name, { uid: pick.uid });
        if (second && second.status === 'found') {
          return { ...second, disambiguated: true, candidateCount: cands.length };
        }
      }
    }
  }
  if (res && res.status === 'ambiguous') {
    const cands = res.candidates || [];
    return { ...res, candidateCount: cands.length,
      hint: ['歧义：把 candidates[].uid 作为 name 重查可精确命中；同一文件有多个候选时按 kind/行号挑选',
        hint ? `给定的 file（${hint}）下没有候选` : ''].filter(Boolean).join('；') };
  }
  // 带了 file 提示，最后返回的符号却不在这个文件里：CLI 在指定文件里没找到（回「not found」），退回全局查询命中的是别处的同名符号。
  // 独立复验实测：name=width&file=…/WorkflowTimeline.vue 返回的是 useDangerConfirm.js:40 的 width，
  // status=found、没有任何提示——调用方会以为拿到了自己指定文件里的符号。
  if (hint && res && !res.error && res.status === 'found' && !sameFile((res.symbol || {}).filePath, hint)) {
    return { ...res, fileHintIgnored: true, hint: [`给定的 file 提示（${hint}）没有生效：那个文件里没有这个符号（或索引里没有它的位置），返回的是别的文件里的同名符号，使用前先核对 filePath`, res.hint].filter(Boolean).join('；') };
  }
  return res;
}

module.exports = { resolveBranch, gnxRun, gnxQuery, gnxContext, gnxContextResolved, normalizeFileHint, sameFile, looksLikeDotted, resolveDotted, reconcileProcessSymbolLines, classifyRun };
