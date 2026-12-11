// HTTP 路由：/status /sync + 深度剖析端点（query/runtime/impact/coupling/review/review-validate/layering/profile/hotspots/glossary/grep）+ /rag 代理。
'use strict';

const http = require('http');

function send(res, code, obj) {
  const body = JSON.stringify(obj, null, 2);
  res.writeHead(code, { 'Content-Type': 'application/json; charset=utf-8', 'Content-Length': Buffer.byteLength(body) });
  res.end(body);
}

// 把 /rag/* 代理到 RAG 服务（127.0.0.1:<ragPort>）。
function proxyRag(ragPort, req, res) {
  if (!ragPort) return send(res, 502, { error: 'RAG 服务未配置（ragPort=0）' });
  const options = {
    host: '127.0.0.1',
    port: ragPort,
    path: req.url,
    method: req.method,
    headers: { ...req.headers, host: `127.0.0.1:${ragPort}` },
  };
  const upstream = http.request(options, (ur) => {
    if (res.headersSent) { ur.resume(); return; }
    res.writeHead(ur.statusCode, ur.headers);
    ur.pipe(res);
    // 响应头已经发给客户端之后上游断了：不主动断开的话客户端收不到任何结束信号，会一直挂到自己超时
    const cut = () => { if (!res.writableEnded) res.destroy(); };
    ur.on('error', cut);
    ur.on('aborted', cut);
    ur.on('close', () => { if (!res.writableEnded && !ur.complete) res.destroy(); });
  });
  // 上游超时：RAG 冷启动/重建索引时长时间不响应，不能让连接无限挂着
  upstream.setTimeout(120000, () => upstream.destroy(new Error('upstream timeout')));
  upstream.on('error', () => {
    if (!res.headersSent) send(res, 502, { error: `RAG 服务不可达或超时（127.0.0.1:${ragPort}）` });
    else res.destroy();
  });
  // 客户端提前断开时销毁上游请求。
  // 注意必须监听 socket 的 close：Node 24 下 GET 请求一读完请求体 req 就会 emit 'close'，
  // 早于上游响应——监听 req 的 close 会把上游连接提前销毁，导致 /rag/* 全部 502。
  // 响应结束后要把监听器摘掉：keep-alive 连接会被多个请求复用，只加不减的话第 11 个请求起就是监听器泄漏告警。
  const onClose = () => { if (!res.writableEnded) upstream.destroy(); };
  req.socket.on('close', onClose);
  const cleanup = () => { req.socket.removeListener('close', onClose); };
  res.on('finish', cleanup);
  res.on('close', cleanup);
  req.pipe(upstream);
}

const MAX_BODY_BYTES = 5 * 1024 * 1024;

// 只接受本机回环地址的直接调用。服务绑定在 127.0.0.1，但浏览器里的任意网页都能向它发请求
// （text/plain 的 POST 不触发预检，/reindex、/glossary 这类写接口会被网页脚本盲打；DNS 重绑定还能读走响应）。
// 判定：Host 不是回环（重绑定）、Origin 来自非回环站点（网页脚本）、Sec-Fetch-Site 跨站 → 一律 403。
const LOOPBACK_HOST = /^(127\.0\.0\.1|localhost|\[::1\])(:\d+)?$/i;
// 会改状态的接口。它们只给脚本 / 命令行用：带 Origin 的请求来自浏览器页面，
// 本机的 localhost 页面能通过回环检查，而一个 text/plain 的表单就能拼出 {"force":true} 触发全库重嵌入。
const MUTATING = new Set(['/sync', '/reindex', '/profile', '/glossary', '/layering/reload', '/rag/ingest']);

function isLocalRequest(req) {
  const h = req.headers || {};
  const host = String(h.host || '').trim().toLowerCase();
  if (host && !LOOPBACK_HOST.test(host)) return false;
  if (h.origin) {
    let ok = false;
    try { ok = LOOPBACK_HOST.test(new URL(String(h.origin)).host); } catch { ok = false; }
    if (!ok) return false;
  }
  // 浏览器对跨站请求会带 cross-site；同站不同端口的本机页面（如 localhost:5173 的前端）是 same-site，放行
  const site = h['sec-fetch-site'];
  if (site === 'cross-site') return false;
  return true;
}

