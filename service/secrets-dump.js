'use strict';
// load-env.cmd 用：把 secrets.env 按守护进程同一套规则（lib/envfill.js 的 parseSecrets）解析成规范的 KEY=VALUE 行，
// 交给 cmd 的 for /f 读取——cmd 自己读不了「值带引号」「等号两边有空格」「文件带 BOM」这些写法，而两个服务都能读。
// 解析失败只在 stderr 报原因（行号 / 变量名），绝不回显文件内容：里面是密钥。
// 用法：node secrets-dump.js <secrets.env 路径>
const fs = require('fs');
const { parseSecrets } = require('./lib/envfill');

try {
  const entries = parseSecrets(fs.readFileSync(process.argv[2], 'utf8'));
  for (const [k, v] of Object.entries(entries)) process.stdout.write(`${k}=${v}\n`);
} catch (e) {
  process.stderr.write(`[WARN] load-env.cmd: secrets file could not be read (${e.message}); nothing was loaded from it\n`);
}
