// 分层违规检查：把 layers.json 的「禁止方向」转成 Cypher（用 GitNexus IMPORTS 边），零额外依赖。
'use strict';

const { gnxRun } = require('./branch');

// 把一个 forbidden 规则转成 Cypher。
function buildCypher(layersByName, rule) {
  const from = layersByName[rule.from];
  const to = layersByName[rule.to];
  const ok = (l) => l && Array.isArray(l.prefixes) && l.prefixes.length > 0;
  if (!ok(from) || !ok(to)) return null;
  const orList = (prefixes) => prefixes.map((p) => `a.filePath STARTS WITH '${p}'`).join(' OR ');
  const fromClause = orList(from.prefixes);
  const toClause = orList(to.prefixes).replace(/a\.filePath/g, 'b.filePath');
  return (
    "MATCH (a:File)-[r:CodeRelation {type:'IMPORTS'}]->(b:File) " +
    `WHERE (${fromClause}) AND (${toClause}) ` +
    'RETURN a.filePath AS importer, b.filePath AS imported, r.reason AS reason'
  );
}

// 解析 cypher CLI 的 markdown 表格输出为行数组。返回 [{importer, imported, reason}]。
function parseMarkdownRows(md) {
  const rows = [];
  const lines = String(md || '').split('\n').map((l) => l.trim()).filter(Boolean);
  let headerIdx = -1;
  for (let i = 0; i < lines.length; i++) {
    if (lines[i].startsWith('|') && lines[i].includes('importer')) { headerIdx = i; break; }
  }
  if (headerIdx < 0) return rows;
  for (let i = headerIdx + 1; i < lines.length; i++) {
    const line = lines[i];
    if (!line.startsWith('|')) continue;
    if (/^\|[\s\-|]+$/.test(line)) continue; // 分隔行
    const cells = line.split('|').map((c) => c.trim()).filter((c) => c !== '');
    if (cells.length >= 2) rows.push({ importer: cells[0], imported: cells[1], reason: cells[2] || null });
  }
  return rows;
}

// glob → 正则（支持 ** 跨目录、* 单级、? 单字符）。用于 exclude 匹配。
function globToRegExp(pat) {
  let re = '';
  for (let i = 0; i < pat.length; i++) {
    const c = pat[i];
    if (c === '*') {
      if (pat[i + 1] === '*') {
        if (pat[i + 2] === '/') { re += '(?:.*/)?'; i += 2; }
        else { re += '.*'; i += 1; }
      } else {
        re += '[^/]*';
      }
    } else if (c === '?') {
      re += '[^/]';
    } else if ('.+^$(){}[]|\\'.includes(c)) {
      re += '\\' + c;
    } else {
      re += c;
    }
  }
  return new RegExp('^' + re + '$');
}

function matchesExclude(file, exclude) {
  if (!exclude || !exclude.length) return false;
  const f = String(file).replace(/\\/g, '/');
  return exclude.some((pat) => globToRegExp(pat).test(f));
}

// /layering 处理器：跑所有 forbidden 规则，返回违规清单。
// gitnexus 调用是 await 的（每个 cypher 进程都要把整个索引库打开，所以逐条跑、不并发）。
async function layeringHandler(cfg, b, layersConfig) {
  if (!layersConfig || !Array.isArray(layersConfig.forbidden) || !Array.isArray(layersConfig.layers) || layersConfig.error) {
    // 配置缺失 / 损坏不是「0 违规」：明确报错，调用方不能把它当成检查通过
    const why = (layersConfig && layersConfig.error) || 'layers 配置缺失或结构不对（需要 layers[] 与 forbidden[]）';
    return { __http: 502, error: `分层规则配置不可用：${why}，本次没有得出任何结论` };
  }
  const layersByName = {};
  for (const l of layersConfig.layers) layersByName[l.name] = l;

  const violations = [];
  const ruleStats = [];
  let errored = 0;
  for (const rule of layersConfig.forbidden) {
    const cypher = buildCypher(layersByName, rule);
    if (!cypher) { errored++; ruleStats.push({ rule: `${rule.from}->${rule.to}`, error: '未知层名或 prefixes 缺失' }); continue; }
    const r = await gnxRun(cfg, b, ['cypher', cypher, '-r', b.name], { timeout: 120000 });
    if (r.code !== 0) { errored++; ruleStats.push({ rule: `${rule.from}->${rule.to}`, error: (r.err || r.out || '').slice(-200) }); continue; }
    const rows = parseMarkdownRows(r.out);
    // 若 cypher 输出是 JSON 包（{markdown,row_count}），解析其 markdown
    let matched = rows;
    if (!matched.length && r.out.startsWith('{')) {
      try { matched = parseMarkdownRows(JSON.parse(r.out).markdown); } catch { matched = rows; }
    }
    let count = 0;
    for (const row of matched) {
      // self 豁免（from == to 的规则，如「页面之间不得互相引用」）：
      //  ① 两边在同一个一级子目录内（views/run-detail 内部互导）；
      //  ② 引用方是直接放在层根目录下的文件（views/RunDetail.vue）——页面引用自己子目录里的组件是正常结构。
      // 旧版比较的是仓库首级目录（所有 views 路径的首级都是 frontend），自豁免等于全豁免，规则从未触发。
      if (rule.selfSubtreesAllowed && rule.from === rule.to) {
        const prefixes = layersByName[rule.from].prefixes;
        const fromRest = restAfterPrefix(row.importer, prefixes);
        const toRest = restAfterPrefix(row.imported, prefixes);
        const sameSubdir = fromRest !== null && toRest !== null && fromRest.split('/')[0] === toRest.split('/')[0];
        const importerAtLayerRoot = fromRest !== null && !fromRest.includes('/');
        if (sameSubdir || importerAtLayerRoot) continue;
      }
      if (matchesExclude(row.importer, layersConfig.exclude) || matchesExclude(row.imported, layersConfig.exclude)) continue;
      violations.push({ rule: `${rule.from}->${rule.to}`, importer: row.importer, imported: row.imported, reason: row.reason });
      count++;
    }
    ruleStats.push({ rule: `${rule.from}->${rule.to}`, count });
  }
  if (layersConfig.forbidden.length > 0 && errored === layersConfig.forbidden.length) {
    // 全部规则都执行失败时不能报「0 违规」——那是最危险的假阴性
    return { __http: 502, error: '分层检查全部失败（GitNexus 查询出错），本次没有得出任何结论', ruleStats };
  }
  const failedRules = ruleStats.filter((r) => r.error).map((r) => r.rule);
  return {
    branch: b.branch,
    indexCommit: b.indexedCommit,
    violations,
    summary: { rules: layersConfig.forbidden.length, violatingRules: ruleStats.filter((r) => r.count > 0).length, totalViolations: violations.length },
    ruleStats,
    // 有规则没跑成：违规数只是下限，顶层必须看得见（旧版只藏在 ruleStats 里，读起来像「全部检查过」）
    partial: failedRules.length > 0,
    failedRules,
  };
}

// 取「命中层前缀之后」的剩余路径；不在该层内返回 null
function restAfterPrefix(file, prefixes) {
  const f = String(file).replace(/\\/g, '/');
  for (const p of prefixes || []) {
    const pp = String(p).replace(/\\/g, '/').replace(/\/$/, '');
    if (f === pp || f.startsWith(pp + '/')) return f.slice(pp.length + 1);
  }
  return null;
}

module.exports = { buildCypher, parseMarkdownRows, layeringHandler, restAfterPrefix, matchesExclude };
