// 配置里的 ${VAR} 展开 + secrets.env 加载（环境变量注入）。
//
// 配置文件（branches.json / rag_config.json）里不再写明文的 key、口令，改成占位符：
//   "${GITNEXUS_EMBEDDING_API_KEY}"          取环境变量；没有设置 → 启动失败并列出缺哪几个
//   "${GITNEXUS_EMBEDDING_MODEL:-embedding-3}" 取环境变量；没有设置用默认值
//
// 环境变量从哪来：**真正的环境变量优先**；没设置的，从 secrets.env 补（KEY=VALUE 每行一条）。
// 开机自启的任务计划程序里没有机会交互式设置环境变量，所以需要这个文件兜底；
// 而在命令行里临时 `$env:GITNEXUS_EMBEDDING_API_KEY=...` 再启动，临时值会盖过文件。
// 换 key / 口令 / 向量模型：只改 secrets.env 这一个文件，然后重启两个服务。
'use strict';

const fs = require('fs');
const path = require('path');

const PATTERN = /\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}/g;
const KEY_RE = /^[A-Za-z_][A-Za-z0-9_]*$/;
const fileLoaded = new Map(); // 哪些变量的当前值是 secrets.env 补进来的（给 /status 报告来源用）

function isSet(v) {
  return v !== undefined && v !== '';
}

// 展开一个字符串里的全部 ${VAR} / ${VAR:-默认值}。缺失的变量名收进 missing（由调用方决定是否报错）。
function expandString(s, env, missing) {
  return String(s).replace(PATTERN, (m, name, def) => {
    if (isSet(env[name])) return env[name];
    if (def !== undefined) return def;
    missing.add(name);
    return '';
  });
}

function walk(value, env, missing) {
  if (typeof value === 'string') return expandString(value, env, missing);
  if (Array.isArray(value)) return value.map((v) => walk(v, env, missing));
  if (value && typeof value === 'object') {
    const out = {};
    for (const k of Object.keys(value)) out[k] = walk(value[k], env, missing);
    return out;
  }
  return value; // 数字 / 布尔 / null 原样
}

// 递归展开配置对象里的所有字符串（返回新对象，不改原对象）。
// 有占位符取不到值 → 抛错，错误信息里列出全部缺失的变量名（一次说清，不用改一个启动一次）。
function expandConfig(value, env = process.env) {
  const missing = new Set();
  const out = walk(value, env, missing);
  if (missing.size) {
    throw new Error(`环境变量未设置：${[...missing].join(', ')}（请设置环境变量，或写进 secrets.env）`);
  }
  return out;
}

// 解析 secrets.env：每行 KEY=VALUE；# 开头是注释；值两边的成对引号会去掉；允许 CRLF。
function parseSecrets(text) {
  const out = {};
  const lines = String(text || '').replace(/^\uFEFF/, '').split(/\r?\n/);
  lines.forEach((raw, idx) => {
    const line = raw.trim();
    if (!line || line.startsWith('#')) return;
    const eq = line.indexOf('=');
    if (eq <= 0) throw new Error(`secrets.env 第 ${idx + 1} 行不是 KEY=VALUE`);
    const key = line.slice(0, eq).trim();
    if (!KEY_RE.test(key)) throw new Error(`secrets.env 第 ${idx + 1} 行的变量名不合法：${key}`);
    let val = line.slice(eq + 1).trim();
    if (val.length >= 2 && ((val.startsWith('"') && val.endsWith('"')) || (val.startsWith("'") && val.endsWith("'")))) val = val.slice(1, -1);
    out[key] = val;
  });
  return out;
}

// 读 secrets.env，把**还没设置**的环境变量补进 env（不改调用方已有传参）。返回从文件补进来的变量名。
// 默认位置的文件不存在不算错（可以完全用真正的环境变量）；但 GITNEXUS_SECRETS_FILE 明确指了一个读不到的文件 → 抛错，
// 否则只会报一串「环境变量未设置」，看不出是路径配错了。文件在但格式不对 → 抛错，不能带着错的主配置继续跑。
function loadSecretsFile(file, env = process.env) {
  const explicit = isSet(process.env.GITNEXUS_SECRETS_FILE);
  if (!file || !fs.existsSync(file)) {
    if (explicit) throw new Error(`GITNEXUS_SECRETS_FILE 指向的文件不存在：${file}`);
    return [];
  }
  let text;
  try {
    text = fs.readFileSync(file, 'utf8');
  } catch (e) {
    throw new Error(`读取 secrets 文件失败 ${file}：${e.message}`);
  }
  const entries = parseSecrets(text);
  fileLoaded.clear(); // 来源以上这一次读到的文件为准
  const loaded = [];
  for (const [k, v] of Object.entries(entries)) {
    // 真正的环境变量优先。已经有值时不动它；值和文件里一样就仍按「文件」报告来源（重复加载 / 值恰好相同）
    if (isSet(env[k])) { if (env[k] === v) fileLoaded.set(k, v); continue; }
    env[k] = v;
    fileLoaded.set(k, v);
    loaded.push(k);
  }
  return loaded;
}

// 每个变量的来源（只给名字，不带值）：env = 真正的环境变量；file = secrets.env；missing = 都没有。
// 「file」指当前值就是 secrets.env 补进来的那个值；之后又被真正的环境变量改过，就算 env。
function sourcesOf(keys, env = process.env) {
  const out = {};
  for (const k of keys) out[k] = !isSet(env[k]) ? 'missing' : fileLoaded.get(k) === env[k] ? 'file' : 'env';
  return out;
}

// secrets.env 的位置：环境变量 GITNEXUS_SECRETS_FILE 优先，否则和配置文件放在同一目录。
function secretsPathFor(configPath) {
  if (isSet(process.env.GITNEXUS_SECRETS_FILE)) return path.resolve(process.env.GITNEXUS_SECRETS_FILE);
  return path.join(path.dirname(path.resolve(configPath)), 'secrets.env');
}

module.exports = { expandString, expandConfig, parseSecrets, loadSecretsFile, sourcesOf, secretsPathFor, PATTERN };
