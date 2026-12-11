// 极简时间戳日志：写文件 + 控制台，按大小做一次轮转（保留 1 份旧日志）。
'use strict';

const fs = require('fs');
const path = require('path');

const MAX_BYTES = 2 * 1024 * 1024; // 2 MiB

class Logger {
  constructor(logDir) {
    this.logDir = logDir;
    this.file = path.join(logDir, 'daemon.log');
    fs.mkdirSync(logDir, { recursive: true });
  }

  _rotate() {
    try {
      const st = fs.statSync(this.file);
      if (st.size > MAX_BYTES) {
        fs.renameSync(this.file, this.file + '.1');
      }
    } catch {
      // 文件不存在等，忽略
    }
  }

  log(level, msg) {
    const line = `${new Date().toISOString()} [${level}] ${msg}`;
    this._rotate();
    try {
      fs.appendFileSync(this.file, line + '\n');
    } catch {
      // 写日志失败不致命
    }
    // 控制台只在非生产或显式打开时打印；这里始终打印便于前台排查
    console.log(line);
  }

  info(msg) { this.log('INFO', msg); }
  warn(msg) { this.log('WARN', msg); }
  error(msg) { this.log('ERROR', msg); }
}

module.exports = { Logger };
