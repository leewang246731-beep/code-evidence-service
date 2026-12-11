// 加载并校验 branches.json。校验失败抛出带具体信息的错误，守护进程据此退出。
'use strict';

const fs = require('fs');
const path = require('path');
const { loadSecretsFile, expandConfig, sourcesOf, secretsPathFor } = require('./envfill');

const REQUIRED_ENV_KEYS = [
  'GITNEXUS_FTS_CJK_SEGMENTATION',
  'GITNEXUS_EMBEDDING_DIMS',
  'GITNEXUS_EMBEDDING_MODEL',
];
// 换 key / 口令 / 向量模型：只改 secrets.env（或设真正的环境变量），branches.json 里只写 ${变量名} 占位符。
// /status 里报告这几项的来源（env / file / missing），不带值。
const SECRET_KEYS = ['GITNEXUS_EMBEDDING_API_KEY', 'GITNEXUS_EMBEDDING_URL', 'GITNEXUS_EMBEDDING_MODEL', 'GITNEXUS_EMBEDDING_DIMS'];

// 已有索引建好时用的向量维度（索引目录下 gitnexus.json 的 embeddingDims）；索引还不存在 / 读不出来 → null
function indexDims(storage) {
  try {
    const meta = JSON.parse(fs.readFileSync(path.join(storage, 'gitnexus.json'), 'utf-8'));
    return Number.isInteger(meta.embeddingDims) ? meta.embeddingDims : null;
  } catch {
    return null;
  }
}

function fail(msg) {
  throw new Error(`[config] ${msg}`);
}

function assertDir(p, what) {
  try {
    if (!fs.statSync(p).isDirectory()) fail(`${what} 不是目录: ${p}`);
  } catch {
    fail(`${what} 不存在: ${p}`);
  }
}

