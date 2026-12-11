// 业务术语表（自生长 overlay）：业务概念 → 代码符号锚点。半自动播种，AI 查询时富化。
'use strict';

const fs = require('fs');

// 从 glossary.json 加载术语表；不存在返回空结构（不报错，术语表是渐进积累的）。
function loadGlossaryFull(glossaryPath) {
  let raw;
  try {
    raw = fs.readFileSync(glossaryPath, 'utf8');
  } catch {
    return { data: { terms: [] }, corrupt: false }; // 文件不存在：正常，术语表从空开始
  }
  try {
    const d = JSON.parse(raw);
    if (d && Array.isArray(d.terms)) return { data: d, corrupt: false };
  } catch { /* 落到下面 */ }
  return { data: { terms: [] }, corrupt: true };
}

// 从 glossary.json 加载术语表；不存在返回空结构（术语表是渐进积累的）。
function loadGlossary(glossaryPath) {
  return loadGlossaryFull(glossaryPath).data;
}

function saveGlossary(glossaryPath, data) {
  // 原子写：先写临时文件再替换，避免写一半崩溃把术语表写坏
  try {
    const path = require('path');
    fs.mkdirSync(path.dirname(glossaryPath), { recursive: true });
    const tmp = glossaryPath + '.tmp';
    fs.writeFileSync(tmp, JSON.stringify(data, null, 2));
    fs.renameSync(tmp, glossaryPath);
    return true;
  } catch {
    return false;
  }
}

function matchTerms(data, q) {
  const query = String(q || '').trim().toLowerCase();
  if (!query) return data.terms.slice(0, 20);
  return data.terms.filter((t) => {
    const names = [t.term, ...(t.aliases || [])].map((x) => String(x).toLowerCase());
    return names.some((n) => n === query || n.includes(query) || query.includes(n));
  });
}

// /glossary?q= 处理器
function glossaryHandler(cfg, glossaryPath, q) {
  const data = loadGlossary(glossaryPath);
  const terms = matchTerms(data, q);
  return {
    query: q || null,
    total: data.terms.length,
    matched: terms.length,
    terms,
    hint: terms.length ? '命中术语：用 anchors 定位代码符号，再调 context/impact/trace 展开业务链' : '未命中术语表；可先 /query 语义检索，确认后 POST /glossary 固化锚点',
  };
}

// POST /glossary 固化一条术语（自生长：AI 在真实场景里确认后写回）。
// 这里的「读 → 改 → 写」全程是同步调用、中间没有 await：Node 单线程下两个并发请求不可能交错，
// 所以不需要额外加锁（一旦有人把里面的 fs 调用改成异步版，就必须先加互斥）。
function addTermHandler(cfg, glossaryPath, entry) {
  const loaded = loadGlossaryFull(glossaryPath);
  if (loaded.corrupt) {
    // 文件损坏时绝不能用单条新术语把它覆盖掉——那会永久丢掉已有的全部术语
    return { __http: 409, error: 'glossary.json 已损坏，拒绝覆盖。请先人工修复或移走该文件' };
  }
  const data = loaded.data;
  if (!entry || !entry.term || !Array.isArray(entry.anchors)) {
    return { __http: 400, error: '需要 term + anchors[]' };
  }
  const idx = data.terms.findIndex((t) => t.term === entry.term);
  if (idx >= 0) data.terms[idx] = entry;
  else data.terms.push(entry);
  const saved = saveGlossary(glossaryPath, data);
  if (!saved) {
    // 写盘失败不能回 200 {ok:false}：调用方只看状态码会以为术语已经存上了
    return { __http: 500, error: `术语表写盘失败（${glossaryPath}），这条术语没有保存`, term: entry.term, saved: false };
  }
  return { ok: true, term: entry.term, total: data.terms.length, saved: true };
}

module.exports = { loadGlossary, saveGlossary, matchTerms, glossaryHandler, addTermHandler };
