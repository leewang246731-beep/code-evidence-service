// 私有符号反向依赖：`_` 前缀（私有约定）的符号被**别的文件**调用 = 越过了模块边界。
// `__all__` 白名单：定义该符号的文件里显式把它写进 `__all__`（有意对外暴露）则豁免。
// 复用 /layering 的 Cypher 范式，一次查询拿全量（不逐个符号下钻）。
'use strict';

const { gnxRun } = require('./branch');
const { readLines } = require('./srcloc');
const { isTestPath } = require('./evidence');

const MAX_VIOLATIONS = 200;

// 私有符号被跨文件调用的 Cypher：b 是 `_` 前缀的可调用符号（Function/Method/Class 都会匹配到，CALLS 边只连接可调用节点），
// a 是不同文件里的调用方。注意：这个 Cypher 解析器不支持 `(b:Function OR b:Method)` 这种写法，用无标签匹配。
function buildPrivateLeakCypher() {
  return (
    "MATCH (a)-[r:CodeRelation {type:'CALLS'}]->(b) " +
    "WHERE b.name STARTS WITH '_' AND a.filePath <> b.filePath " +
    'RETURN b.name AS privateSymbol, b.filePath AS definedIn, a.name AS caller, a.filePath AS calledFrom, r.reason AS reason'
  );
}

// 解析 cypher CLI 输出：markdown 表格，或 {markdown, row_count} JSON 包。
// 按表头列名取列（列顺序可能变），不按固定下标——否则一改 RETURN 顺序就错位。
function parseCypherRows(out) {
  const text = String(out || '');
  const md = text.startsWith('{') ? (() => { try { return JSON.parse(text).markdown || ''; } catch { return ''; } })() : text;
  const lines = md.split('\n').map((l) => l.trim()).filter(Boolean);
  let headerIdx = -1;
  let header = [];
  for (let i = 0; i < lines.length; i++) {
    if (!lines[i].startsWith('|')) continue;
    const cells = lines[i].split('|').map((c) => c.trim()).filter((c) => c !== '');
    if (cells.includes('privateSymbol') && cells.includes('definedIn')) { headerIdx = i; header = cells; break; }
  }
  if (headerIdx < 0) return [];
  const col = (name) => header.indexOf(name);
  const rows = [];
  for (let i = headerIdx + 1; i < lines.length; i++) {
    const line = lines[i];
    if (!line.startsWith('|') || /^\|[\s\-|]+$/.test(line)) continue;
    const cells = line.split('|').map((c) => c.trim()).filter((c) => c !== '');
    if (cells.length < 4) continue;
    const pick = (name) => { const j = col(name); return j >= 0 && j < cells.length ? cells[j] : null; };
    rows.push({ privateSymbol: pick('privateSymbol'), definedIn: pick('definedIn'), caller: pick('caller'), calledFrom: pick('calledFrom') });
  }
  return rows;
}

// 读取文件里的 `__all__ = [...]`（跨行），返回列出的名字集合；没有 __all__ 返回 null（= 不豁免任何东西）。
function allNames(worktree, file) {
  const got = readLines(worktree, file);
  if (!got) return null;
  const text = (got.raw || got).join('\n');
  const m = /__all__\s*=\s*[\(\[]([\s\S]*?)[\)\]]/.exec(text);
  if (!m) return null;
  const names = new Set();
  for (const s of m[1].matchAll(/['"]([^'"\n]+)['"]/g)) names.add(s[1]);
  return names;
}

// 归属哪个 profile：app/profiles/<名字>/ 下的归该名字；不在 profiles 下的（核心引擎/适配器/测试）归 core。
// 注意：app/profiles/ 里不全是业务 profile——v2（V2 Profile 加载与预检核心，docstring 声明「不得导入任何具体 Profile」）
// 和 _shared 这类基础设施目录归 core，不是 profile。
const CORE_PROFILE_DIRS = new Set(['v2']);
function profileOf(p) {
  const s = String(p || '').replace(/\\/g, '/');
  const m = /(?:^|\/)app\/profiles\/([^/]+)\//.exec(s);
  if (!m) return 'core';
  const name = m[1];
  if (CORE_PROFILE_DIRS.has(name) || name.startsWith('_')) return 'core';
  return name;
}

// 按 profile 聚合（纯函数，供单测）：每个 profile 的 total / realLeaks / testOnlyCallers / definedInTest
function aggregateByProfile(violations) {
  const byProfile = {};
  for (const v of violations) {
    const p = v.profile;
    const e = byProfile[p] || (byProfile[p] = { total: 0, realLeaks: 0, testOnlyCallers: 0, definedInTest: 0 });
    e.total++;
    if (v.realLeak) e.realLeaks++;
    else if (v.definedInTest) e.definedInTest++;
    else e.testOnlyCallers++;
  }
  return byProfile;
}