function loadConfig(configPath) {
  let raw;
  try {
    raw = JSON.parse(fs.readFileSync(configPath, 'utf-8'));
  } catch (e) {
    fail(`无法解析配置文件 ${configPath}: ${e.message}`);
  }
  // 环境变量注入：配置里的 ${VAR} / ${VAR:-默认值} ← 真正的环境变量优先，没设置的从 secrets.env 补（和 9998 共用同一份）。
  // 有占位符取不到值 → 这里直接失败，错误信息一次列出缺哪几个变量。
  // 不往本进程的 process.env 里写：secrets.env 里只有 9998 用得到的项（数据库口令）不该出现在守护进程
  // 和它启动的每个子进程（gitnexus CLI、git）的环境里。子进程拿到的是下面 cfg.env 里的那几项。
  let secretsEnv = process.env;
  try {
    secretsEnv = Object.assign({}, process.env);
    loadSecretsFile(secretsPathFor(configPath), secretsEnv);
    raw = expandConfig(raw, secretsEnv);
  } catch (e) {
    fail(e.message);
  }

  const port = Number(raw.port);
  if (!Number.isInteger(port) || port < 1 || port > 65535) fail('port 必须是 1..65535 的整数');
  // host 只允许本机回环：服务无鉴权，绑 0.0.0.0 会把它（含 /profile）暴露到局域网
  const host = raw.host || '127.0.0.1';
  if (host !== '127.0.0.1' && host !== 'localhost' && host !== '::1') {
    fail(`host 只允许 127.0.0.1 / localhost / ::1（当前 ${host}）；服务无鉴权，不能对外监听`);
  }
  const ragPort = Number(raw.ragPort === undefined ? 9998 : raw.ragPort);
  if (!Number.isInteger(ragPort) || ragPort < 0 || ragPort > 65535) fail('ragPort 必须是 0..65535 的整数（0 = 关闭 RAG 代理）');
  if (ragPort === port) fail('ragPort 不能与 port 相同');
  const analyzeTimeoutSeconds = Number(raw.analyzeTimeoutSeconds === undefined ? 3600 : raw.analyzeTimeoutSeconds);
  if (!Number.isInteger(analyzeTimeoutSeconds) || analyzeTimeoutSeconds < 60) {
    fail('analyzeTimeoutSeconds 必须是 >=60 的整数（秒）；过小会让 analyze 一启动就被杀');
  }
  // 并行 analyze：同时最多跑几个。每个分支的 worktree / storage 互相独立，数据层安全；
  // 上限收紧到 6，防止把 embedding 配额（各进程自己的节流叠加）和 CPU/磁盘打满。
  const analyzeConcurrency = Number(raw.analyzeConcurrency === undefined ? 2 : raw.analyzeConcurrency);
  if (!Number.isInteger(analyzeConcurrency) || analyzeConcurrency < 1 || analyzeConcurrency > 6) {
    fail('analyzeConcurrency 必须是 1..6 的整数（同时运行的 analyze 数）');
  }
  // 卡死检测：analyze 日志大小在这么多秒内没有任何增长 → 判定卡死并整树杀掉重试；
  // 比干等 analyzeTimeoutSeconds 的总超时快得多。0 = 关闭监控。
  const analyzeStallSeconds = Number(raw.analyzeStallSeconds === undefined ? 300 : raw.analyzeStallSeconds);
  if (!Number.isInteger(analyzeStallSeconds) || analyzeStallSeconds < 0 || (analyzeStallSeconds > 0 && analyzeStallSeconds < 60)) {
    fail('analyzeStallSeconds 必须是 >=60 的整数（秒），或 0（关闭卡死监控）');
  }
  const pollIntervalSeconds = Number(raw.pollIntervalSeconds);
  if (!Number.isInteger(pollIntervalSeconds) || pollIntervalSeconds < 10) {
    fail('pollIntervalSeconds 必须是 >=10 的整数');
  }

  for (const k of ['nodeExe', 'gitnexusCli', 'logDir', 'runDir']) {
    if (typeof raw[k] !== 'string' || !raw[k]) fail(`缺少字段 ${k}`);
  }
  assertDir(path.dirname(raw.nodeExe), 'nodeExe 目录');
  if (!fs.existsSync(raw.nodeExe)) fail(`nodeExe 不存在: ${raw.nodeExe}`);
  if (!fs.existsSync(raw.gitnexusCli)) fail(`gitnexusCli 不存在: ${raw.gitnexusCli}`);

  const env = raw.env || {};
  for (const k of REQUIRED_ENV_KEYS) {
    if (typeof env[k] !== 'string' || !env[k]) fail(`env.${k} 缺失`);
  }
  // 维度一致性：所有分支共享同一 embedding 维度，运行期不可漂移。维度本身不限（换向量模型时可改），
  // 但必须和已有索引对得上——见下面的核对。写法只认纯数字（和 CLI 的校验一致；2e3、0x400 这类 CLI 不收）
  const dimsText = String(env.GITNEXUS_EMBEDDING_DIMS);
  const dims = Number(dimsText);
  if (!/^\d+$/.test(dimsText) || dims < 1) {
    fail(`env.GITNEXUS_EMBEDDING_DIMS 必须是纯数字的正整数（当前 ${env.GITNEXUS_EMBEDDING_DIMS}）`);
  }
  if (env.GITNEXUS_FTS_CJK_SEGMENTATION !== 'none') {
    fail('env.GITNEXUS_FTS_CJK_SEGMENTATION 必须为 none（bigram 会死锁 FTS 构建）');
  }

  const branches = raw.branches;
  if (!Array.isArray(branches) || branches.length === 0) fail('branches 必须是非空数组');
  const seenBranch = new Set();
  const seenWorktree = new Set();
  const seenStorage = new Set();
  const seenName = new Set();
  for (const b of branches) {
    for (const k of ['branch', 'worktree', 'storage', 'name', 'mode']) {
      if (typeof b[k] !== 'string' || !b[k]) fail(`branches[] 缺少字段 ${k}`);
    }
    if (!['branch', 'detached'].includes(b.mode)) fail(`branches[].mode 非法: ${b.mode}`);
    // 可选：跳过 GitNexus FTS 构建（个别仓库的 FTS 在本机死锁；代价是该分支失去关键词通道）
    if (b.skipFts !== undefined && typeof b.skipFts !== 'boolean') fail(`branches[].skipFts 必须是布尔值: ${b.branch}`);
    // 可选：关闭该分支的向量生成（CLI embedding 阶段冻结的绕行方案；配合 syncEmbeddings=true 在分析成功后用独立通路补向量）
    if (b.embeddings !== undefined && typeof b.embeddings !== 'boolean') fail(`branches[].embeddings 必须是布尔值: ${b.branch}`);
    // 可选：分析成功后自动跑 `gitnexus embeddings sync` 补向量（带检查点可续跑）
    if (b.syncEmbeddings !== undefined && typeof b.syncEmbeddings !== 'boolean') fail(`branches[].syncEmbeddings 必须是布尔值: ${b.branch}`);
    // 可选：跳过解析缓存回放（缓存状态可疑/反复中断后的分支）
    if (b.noParseCache !== undefined && typeof b.noParseCache !== 'boolean') fail(`branches[].noParseCache 必须是布尔值: ${b.branch}`);
    assertDir(b.worktree, 'worktree');
    // storage 允许尚不存在（首次建索引时由 analyze 创建），但父目录必须存在
    assertDir(path.dirname(b.storage), 'storage 父目录');
    const wtKey = path.resolve(b.worktree).toLowerCase();
    if (seenWorktree.has(wtKey)) fail(`worktree 被多个分支条目共用: ${b.worktree}（会互相争抢 HEAD）`);
    seenWorktree.add(wtKey);
    if (seenBranch.has(b.branch)) fail(`branch 重复: ${b.branch}`);
    if (seenStorage.has(b.storage)) fail(`storage 重复: ${b.storage}`);
    if (seenName.has(b.name)) fail(`name 重复: ${b.name}`);
    seenBranch.add(b.branch);
    seenStorage.add(b.storage);
    seenName.add(b.name);
  }

  // 已有索引是用当时的向量维度建的：配置和索引对不上时拒绝启动（维度不同时 CLI 直接报错；
  // 维度相同但换了模型时会悄悄搜出垃圾，那种情况 gitnexus.json 里看不出来，只能靠下面的文档约定——
  // 换模型也要删旧索引重建）。
  const drifted = branches.map((b) => ({ b, built: indexDims(b.storage) })).filter((x) => x.built !== null && x.built !== dims);
  if (drifted.length) {
    fail(`向量维度和已有索引不一致：${drifted.map((x) => `${x.b.name} 的索引是 ${x.built} 维`).join('、')}，当前配置是 ${dims} 维。`
      + '换向量模型 / 维度的做法：① 改 secrets.env 里的 GITNEXUS_EMBEDDING_MODEL / GITNEXUS_EMBEDDING_DIMS；'
      + `② 删掉旧索引目录（${drifted.map((x) => x.b.storage).join('；')}），守护进程启动后会按新模型重建；`
      + '③ 重新启动两个服务——RAG 语料库会在 9998 启动时发现模型变了并自动清库重建。'
      + '如果并不想换模型：把 GITNEXUS_EMBEDDING_DIMS 改回去即可。');
  }

  // 产物侧证据 provider（可选）：只校验形状。文件是否存在由 /status.providers 报告，
  // 不让「没装 rea/Ghidra」变成服务启动失败。
  let reaConfig = null;
  if (raw.rea !== undefined && raw.rea !== null) {
    if (typeof raw.rea !== 'object' || Array.isArray(raw.rea)) fail('rea 必须是对象');
    for (const k of ['nodeExe', 'cli', 'ghidraInstallDir', 'javaHome', 'tempDir']) {
      if (raw.rea[k] !== undefined && typeof raw.rea[k] !== 'string') fail(`rea.${k} 必须是字符串`);
    }
    if (raw.rea.artifactRoots !== undefined) {
      if (!Array.isArray(raw.rea.artifactRoots)) fail('rea.artifactRoots 必须是数组');
      for (const x of raw.rea.artifactRoots) if (typeof x !== 'string') fail('rea.artifactRoots 的元素必须是字符串');
    }
    for (const k of ['inspectTimeoutSeconds', 'binaryTimeoutSeconds', 'artifactCacheSeconds', 'binaryCacheSeconds']) {
      if (raw.rea[k] !== undefined && (!Number.isInteger(raw.rea[k]) || raw.rea[k] < 1)) fail(`rea.${k} 必须是正整数`);
    }
    reaConfig = {
      nodeExe: raw.rea.nodeExe || raw.nodeExe,
      cli: raw.rea.cli || null,
      ghidraInstallDir: raw.rea.ghidraInstallDir || null,
      javaHome: raw.rea.javaHome || null,
      tempDir: raw.rea.tempDir || null,
      artifactRoots: raw.rea.artifactRoots || [],
      inspectTimeoutSeconds: raw.rea.inspectTimeoutSeconds || 60,
      binaryTimeoutSeconds: raw.rea.binaryTimeoutSeconds || 180,
      artifactCacheSeconds: raw.rea.artifactCacheSeconds || 300,
      binaryCacheSeconds: raw.rea.binaryCacheSeconds || 600,
    };
  }

  // /status 用：模型和维度是明文；secrets 报告每一项的来源——env（真正的环境变量）/ file（secrets.env）/
  // config（配置里直接写的值，或 ${VAR:-默认值} 取了默认值）/ missing（配置里没有这一项）——不带值
  const from = sourcesOf(SECRET_KEYS, secretsEnv);
  for (const k of SECRET_KEYS) if (from[k] === 'missing' && env[k]) from[k] = 'config';

  return {
    host,
    port,
    pollIntervalSeconds,
    analyzeTimeoutSeconds,
    analyzeConcurrency,
    analyzeStallSeconds,
    ragPort,
    nodeExe: raw.nodeExe,
    gitnexusCli: raw.gitnexusCli,
    logDir: raw.logDir,
    runDir: raw.runDir,
    env,
    branches,
    embedding: { model: env.GITNEXUS_EMBEDDING_MODEL, dims },
    secrets: from,
    // 深度剖析可选配置（不做硬校验，缺失时相关端点返回「未配置」）
    layersPath: raw.layersPath || null,
    glossaryPath: raw.glossaryPath || null,
    review: raw.review || null,
    profile: raw.profile || { enabled: false },
    // 产物侧证据 provider（rea）：只校验形状，缺文件由 /status.providers 报告，不阻塞启动
    rea: reaConfig,
  };
}

module.exports = { loadConfig };