// 与 9998 的 BROWSER_HEADERS 是同一份判定：Origin，或任何一个 Sec-Fetch-* 头（site / mode / dest / user）。
// 真实浏览器发的 POST 一定带 Origin；只带 Sec-Fetch-Dest / Sec-Fetch-User 的也要拒（独立复检指出之前这两项漏了）。
const BROWSER_HEADERS = ['origin', 'sec-fetch-site', 'sec-fetch-mode', 'sec-fetch-dest', 'sec-fetch-user'];

function isBrowserRequest(req) {
  const h = req.headers || {};
  return BROWSER_HEADERS.some((k) => h[k] !== undefined && h[k] !== '');
}

// 请求体按 Buffer 收集后一次性解码。
// 旧实现 `data += c` 逐 chunk 转字符串，中文等多字节字符恰好在 chunk 边界被切开时会产生 U+FFFD，
// /runtime 的中文日志、/glossary 的中文术语会被间歇性写坏。
function readBody(req) {
  return new Promise((resolve) => {
    const chunks = [];
    let size = 0;
    let done = false;
    req.on('data', (c) => {
      if (done) return;
      size += c.length;
      if (size > MAX_BODY_BYTES) {
        done = true;
        chunks.length = 0;
        resolve({ tooLarge: true });
        return;
      }
      chunks.push(c);
    });
    req.on('end', () => { if (!done) { done = true; resolve({ tooLarge: false, raw: Buffer.concat(chunks).toString('utf8') }); } });
    req.on('error', () => { if (!done) { done = true; resolve({ tooLarge: false, raw: '' }); } });
  });
}

// 解析 JSON 请求体。失败统一返回 {__http, error}（null / 数组 / 非法 JSON / 超限都不会再变成 500）。
async function parseJsonBody(req) {
  const r = await readBody(req);
  if (r.tooLarge) return { __http: 413, error: `请求体超过 ${MAX_BODY_BYTES / 1024 / 1024}MB` };
  if (!r.raw) return {};
  let data;
  try { data = JSON.parse(r.raw); } catch { return { __http: 400, error: 'body 不是合法 JSON' }; }
  if (!data || typeof data !== 'object' || Array.isArray(data)) return { __http: 400, error: 'body 必须是 JSON 对象' };
  return data;
}

function badParam(v) {
  return typeof v === 'string' && /[\u0000-\u0008\u000e-\u001f]/.test(v);
}

// 把 URL 编码的参数解码：先严格按 UTF-8，解不出再按 GBK（Git Bash 的 curl 会发 GBK 字节）。
function decodeParam(raw) {
  if (raw == null) return null;
  const cleaned = String(raw).replace(/\+/g, ' ');
  const bytes = [];
  for (let i = 0; i < cleaned.length; i++) {
    if (cleaned[i] === '%' && i + 2 < cleaned.length && /^[0-9a-fA-F]{2}$/.test(cleaned.slice(i + 1, i + 3))) {
      bytes.push(parseInt(cleaned.slice(i + 1, i + 3), 16));
      i += 2;
    } else {
      bytes.push(cleaned.charCodeAt(i) & 0xff);
    }
  }
  const buf = Buffer.from(bytes);
  // fatal:true —— 只有真的不是合法 UTF-8 才回退 GBK（旧实现按「含不含 U+FFFD」判断，合法的 U+FFFD 会被误转成「锟斤拷」）
  try { return new TextDecoder('utf-8', { fatal: true }).decode(buf); } catch { /* 回退 GBK */ }
  try { return new TextDecoder('gbk').decode(buf); } catch { return buf.toString('utf8'); }
}

// 手动解析 query string（兼容 UTF-8/GBK），替代 URLSearchParams 的纯 UTF-8 解码。
function parseQuery(rawQuery) {
  const out = Object.create(null);
  for (const part of (rawQuery || '').split('&')) {
    if (!part) continue;
    const idx = part.indexOf('=');
    if (idx < 0) { out[decodeParam(part)] = ''; continue; }
    out[decodeParam(part.slice(0, idx))] = decodeParam(part.slice(idx + 1));
  }
  return out;
}

