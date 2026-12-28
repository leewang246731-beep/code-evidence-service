'use strict';
// srcloc 冒烟测试（node:test，零依赖）：定义扫描 + 行号核对标记。
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const { isSourceFile, scanDefs, verifySymbolLines } = require(path.join(__dirname, '..', 'lib', 'srcloc.js'));

const SAMPLE = [
  '// demo',
  'function alpha(x) {',
  '  return x + 1;',
  '}',
  '',
  'class Beta {',
  '  run() {',
  '    return 1;',
  '  }',
  '}',
  '',
].join('\n');

test('srcloc：isSourceFile 识别源码扩展名', () => {
  assert.equal(isSourceFile('a.js'), true);
  assert.equal(isSourceFile('a.ts'), true);
  assert.equal(isSourceFile('a.py'), true);
  assert.equal(isSourceFile('a.md'), false);
});

test('srcloc：scanDefs 找到 function/class 与起始行', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'srcloc-'));
  try {
    fs.writeFileSync(path.join(dir, 'a.js'), SAMPLE, 'utf8');
    const defs = scanDefs(dir, 'a.js');
    assert.ok(Array.isArray(defs), 'scanDefs 返回数组');
    const alpha = defs.find((d) => d.name === 'alpha');
    const beta = defs.find((d) => d.name === 'Beta');
    assert.ok(alpha, '应找到函数 alpha');
    assert.equal(alpha.line, 2);
    assert.ok(beta, '应找到类 Beta');
    assert.equal(beta.line, 6);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('srcloc：verifySymbolLines 行号对得上标 lineVerified；错了修正并标 lineCorrected', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'srcloc-'));
  try {
    fs.writeFileSync(path.join(dir, 'a.js'), SAMPLE, 'utf8');
    const okItem = { filePath: 'a.js', name: 'alpha', startLine: 2, type: 'Function' };
    const wrongItem = { filePath: 'a.js', name: 'alpha', startLine: 40, type: 'Function' };
    const corrected = verifySymbolLines(dir, [okItem, wrongItem]);
    assert.equal(okItem.lineVerified, true);
    assert.equal(okItem.lineCorrected, undefined);
    assert.equal(wrongItem.lineCorrected, true);
    assert.equal(wrongItem.startLine, 2);
    assert.equal(corrected, 1);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
