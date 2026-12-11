// RAG 检索客户端：调用本机 127.0.0.1:9998/rag/search 与 /rag/state。
'use strict';

const http = require('http');

// GET 9998 上的一个 JSON 接口。统一补上状态码：调用方要能区分
//   200 正常 / 503 语料还在加载 / 404 仓库未知 / 502、504 传输层失败（不可达、超时）
function ragGet(port, path, timeoutMs) {
  return new Promise((resolve) => {
    const req = http.get({ host: '127.0.0.1', port, path, timeout: timeoutMs }, (res) => {
      let data = '';
      res.setEncoding('utf8');
      res.on('data', (c) => { data += c; });
      res.on('end', () => {
        let d = null;
        try { d = JSON.parse(data); } catch { d = null; }
        if (!d || typeof d !== 'object') {
          resolve({ error: 'RAG 返回非 JSON', results: [], __http: res.statusCode === 200 ? 502 : res.statusCode });
          return;
        }
        resolve({ ...d, __status: res.statusCode });
      });
    });
    req.on('timeout', () => { req.destroy(); resolve({ error: 'RAG 超时', results: [], __http: 504 }); });
    req.on('error', (e) => resolve({ error: `RAG 不可达: ${e.message}`, results: [], __http: 502 }));
  });
}

function ragSearch(cfg, repo, q, timeoutMs = 20000) {
  if (!cfg.ragPort) return Promise.resolve({ error: 'RAG 未配置', results: [], __http: 502 });
  const path = `/rag/search?repo=${encodeURIComponent(repo)}&q=${encodeURIComponent(q)}`;
  return ragGet(cfg.ragPort, path, timeoutMs);
}

// RAG 检索结果对应的 HTTP 状态码（给 /query、/evidence 用）。
// 传输层失败沿用 __http；语料未就绪是 503；其余非 200 的服务端错误一律对外报 502（不是「没查到」）。
function ragHttp(r) {
  if (!r) return 502;
  if (r.__http) return r.__http;
  if (r.__status == null || r.__status === 200) return 200;
  if (r.__status === 503 || r.__status === 404 || r.__status === 400) return r.__status;
  return 502;
}

// 9998 的全局状态（/rag/state）。不可达时 reachable=false，调用方据此显示「RAG 不可达」而不是「没有结果」。
function ragState(cfg, timeoutMs = 4000) {
  if (!cfg.ragPort) return Promise.resolve({ reachable: false, error: 'RAG 未配置' });
  return ragGet(cfg.ragPort, '/rag/state', timeoutMs).then((d) => {
    if (d.error && d.__status !== 200) return { reachable: false, error: d.error };
    const { __status, ...rest } = d;
    return { reachable: true, ...rest };
  });
}

// 去掉内部字段后的结果（对外返回用）
function ragPublic(r) {
  if (!r || typeof r !== 'object') return r;
  const { __status, __http, ...rest } = r;
  return rest;
}

module.exports = { ragSearch, ragState, ragHttp, ragPublic };