// handlers: { status(), sync(), query(branch,q), runtime(branch,log), impact(branch,base),
//             coupling(branch,file,limit), review(branch,base), reviewValidate(branch,base,findings), reindex(branch),
//             layering(branch), layeringReload(), profile(body), hotspots(branch),
//             glossary(q), glossaryAdd(entry) }
// 所有 handler 都可以返回 Promise；返回 {__http: N, ...} 时用该状态码响应。
function makeHandler(handlers, ragPort) {
  return async (req, res) => {
    try {
      const method = (req.method || '').toUpperCase();
      if (!isLocalRequest(req)) return send(res, 403, { error: '只接受本机回环地址的直接调用（拒绝来自网页脚本或非回环 Host 的请求）' });
      let pathname = '/';
      let sp = null;
      try {
        const u = new URL(req.url, 'http://localhost');
        pathname = u.pathname;
        // 兼容 GBK：手动解析 query，避免 URLSearchParams 把 GBK 字节按 UTF-8 解成乱码
        sp = parseQuery(u.search.startsWith('?') ? u.search.slice(1) : '');
      } catch { /* 404 */ }

      // 写接口只给脚本 / 命令行用：来自浏览器页面（哪怕也是本机的 localhost 页面）的一律拒绝
      if (method === 'POST' && MUTATING.has(pathname) && isBrowserRequest(req)) {
        return send(res, 403, { error: '这个接口会改变状态，只接受脚本 / 命令行直接调用，不接受来自浏览器页面的请求' });
      }

      // /rag/* 代理到 RAG 服务
      if (pathname.startsWith('/rag/')) {
        return proxyRag(ragPort, req, res);
      }

      const get = (k) => (sp ? (sp[k] !== undefined ? sp[k] : null) : null);

      // handler 返回 {__http: N, ...} 时用该状态码（此前所有错误都是 200，只看状态码会误判成「没证据」）
      const reply = async (promise) => {
        const r = await promise;
        const code = r && r.__http ? r.__http : 200;
        if (r && r.__http) { const { __http, ...rest } = r; return send(res, code, rest); }
        return send(res, code, r);
      };

      if (method === 'GET' && pathname === '/status') return reply(Promise.resolve(handlers.status()));
      if (method === 'POST' && pathname === '/sync') {
        const accepted = handlers.sync();
        return send(res, accepted ? 202 : 200, { accepted, alreadyRunning: !accepted });
      }

      // 控制字符会透传到 spawnSync 同步抛错；以 - 开头会被 gitnexus/git 当成命令行选项
      const bad = (v) => badParam(v) || (typeof v === 'string' && v.trim().startsWith('-'));
      if (method === 'GET' && pathname === '/query') {
        const q = get('q');
        if (!q || !String(q).trim()) return send(res, 400, { error: '缺少 q（不能是空白）' });
        if (bad(q)) return send(res, 400, { error: 'q 不能含控制字符，也不能以 - 开头' });
        return reply(handlers.query(get('branch'), q));
      }
      if (method === 'POST' && pathname === '/runtime') {
        const body = await parseJsonBody(req);
        if (body.__http) return send(res, body.__http, { error: body.error });
        return reply(handlers.runtime(body.branch, body.log));
      }
      if (method === 'GET' && pathname === '/impact') {
        // offset/limit 只认非负整数：非法值（abc、负数、NaN）一律按 0 处理，避免 Math.max(0, NaN) 造成「totalSymbols>0 但本页 0 条」的自相矛盾
        const nonNegInt = (v) => { const n = parseInt(v, 10); return Number.isFinite(n) && n >= 0 ? n : 0; };
        const offset = get('offset') ? nonNegInt(get('offset')) : 0;
        const limit = get('limit') ? nonNegInt(get('limit')) : 0;
        return reply(handlers.impact(get('branch'), get('base'), { offset, limit }));
      }
      if (method === 'GET' && pathname === '/coupling') {
        const limit = get('limit') ? parseInt(get('limit'), 10) : undefined;
        return reply(handlers.coupling(get('branch'), get('file') || undefined, limit));
      }
      if (method === 'POST' && pathname === '/review') {
        const body = await parseJsonBody(req);
        if (body.__http) return send(res, body.__http, { error: body.error });
        return reply(handlers.review(body.branch, body.base));
      }
      // 审查结论的行号复核：AI 窗口写完 findings 后提交，服务逐条核对 file/line 是否落在真实变更行上
      // head：证据包返回的提交；分支在审查期间被快进时回 409
      if (method === 'POST' && pathname === '/review/validate') {
        const body = await parseJsonBody(req);
        if (body.__http) return send(res, body.__http, { error: body.error });
        return reply(handlers.reviewValidate(body.branch, body.base, body.findings, body.head));
      }
      if (method === 'POST' && pathname === '/reindex') {
        const body = await parseJsonBody(req);
        if (body.__http) return send(res, body.__http, { error: body.error });
        return reply(handlers.reindex(body.branch));
      }

      if (method === 'GET' && pathname === '/evidence') {
        const q = get('q');
        if (!q || !String(q).trim()) return send(res, 400, { error: '缺少 q（不能是空白）' });
        if (bad(q)) return send(res, 400, { error: 'q 不能含控制字符，也不能以 - 开头' });
        return reply(handlers.evidence(get('branch'), q));
      }
      if (method === 'GET' && pathname === '/context') {
        const name = get('name');
        if (!name || !String(name).trim()) return send(res, 400, { error: '缺少 name（符号名，不能是空白）' });
        if (bad(name)) return send(res, 400, { error: 'name 不能含控制字符，也不能以 - 开头' });
        const file = get('file') || null;
        if (file && (bad(file) || file.includes('..'))) return send(res, 400, { error: 'file 参数不合法' });
        return reply(handlers.context(get('branch'), name, file));
      }
      // 精确文本检索：q 允许以 - 开头（经 -e 传给 git grep，不会被当成选项）
      if (method === 'GET' && pathname === '/grep') {
        const q = get('q');
        if (!q || !String(q).trim()) return send(res, 400, { error: '缺少 q（不能是空白）' });
        if (badParam(q)) return send(res, 400, { error: 'q 不能含控制字符' });
        return reply(handlers.grep(get('branch'), q, { path: get('path'), maxLines: get('max_lines'), all: get('all') === '1' }));
      }
      if (method === 'GET' && pathname === '/layering') {
        return reply(handlers.layering(get('branch')));
      }
      if (method === 'POST' && pathname === '/layering/reload') {
        return reply(Promise.resolve(handlers.layeringReload()));
      }
      if (method === 'GET' && pathname === '/merge-risk') {
        return reply(handlers.mergeRisk(get('branch'), get('branch2')));
      }
      if (method === 'GET' && pathname === '/private-leak') {
        return reply(handlers.privateLeak(get('branch')));
      }
      if (method === 'GET' && pathname === '/hotspots') {
        return reply(handlers.hotspots(get('branch')));
      }
      // 产物侧证据（rea）：GET /artifact?branch=&path= 静态清单（sha256/大小/类型）
      if (method === 'GET' && pathname === '/artifact') {
        const p = get('path');
        if (!p || !String(p).trim()) return send(res, 400, { error: '缺少 path（相对分支工作区或白名单内的绝对路径）' });
        if (bad(p)) return send(res, 400, { error: 'path 不合法' });
        return reply(handlers.artifact(get('branch'), p));
      }
      // 产物侧证据（rea + Ghidra）：POST /binary {branch,path,action,procedure}
      if (method === 'POST' && pathname === '/binary') {
        const body = await parseJsonBody(req);
        if (body.__http) return send(res, body.__http, { error: body.error });
        return reply(handlers.binary(body));
      }
      if (method === 'POST' && pathname === '/profile') {
        const body = await parseJsonBody(req);
        if (body.__http) return send(res, body.__http, { error: body.error });
        return reply(handlers.profile(body));
      }
      // 统一经 reply()：handler 返回 {__http} 时用真实状态码（此前 glossary 新增失败回的是 200 + error 字段）
      if (method === 'GET' && pathname === '/glossary') {
        return reply(handlers.glossary(get('q')));
      }
      if (method === 'POST' && pathname === '/glossary') {
        const body = await parseJsonBody(req);
        if (body.__http) return send(res, body.__http, { error: body.error });
        return reply(handlers.glossaryAdd(body));
      }

      return send(res, 404, {
        endpoints: [
          'GET /status', 'POST /sync',
          'GET /query?branch=&q=', 'POST /runtime',
          'GET /evidence?branch=&q=', 'GET /context?branch=&name=', 'GET /grep?branch=&q=&path=',
          'GET /impact?branch=&base=', 'GET /coupling?branch=&file=&limit=',
          'POST /review', 'POST /review/validate', 'POST /reindex',
          'GET /layering?branch=', 'POST /layering/reload',
          'GET /merge-risk?branch=&branch2=', 'GET /private-leak?branch=',
          'GET /hotspots?branch=', 'POST /profile',
          'GET /artifact?branch=&path=', 'POST /binary {branch,path,action,procedure?}',
          'GET /glossary?q=', 'POST /glossary',
        ],
      });
    } catch (e) {
      return send(res, 500, { error: String(e && e.message || e) });
    }
  };
}

module.exports = { makeHandler, proxyRag, isBrowserRequest, BROWSER_HEADERS };