// /private-leak 处理器。
async function privateLeakHandler(cfg, b) {
  const cypher = buildPrivateLeakCypher();
  const r = await gnxRun(cfg, b, ['cypher', cypher, '-r', b.name], { timeout: 120000 });
  if (r.code !== 0 && !r.out) {
    return { __http: 502, error: '私有符号反向依赖检查失败（GitNexus 查询出错），本次没有得出任何结论', detail: (r.err || r.error || '').slice(-200) };
  }
  const rows = parseCypherRows(r.out);
  if (!rows.length && r.code !== 0) {
    return { __http: 502, error: '私有符号反向依赖检查失败（无结果但退出码非 0）', detail: (r.err || '').slice(-200) };
  }
  const bySymbol = new Map();
  for (const row of rows) {
    // dunder 方法（__init__/__call__…）不是「私有符号」：跨文件的 Foo() 实例化会产生 __init__ 的 CALLS 边，
    // 那是正常构造调用，不是越过模块边界（独立复检实测会产生 15 条假阳性）
    if (!row.privateSymbol || /^__/.test(row.privateSymbol)) continue;
    const key = `${row.definedIn}::${row.privateSymbol}`;
    if (!bySymbol.has(key)) bySymbol.set(key, { privateSymbol: row.privateSymbol, definedIn: row.definedIn, callers: [] });
    bySymbol.get(key).callers.push({ caller: row.caller, calledFrom: row.calledFrom });
  }
  const violations = [];
  const exempted = [];
  for (const [, v] of bySymbol) {
    const all = allNames(b.worktree, v.definedIn);
    const inAll = all !== null && all.has(v.privateSymbol);
    // 去重 + 标 isTest（生产代码调用才算「真泄漏」；测试调用是单测合理行为，但要能一眼筛掉）
    const seen = new Set();
    v.callers = v.callers
      .filter((c) => (seen.has(c.caller + '@' + c.calledFrom) ? false : (seen.add(c.caller + '@' + c.calledFrom), true)))
      .map((c) => ({ ...c, isTest: isTestPath(c.calledFrom) }));
    v.definedInTest = isTestPath(v.definedIn);
    v.profile = profileOf(v.definedIn); // 归属哪个 profile（app/profiles/<名字>/；不在其中的归 core）
    v.productionCallers = v.callers.filter((c) => !c.isTest).length;
    v.realLeak = !v.definedInTest && v.productionCallers > 0;
    if (inAll) {
      exempted.push({ ...v, note: '该符号被定义文件的 __all__ 显式列出（有意对外暴露），已豁免' });
    } else {
      violations.push(v);
    }
  }
  // 真泄漏（生产→生产）排最前，其次仅测试调用，最后「定义在测试文件里的私有符号」
  const rank = (x) => (x.realLeak ? 0 : x.definedInTest ? 2 : 1);
  violations.sort((x, y) => rank(x) - rank(y) || y.callers.length - x.callers.length);
  const realLeaks = violations.filter((v) => v.realLeak).length;
  const testOnly = violations.filter((v) => !v.definedInTest && !v.realLeak).length;
  const definedInTest = violations.filter((v) => v.definedInTest).length;
  // 按 profile 聚合：一眼看出「哪些是某个 profile 的真泄漏、哪些是核心引擎/测试的历史遗留」
  const byProfile = aggregateByProfile(violations);
  return {
    branch: b.branch,
    indexCommit: b.indexedCommit,
    violations: violations.slice(0, MAX_VIOLATIONS),
    totalViolations: violations.length,
    violationsTruncated: violations.length > MAX_VIOLATIONS,
    realLeaks,
    testOnlyCallers: testOnly,
    definedInTest,
    byProfile, // 按 profile（app/profiles/<名字>，其余归 core）聚合：一眼看出哪些是某 profile 的真泄漏、哪些是核心引擎/测试的历史遗留
    exempted: exempted.slice(0, MAX_VIOLATIONS), // 豁免名单（可审计），不只是一个数字
    exemptedCount: exempted.length,
    summary: {
      totalViolations: violations.length,
      realLeaks,
      testOnlyCallers: testOnly,
      definedInTest,
      byProfile,
      exemptedByAll: exempted.length,
      note: '私有 = `_` 前缀（dunder 方法已排除）；被别的文件直接调用就算反向依赖，__all__ 白名单豁免。realLeaks = 生产文件定义且被生产文件调用（真泄漏）；testOnlyCallers = 生产定义但只有测试调用；definedInTest = 定义在测试文件里。byProfile 按 app/profiles/<名字> 聚合（其余归 core），区分「某个 profile 的泄漏」和「核心引擎/测试的历史遗留」。',
    },
  };
}

module.exports = { privateLeakHandler, buildPrivateLeakCypher, parseCypherRows, allNames, profileOf, aggregateByProfile };
