#!/usr/bin/env node
// Secret / personal-info scanner for this repo. Run: node scripts/secret-scan.mjs
// Fails (exit 1) if any forbidden pattern appears outside allowed files.
import fs from 'node:fs';
import path from 'node:path';
import process from 'node:process';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const ALLOWED = new Set(['scripts/secret-scan.mjs']);
const PATTERNS = [
  [/hydsoft/i, 'personal username'],
  [/wxid_/i, 'wechat id'],
  [/(skills_self_evolving|report_qualification|skill_rc_|ops_console|ops-console|qiudebug|translation-merge|translation_skill|temp-new-skills|structured-result-api)/i, 'internal project/branch name'],
  [/[A-Za-z]:\\?(gitnexus-offline|gitnexus-daemon|pyenv|rea-samples|tools\\ghidra|tools\\jdk)/i, 'local absolute path'],
  [/sk-[A-Za-z0-9]{16,}/, 'API key literal'],
  [/(api[_-]?key|password|token)\s*[:=]\s*['"][^'"\s]{8,}['"]/i, 'hardcoded credential'],
  [/(192\.168\.|10\.\d+\.\d+\.\d+|aetrix|myqcloud)/, 'internal address'],
  [/multiagent-dash/, 'intranet pack name'],
];
let hits = 0;
function walk(dir) {
  for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
    const p = path.join(dir, e.name);
    if (e.isDirectory()) { if (e.name === '.git' || e.name === 'node_modules') continue; walk(p); continue; }
    const rel = path.relative(ROOT, p).replaceAll('\\', '/');
    if (ALLOWED.has(rel)) continue;
    if (!/\.(js|mjs|cjs|ts|py|md|json|cmd|ps1|txt|example|yml|yaml)$|^(LICENSE|\.gitignore|.*SUMS.*|.*env\.example)$/.test(e.name) && !e.name.includes('.env')) continue;
    const lines = fs.readFileSync(p, 'utf8').split(/\r?\n/);
    lines.forEach((line, i) => {
      for (const [re, label] of PATTERNS) {
        if (re.test(line)) { console.log(`HIT ${rel}:${i + 1} [${label}] ${line.trim().slice(0, 120)}`); hits++; }
      }
    });
  }
}
walk(ROOT);
console.log(hits === 0 ? 'SECRET SCAN: clean (0 hits)' : `SECRET SCAN: ${hits} HITS — must fix before push`);
process.exit(hits === 0 ? 0 : 1);
