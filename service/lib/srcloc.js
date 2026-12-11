// 源码定位：直接读 worktree 里的文件，找出符号定义所在的真实行号。
//
// 为什么需要它：GitNexus 的 process（执行流）节点里存的是索引建立时的位置，增量分析后可能落后于
// 真实文件（实测同一符号 process_symbols 给 505、文件里是 569）。用户要拿行号去代码里核对，
// 所以凡是返回给调用方的「文件:行号」，都以磁盘上的源码为准核对一遍。
//
// 全文件只有这一套「定义识别」规则（scanAll）：/runtime、/impact、/review、/context、/query、/evidence
// 共用，避免同一个函数在不同接口里被认成不同的行。
'use strict';

const fs = require('fs');
const path = require('path');

const MAX_FILE = 2 * 1024 * 1024;
// 缓存条目上限。一次 /impact 要扫 870 多个源码文件：上限太小（旧值 300）的话，扫描过程中缓存就被整体清空，
// 下一次请求又从读盘、扫描重来——实测 /impact 因此从 2.8 秒涨到 4.4 秒。
const MAX_CACHE = 4000;
const cache = new Map(); // absPath -> { mtimeMs, lines }
const DEF_CACHE = new Map(); // lines 数组 -> 扫描结果（readLines 在文件没变时返回同一个数组）

function readLines(worktree, filePath) {
  if (!worktree || !filePath) return null;
  const rel = String(filePath).replace(/\//g, path.sep);
  const abs = path.isAbsolute(rel) ? rel : path.join(worktree, rel);
  try {
    const st = fs.statSync(abs);
    if (!st.isFile() || st.size > MAX_FILE) return null;
    const hit = cache.get(abs);
    if (hit && hit.mtimeMs === st.mtimeMs) return hit.lines;
    if (cache.size > MAX_CACHE) cache.clear();
    const lines = fs.readFileSync(abs, 'utf8').split(/\r?\n/);
    // 文件以换行结尾时 split 会多出一个空尾元素——它不是一行。不去掉的话行数多 1，文件末尾的后一行不算越界。
    if (lines.length && lines[lines.length - 1] === '') lines.pop();
    if (lines.length && lines[0].charCodeAt(0) === 0xfeff) lines[0] = lines[0].slice(1);
    const use = path.extname(abs).toLowerCase() === '.vue' ? maskVue(lines) : lines;
    cache.set(abs, { mtimeMs: st.mtimeMs, lines: use });
    return use;
  } catch {
    return null;
  }
}

// Vue 单文件组件：只保留 <script> 块里的内容，<template> / <style> 里的行换成空串（行号不变，raw 留着原文）。
// 否则 <style> 里的 `display: flex;` 会被对象属性规则当成常量定义——独立复验实测 47 个 .vue 里 41 个中招（805 行），
// 其中 19 处和脚本里的变量重名（IdCell.vue 的 `const display` 对 CSS 的 `display:`），造成假的「位置有歧义」。
function maskVue(lines) {
  const out = lines.slice();
  let inScript = false;
  for (let i = 0; i < lines.length; i++) {
    const ln = lines[i];
    if (!inScript) {
      // 标签不一定在行首（`</template><script setup>` 写在同一行）：从 <script 起才是脚本，同一行就闭合的也认
      const open = /<script\b[^>]*>/.exec(ln);
      if (!open) { out[i] = ''; continue; }
      const rest = ln.slice(open.index + open[0].length);
      const shut = /<\/script\s*>/.exec(rest);
      if (shut) { out[i] = rest.slice(0, shut.index); continue; }
      inScript = true;
      // 标签独占一行时原样保留（topIndents 要靠它认出 script 块）；标签前后的代码只留代码
      out[i] = open[0] + rest;
      continue;
    }
    const close = /<\/script\s*>/.exec(ln);
    if (!close) continue;
    out[i] = /^\s*$/.test(ln.slice(0, close.index)) ? ln : ln.slice(0, close.index);
    inScript = false;
  }
  out.raw = lines;
  return out;
}

function indentOf(line) {
  const m = /^[\s]*/.exec(line);
  return m ? m[0] : '';
}

// ---------------------------------------------------------------- 词法扫描

const REGEX_KEYWORDS = new Set(['return', 'typeof', 'case', 'in', 'of', 'new', 'delete', 'void', 'instanceof', 'do', 'else', 'yield', 'await']);

// 逐字符遍历源码，跳过字符串与注释。跨行状态只有三种：Python 三引号串、JS 模板串、JS 块注释。
// 单引号/双引号字符串不跨行（到行尾还没闭合就复位），所以正则里的引号之类的误判不会扩散到下一行。
//   onLineStart(i, inCode)  第 i 行开头是否在真实代码里；返回 false = 到此为止，不再往后扫
//   onChar(i, j, c, prev)   真实代码里的字符；prev = 同一行前一个非空白字符（'' = 行首）；返回 false = 到此为止
//   onLiteral(i, j)         一个字符串 / 正则字面量从这里开始（给「代码骨架」放占位符用）
// 调用方找到想要的答案后必须用返回 false 提前退出：不退出的话每个定义都会把文件剩下的部分（最多 4000 行）
// 逐字符再扫一遍——实测 2755 行 / 548 个定义的测试文件冷扫描要 1 秒多，/status 在这段时间里没有响应。
function walkSource(lines, py, onLineStart, onChar, onLiteral) {
  let quote = null;  // ' " ` ''' """
  let block = false; // JS /* */
  for (let i = 0; i < lines.length; i++) {
    const ln = lines[i];
    if (onLineStart && onLineStart(i, !quote && !block) === false) return;
    let prev = '';
    let word = '';
    for (let j = 0; j < ln.length; j++) {
      const c = ln[j];
      const nx = ln[j + 1];
      if (block) {
        if (c === '*' && nx === '/') { block = false; j++; }
        continue;
      }
      if (quote) {
        if (c === '\\' && quote.length === 1) { j++; continue; }
        if (py ? ln.startsWith(quote, j) : c === quote) { j += quote.length - 1; quote = null; }
        continue;
      }
      if (py) {
        if (c === '#') break;
        if (ln.startsWith('"""', j) || ln.startsWith("'''", j)) { quote = ln.substr(j, 3); j += 2; if (onLiteral) onLiteral(i, j); continue; }
        if (c === '"' || c === "'") { quote = c; if (onLiteral) onLiteral(i, j); continue; }
      } else {
        if (c === '/' && nx === '/') break;
        if (c === '/' && nx === '*') { block = true; j++; continue; }
        if (c === '"' || c === "'" || c === '`') { quote = c; if (onLiteral) onLiteral(i, j); continue; }
        // 正则字面量：/["']/ 、/[{}]/ 里的引号和括号不是代码
        if (c === '/' && nx && !'/=*'.includes(nx)
          && (prev === '' || '(,=:[!&|?{;+-*%<>~^'.includes(prev) || REGEX_KEYWORDS.has(word))) {
          if (onLiteral) onLiteral(i, j);
          let k = j + 1;
          let inClass = false;
          for (; k < ln.length; k++) {
            const r = ln[k];
            if (r === '\\') { k++; continue; }
            if (r === '[') inClass = true;
            else if (r === ']') inClass = false;
            else if (r === '/' && !inClass) break;
          }
          j = k;
          word = '';
          continue;
        }
      }
      if (onChar) { if (onChar(i, j, c, prev) === false) return; }
      word = /[A-Za-z0-9_$]/.test(c) ? word + c : '';
      if (!/\s/.test(c)) prev = c;
    }
    if (quote && quote.length === 1 && quote !== '`') quote = null;
  }
}

// 「代码骨架」：字符串 / 正则字面量换成占位符 0，注释去掉。用来判断行尾是不是「未完待续」。
// 不能直接把字面量丢掉：`x = "abc"` 会变成 `x =`，看起来像续行。
const SKELETONS = new Map(); // 行文本 -> 骨架（同样的文本在哪个文件里骨架都一样）

function skeleton(ln, py) {
  const key = (py ? 'p|' : 'j|') + ln;
  let s = SKELETONS.get(key);
  if (s === undefined) {
    let out = '';
    walkSource([ln], py, null, (_i, _j, c) => { out += c; }, () => { out += '0'; });
    s = out.trim();
    if (SKELETONS.size > 30000) SKELETONS.clear();
    SKELETONS.set(key, s);
  }
  return s;
}

// 行尾是这些 → 语句没完，下一行还属于它（括号没闭合的情况由深度判断，不在这里）。
// $ 必须在分组外面：写成 `(=>|[…]$)` 的话 `=>` 这一支没有锚点，一行里只要出现 `=>` 就会被当成续行。
const CONTINUATOR = /(?:=>|[=,+\-*/%&|?:\\.])$/;
// 下一行以这些开头 → 它是上一行语句的一部分：链式调用（.then）、不带括号的多行三元（? a : b）。
// 括号里的 `?` `:`（对象字面量、可选参数）本来就由深度判断；这里管的是深度为 0 时另起一行的 `?` / `:`。
// 实测 3459 条声明里有 21 条无括号多行三元被提前截断（`const x = cond` 后面的 `? a` `: b` 没算进去）。
const NEXT_LINE_CONTINUES = /^(?:[?:.]|&&|\|\||[+\-*/%])/;
// 行尾是这些关键字 → 语句没完（`const a = await` / `= typeof` / `= new`）：JavaScript 在这些位置不会自动补分号
const TAIL_KEYWORDS = /\b(?:typeof|new|in|of|instanceof|delete|void|await)$/;

// 一条语句（定义）在源码里占到的最后一行（0 基）。
// 从定义行往下看，**上一行结束时还没完**，这一行才属于同一条语句：
//   括号深度 > 0、还停在跨行的字符串 / 块注释里、行尾是续行符（= , + && => …）、
//   或者这一行以 `.` / `?` / `:` 开头（链式调用、多行三元）。
// 否则语句在上一行就结束了。纯注释行 / 块注释内部的行没有代码，不作数：
// 链式调用中间夹一行注释（`.filter(...)` 和 `.sort(...)` 之间一行 `// 说明`）不能把语句截断。
// 每一行的「代码文本」在连续遍历里顺手收齐（字符串 / 正则换成占位符 0、注释去掉）——
// 块注释内部的行单独拿出来看像是代码，只有连续遍历才知道它整行都在注释里。
// 旧版是「往后找到下一次括号干净闭合为止」：`const isNull = (data) => data == null;` 在 `(data)` 处深度归零后
// 还会继续往后扫，把后面某个函数的闭合括号当成它的结束——实测报成 34-127（真相 34-34）。
function spanWithin(lines, from, to, py) {
  const seg = lines.slice(from, to);
  let depth = 0;
  let end = 0;
  let lastCode = ''; // 最近一行有代码、且已归属这条语句的代码文本
  let headCode = ''; // 这条语句第一行的代码文本
  let cur = '';      // 当前这一行的代码文本（收齐后才判断）
  let okCur = true;  // 当前这一行开头是否在真实代码里
  let depthCur = 0;  // 当前这一行开头的括号深度
  let at = 0;
  let stopped = false;
  // 第 i 行的代码文本已收齐（在 cur 里）：判断它属不属于这条语句
  const settle = (i) => {
    if (stopped) return;
    const text = cur.trim();
    if (!text) return; // 空行、纯注释行、块注释内部：没有代码，不作数
    if (i > 0) {
      // 行尾的 `,` `;` 不算续行：`},` `],` `),` 是对象 / 方法 / 数组的收尾，下一个 `,` 属于外层；
      // 对象字面量里的属性行（`title: "x",`）、Python 的元组（`X = 1,`）也在这里结束。
      // 例外：JS 的多声明符（`const a = 1,` 后面还有 `b = 2`）——只有声明语句自己第一行是 const/let/var 时才算
      const bare = lastCode.replace(/[,;]+$/, '');
      const moreDeclarators = !py && i > 0 && /^(?:export\s+)?(?:const|let|var)\b/.test(headCode) && /,$/.test(lastCode);
      const cont = depthCur > 0 || !okCur || NEXT_LINE_CONTINUES.test(text) || TAIL_KEYWORDS.test(bare)
        || moreDeclarators || CONTINUATOR.test(bare);
      if (!cont) { stopped = true; return; } // 语句在上一行就结束了
    }
    if (i === 0) headCode = text;
    end = i;
    lastCode = text;
  };
  walkSource(seg, py, (i, ok) => {
    settle(at); // 上一行
    if (stopped) return false;
    cur = '';
    okCur = ok;
    depthCur = depth;
    at = i;
  }, (_i, _j, c) => {
    cur += c;
    if (c === '(' || c === '[' || c === '{') depth++;
    else if (c === ')' || c === ']' || c === '}') depth--;
  }, () => { cur += '0'; });
  settle(at); // 最后一行
  return { end, stopped };
}

// stopped=false 表示语句可能还会往下延伸（看到了窗口末尾都还没结束，中间夹着空行 / 注释行）
function statementSpan(lines, idx, py, maxLines = 4000) {
  const hardEnd = Math.min(lines.length, idx + maxLines);
  // 先只看 200 行：绝大多数语句只有几行；语句真的延伸到窗口外才放大窗口（不用每个定义都切 4000 行）
  for (let win = 200; ; win *= 4) {
    const segEnd = Math.min(hardEnd, idx + win);
    const r = spanWithin(lines, idx, segEnd, py);
    if (r.stopped || segEnd >= hardEnd) return idx + r.end;
  }
}

// 从 start 行起，括号第一次配平闭合之后、同一行的剩余文本（看它后面是 `{` 还是 `=>`）。没有闭合返回 null。
function firstCloseTail(lines, idx, py, maxLines = 200) {
  const seg = lines.slice(idx, Math.min(lines.length, idx + maxLines));
  let depth = 0;
  let started = false;
  let tail = null;
  walkSource(seg, py, null, (i, j, c) => {
    if (tail !== null) return;
    if (c === '(' || c === '[' || c === '{') {
      depth++;
      started = true;
    } else if (c === ')' || c === ']' || c === '}') {
      depth--;
      if (started && depth <= 0) tail = seg[i].slice(j + 1);
    }
  });
  return tail;
}

// Python def / class 的结束行（0 基）：跳过多行签名后按缩进找。
// inCode：每一行开头是否在真实代码里——函数体里多行字符串内部的顶格行（SQL、HTML）不是「缩进回到 0」。
// 旧版只看缩进：`sql = """` 里的顶格 `SELECT *` 被当成函数结束，函数被截到第 2 行。
function pyDefEnd(lines, idx, inCode) {
  const base = indentOf(lines[idx]).length;
  const sigEnd = pySignatureEnd(lines, idx);
  let end = idx;
  for (let i = sigEnd + 1; i < lines.length; i++) {
    const t = lines[i].trim();
    if (!t) continue;
    if (inCode && inCode[i] === false) { end = i; continue; } // 多行字符串内部：属于函数体
    // 注释行既不属于函数、也不打断缩进块：函数尾部的缩进注释不算在范围内，
    // 与 Python 官方 ast / tree-sitter 的 end_lineno 一致（可以用 ast 逐个 def 做基准测试，见 test/e2e/ast-bench）
    if (t.startsWith('#')) continue;
    if (indentOf(lines[i]).length <= base) break;
    end = i;
  }
  // 签名末行自己带着函数体（`def f(\n    x,\n) -> None: ...`）：至少算到签名末行
  return Math.max(end, sigEnd);
}

// Python 多行签名的最后一行：从 def 行开始做括号配对，深度归零的那一行就是签名末尾
// （`def f(` 单行签名时就是 def 行本身）。不跳过它的话，`):` 这一行缩进为 0，
// 会被「按缩进判断块结束」误认为函数已经结束——实测把几百行的函数算成了 6 行。
function pySignatureEnd(lines, start) {
  let depth = 0;
  let quote = null;
  let end = start;
  for (let i = start; i < Math.min(lines.length, start + 80); i++) {
    const ln = lines[i];
    for (let j = 0; j < ln.length; j++) {
      const c = ln[j];
      if (quote) {
        if (c === '\\') { j++; continue; }
        if (c === quote) quote = null;
        continue;
      }
      if (c === '#') break;
      if (c === '"' || c === "'") { quote = c; continue; }
      if (c === '(' || c === '[' || c === '{') depth++;
      else if (c === ')' || c === ']' || c === '}') depth--;
    }
    end = i;
    if (depth <= 0) break;
  }
  return end;
}

// 把紧贴在定义上方的装饰器并入定义范围（装饰器行本身也是这个定义的一部分）。
// 装饰器的参数可能跨多行（最后一行可以只有一个 `)`），所以从 def 往上要按括号深度走：
// 深度 > 0 说明还在某个装饰器的参数列表里。
function startWithDecorators(lines, idx) {
  const base = indentOf(lines[idx]).length;
  let s = idx;
  let depth = 0;
  for (let i = idx - 1; i >= 0; i--) {
    const ln = lines[i];
    if (!ln.trim()) break;
    for (let j = ln.length - 1; j >= 0; j--) {
      const c = ln[j];
      if (c === ')') depth++;
      else if (c === '(') depth--;
    }
    if (depth > 0) continue; // 还在装饰器参数里
    if (indentOf(ln).length === base && ln.trim().startsWith('@')) {
      s = i; // 这一行是装饰器；继续往上看还有没有
      continue;
    }
    break;
  }
  return s;
}

// ---------------------------------------------------------------- 定义识别

const JS_KEYWORDS = new Set(['if', 'for', 'while', 'switch', 'catch', 'function', 'return', 'else', 'do', 'try', 'typeof', 'await', 'new',
  'export', 'default', 'case', 'yield', 'throw', 'delete', 'void', 'in', 'instanceof', 'this', 'super', 'class', 'const', 'let',
  'var', 'extends', 'static', 'break', 'continue']);
const JS_MODS = '(?:(?:public|private|protected|static|readonly|abstract|override|get|set|async|\\*)\\s+)*';
const NOT_VALUE_NAMES = new Set(['module', 'exports', 'window', 'globalThis', 'this']);

// 每条规则：tag（形式分类）、kind（给调用方看的类型）、value（true = 常量/赋值，不是「包含代码的定义」）。
// open：签名以 ( 结尾、要跨行——需确认闭合后跟着 {（方法）还是 =>（箭头函数），否则那是一次函数调用。
// kw：名字不能是关键字。params：存放参数文本的捕获组（参数里出现引号/=>/function 说明这是调用而不是定义）。
// anyIndent：value 规则专用——任何缩进都算（默认只认顶层或类体）。
const PY_RULES = [
  { tag: 'def', kind: 'def', re: /^(\s*)(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\(/ },
  { tag: 'class', kind: 'class', re: /^(\s*)class\s+([A-Za-z_]\w*)/ },
  // 带类型注解的赋值（x: list[str] = []）：任何缩进都算——函数里的局部常量也要能按名字定位
  { tag: 'assign', kind: 'const', value: true, anyIndent: true, re: /^(\s*)([A-Za-z_]\w*)\s*:\s*[^=]+?=(?!=)/ },
  // 只有注解、没有默认值的类字段 / 模块变量（patch_sha256: str）：只认顶层或类体
  { tag: 'assign', kind: 'const', value: true, re: /^(\s*)([A-Za-z_]\w*)\s*:\s*[A-Za-z_"'\[].*$/ },
  // 裸赋值（x = …）：只认顶层或类体
  { tag: 'assign', kind: 'const', value: true, re: /^(\s*)([A-Za-z_]\w*)\s*=(?!=)/ },
];
const JS_RULES = [
  { tag: 'function', kind: 'function', re: /^(\s*)(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)\s*\(/ },
  { tag: 'class', kind: 'class', re: /^(\s*)(?:export\s+)?(?:default\s+)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)/ },
  { tag: 'method', kind: 'method', kw: true, params: 2, re: new RegExp('^(\\s*)' + JS_MODS + '(constructor|[A-Za-z_$][\\w$]*)\\s*(?:<[^>]*>)?\\s*\\(([^)]*)\\)\\s*(?::\\s*[^{;=]+)?\\{\\s*$') },
  { tag: 'method', kind: 'method', kw: true, open: 'brace', re: new RegExp('^(\\s*)' + JS_MODS + '(constructor|[A-Za-z_$][\\w$]*)\\s*(?:<[^>]*>)?\\s*\\(\\s*$') },
  { tag: 'function', kind: 'function', re: /^(\s*)(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:async\s*)?(?:function\b|\([^)]*\)\s*(?::[^=]*)?=>|[A-Za-z_$][\w$]*\s*=>)/ },
  { tag: 'function', kind: 'function', open: 'arrow', re: /^(\s*)(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:async\s*)?\(\s*$/ },
  { tag: 'prop', kind: 'method', re: /^\s*(?:\[([^\]]+)\]|([A-Za-z_$][\w$]*))\s*:\s*(?:async\s*)?(?:function\b|\([^)]*\)\s*=>|[A-Za-z_$][\w$]*\s*=>)/, names: [1, 2] },
  { tag: 'method', kind: 'method', re: /^(\s*)([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:async\s*)?\([^)]*\)\s*(?::[^=]*)?=>/ },
  // const/let/var 声明：任何缩进都算（函数里、describe 回调里声明的常量也要能按名字定位到）。
  // 它们是 value，不参与「这一行在哪个函数里」的包含判断，所以放开缩进没有副作用。
  { tag: 'const', kind: 'const', value: true, anyIndent: true, re: new RegExp('^(\\s*)' + JS_MODS + '(?:export\\s+)?(?:const|let|var)\\s+([A-Za-z_$][\\w$]*)\\s*(?::[^=]+)?=') },
  // 对象字面量里的普通属性（{ title: "标题", size: 3 }）：GitNexus 把它们标成 Property。只用于按名字定位。
  { tag: 'prop', kind: 'const', value: true, anyIndent: true, kw: true, re: /^(\s*)([A-Za-z_$][\w$]*)\s*:\s*[^:=]+$/ },
  { tag: 'assign', kind: 'const', value: true, re: new RegExp('^(\\s*)' + JS_MODS + '([A-Za-z_$][\\w$]*)\\s*(?::[^=]+)?=(?!=)') },
];

// GitNexus 的符号类型 → 优先匹配的定义形式。
// Variable/Const/Property 只认常量/赋值形式：变量和某个 def 同名时，不能被「修正」到 def 那一行。
// Method 要带上 def：Python 的方法在源码里就是 `def`，没有 method/function 这种形式。
const KIND_TAGS = {
  Function: ['def', 'function'],
  Method: ['method', 'function', 'def'],
  Class: ['class'],
  Interface: ['class'], Struct: ['class'], Enum: ['class'], Trait: ['class'], Impl: ['class'],
  Variable: ['const', 'assign'],
  Const: ['const', 'assign'],
  Property: ['prop', 'const', 'assign', 'def'],
};
const DEFAULT_TAGS = ['def', 'function', 'class', 'method', 'prop', 'const', 'assign'];
const VALUE_KINDS = new Set(['Variable', 'Const', 'Property']);

function kindTags(kind) {
  return KIND_TAGS[String(kind || '').trim()] || DEFAULT_TAGS;
}

// 某个定义的结束行（1 基）。
//   Python def/class：跳过多行签名后按缩进找；JS 的各种定义和各种常量：看语句在哪里结束。
function endLineOf(ctx, d) {
  const { lines, py, inCode } = ctx;
  const idx = d.line - 1;
  if (py && !d.value) return pyDefEnd(lines, idx, inCode) + 1;
  return statementSpan(lines, idx, py) + 1;
}

// 哪些缩进算「顶层」。Vue 单文件组件的 `<script>` 块整体缩进了 2 格，块内顶层常量的缩进不是 0。
function topIndents(lines, ext) {
  const tops = new Set([0]);
  if (ext !== '.vue') return tops;
  let inScript = false;
  let min = Infinity;
  for (const ln of lines.raw || lines) { // .vue 的行已把 script 之外的内容抹掉，认 <script> 标签要用原文
    if (!inScript) {
      if (/^\s*<script\b[^>]*>\s*$/.test(ln)) { inScript = true; min = Infinity; }
      continue;
    }
    if (/^\s*<\/script>\s*$/.test(ln)) {
      if (min !== Infinity && min > 0) tops.add(min);
      inScript = false;
      continue;
    }
    if (ln.trim()) min = Math.min(min, indentOf(ln).length);
  }
  return tops;
}

// 扫描一个文件里的全部「命名定义」。返回 { all, defs }；文件读不了返回 null。
//   defs：包含代码的定义（函数/方法/类）——给 /runtime、/impact 当「范围」用
//   all ：defs + 各种常量与赋值（value=true）——只用于按名字定位
// 每项 { name, line, endLine, indent, kind, tag, rangeStart, value?, decoratorLine? }
//   line       = def / function / class 那一行（与 GitNexus、/context 一致）
//   rangeStart = 含上方装饰器的范围起点（装饰器行上的变更也属于这个定义）
function scanAll(worktree, filePath) {
  const lines = readLines(worktree, filePath);
  if (!lines) return null;
  const hit = DEF_CACHE.get(lines);
  if (hit) return hit;
  const ext = path.extname(String(filePath || '')).toLowerCase();
  const py = ext === '.py';
  const rules = py ? PY_RULES : JS_RULES;
  const tops = topIndents(lines, ext);

  // 先标出每一行开头是否在真实代码里：docstring、块注释里的示例代码不是真实定义
  const inCode = new Array(lines.length).fill(true);
  walkSource(lines, py, (i, ok) => { inCode[i] = ok; });
  const ctx = { lines, py, inCode };

  const all = [];
  for (let i = 0; i < lines.length; i++) {
    if (!inCode[i]) continue;
    const ln = lines[i];
    for (const rule of rules) {
      const m = rule.re.exec(ln);
      if (!m) continue;
      const name = rule.names ? (m[rule.names[0]] || m[rule.names[1]]) : m[2];
      if (!name || !/^[A-Za-z_$][\w$]*$/.test(name)) break;
      if (rule.kw && JS_KEYWORDS.has(name)) break;
      if (rule.params && /['"`]|=>|\bfunction\b/.test(m[rule.params])) break; // 带字符串/回调参数的调用，不是方法签名
      const line = i + 1;
      if (rule.open) {
        // 跨行签名：确认括号闭合之后是 { 或 =>，否则这是一次跨行的函数调用
        const tail = firstCloseTail(lines, i, py);
        if (tail == null) break;
        if (rule.open === 'brace' ? !/^\s*(?::\s*[^{;]*)?\{\s*$/.test(tail) : !/^\s*=>/.test(tail)) break;
      }
      const indent = indentOf(ln).length;
      if (rule.value) {
        // 默认只认顶层，或「直接位于类体里」（最内层的包含定义是个类）：
        // 函数内部的局部变量赋值不是「定义」——否则一个文件能扫出上千个「定义」。
        if (NOT_VALUE_NAMES.has(name)) break;
        if (!rule.anyIndent && !tops.has(indent)) {
          let encl = null;
          for (const d of all) {
            if (!d.value && d.rangeStart <= line && line <= d.endLine && d.indent < indent && (!encl || d.indent > encl.indent)) encl = d;
          }
          if (!encl || encl.kind !== 'class') break;
        }
      }
      const d = { name, line, endLine: line, indent, kind: rule.kind, tag: rule.tag, rangeStart: line };
      if (rule.value) d.value = true; // 要先标上：endLineOf 靠它区分 def/class（按缩进）和常量（按语句在哪里结束）
      d.endLine = endLineOf(ctx, d);
      all.push(d);
      break;
    }
  }
  if (py) {
    // Python：把紧贴上方的装饰器并入定义范围（装饰器行上的变更也属于这个函数/类）
    for (const d of all) {
      if (d.value) continue;
      const ds = startWithDecorators(lines, d.line - 1);
      if (ds !== d.line - 1) { d.rangeStart = ds + 1; d.decoratorLine = ds + 1; }
    }
  }
  const result = { all, defs: all.filter((d) => !d.value) };
  if (DEF_CACHE.size > MAX_CACHE) DEF_CACHE.clear();
  DEF_CACHE.set(lines, result);
  return result;
}

const SOURCE_EXTS = new Set(['.py', '.js', '.ts', '.jsx', '.tsx', '.vue', '.mjs', '.cjs']);

function isSourceFile(filePath) {
  return SOURCE_EXTS.has(path.extname(String(filePath || '')).toLowerCase());
}

// 扫描一个源码文件里的全部「包含代码的定义」（函数/方法/类），按行排序。
function scanDefs(worktree, filePath) {
  const r = scanAll(worktree, filePath);
  return r ? r.defs : null;
}

// 某一行落在哪个定义里：取包含它的「最内层」定义；没有定义包含时返回 null（调用方按模块级代码处理）。
// （旧版会取上方最近的定义并标 approx——那等于把模块级常量/列表的变更硬算给上一个函数，容易误导。）
function encloseLine(defs, line) {
  let best = null;
  for (const d of defs || []) {
    if (d.rangeStart <= line && line <= d.endLine) {
      if (!best || d.line > best.line || (d.line === best.line && d.indent > best.indent)) best = d;
    }
  }
  return best ? { def: best } : null;
}

// ---------------------------------------------------------------- 按名字定位

// 在文件里找名为 name 的定义，并判断「报告行」是否就是它。
//   verified ：报告行正好是某个形式对得上的同名定义的定义行（或它的装饰器行）→ 行号可信
//   corrected：不是 → 按符号类型挑一种定义形式，取离报告行最近的那一个
//   unverified：文件读不了 / 没有这个名字 / 变量类型找不到常量形式（例如变量与 def 同名）
function locateSymbol(worktree, filePath, name, reportedLine, kind) {
  const sc = scanAll(worktree, filePath);
  if (!sc) return { status: 'unverified', reason: 'unreadable' };
  const mine = sc.all.filter((d) => d.name === name);
  if (!mine.length) return { status: 'unverified', reason: 'not-found' };
  const k = String(kind || '').trim();
  const tags = kindTags(k);
  const onLine = (d) => d.line === reportedLine || (d.rangeStart < d.line && d.rangeStart <= reportedLine && reportedLine < d.line);
  if (Number.isInteger(reportedLine)) {
    // 形式也要对得上：变量 `cache` 的索引行恰好落在同名 def 上，不能因此被判成「行号可信」
    const hit = mine.find((d) => tags.includes(d.tag) && onLine(d));
    if (hit) return { status: 'verified', def: hit };
  }
  let pool = [];
  for (const tag of tags) {
    pool = mine.filter((d) => d.tag === tag);
    if (pool.length) break;
  }
  const byForm = pool.length > 0;
  if (!byForm) {
    // Variable/Const/Property 找不到常量 / 赋值形式：不认同名的 def（否则变量会被「修正」到函数那一行）。
    // Function/Method/Class 找不到对应形式：退到任何同名定义——GitNexus 把 `computed(() => …)` / `ref(…)`
    // 这类常量也标成 Function，实测 232 个里 225 个的行号因此没被修正。
    if (VALUE_KINDS.has(k)) return { status: 'unverified', reason: 'kind-mismatch' };
    pool = mine;
  }
  let best = pool[0];
  if (Number.isInteger(reportedLine)) {
    for (const d of pool) if (Math.abs(d.line - reportedLine) < Math.abs(best.line - reportedLine)) best = d;
  }
  return { status: 'corrected', def: best, ambiguous: pool.length > 1, byForm };
}

// 核对并修正一组符号的行号（原地修改）。返回修正条数。
//   - 报告行正好是某个形式对得上的定义行 → 起始行可信（lineVerified）
//   - 不是 → 改成离报告行最近的同类定义行；文件里同名定义不止一处时标 lineAmbiguous
//   - 文件里找不到该名字的定义（或变量类型找不到常量形式）→ 不动，标 lineUnverified
//   - 结束行一律用扫描结果：起始行对得上时，索引里的结束行也可能已经过期（函数体变长了）
//   - 超过 limit 的条目不核对，同样标 lineUnverified（不能让未核对的行号看起来和核对过的一样）
function verifySymbolLines(worktree, items, limit = 200) {
  let corrected = 0;
  let n = 0;
  for (const it of items || []) {
    if (!it || !it.filePath || !it.name) continue;
    n++;
    if (n > limit) { it.lineUnverified = true; continue; }
    // GitNexus 的普通符号用 startLine，歧义候选（candidates[]）用的是 line
    const reported = Number.isInteger(it.startLine) ? it.startLine : it.line;
    const r = locateSymbol(worktree, it.filePath, it.name, reported, it.type || it.kind);
    if (r.status === 'unverified') { it.lineUnverified = true; continue; }
    // 「修正过」只指行号真的变了。GitNexus 把 computed/ref 常量标成 Function，按类型找不到函数形式时退到同名的常量定义——
    // 行号本来就是对的（独立复验实测 252 个里 201 个如此），这不算修正：标 lineVerified + lineFormFallback。
    if (r.status === 'verified' || reported === r.def.line) {
      it.lineVerified = true;
    } else {
      corrected++;
      it.lineCorrected = true;
      if (r.ambiguous) it.lineAmbiguous = true;
    }
    // 没找到函数形式、退到了同名的常量定义：如实标出
    if (r.status !== 'verified' && !r.byForm) it.lineFormFallback = true;
    if (r.def.decoratorLine) it.decoratorLine = r.def.decoratorLine;
    if (reported !== r.def.line || !Number.isInteger(it.startLine)) it.startLine = r.def.line;
    if ('line' in it) it.line = r.def.line;
    it.endLine = r.def.endLine;
    if (!it.type && !it.kind) it.scannedKind = r.def.kind; // CLI 没给类型时，用扫描认出的形式
  }
  return corrected;
}

// 单个符号：返回真实定义位置 { line, endLine, candidates, ambiguous }，找不到返回 null。
// 给了 nearLine 且文件里同名定义不止一处时，取离 nearLine 最近的那个（multiple 候选时标 ambiguous）。
// 调用目标一定是可调用的：优先函数/方法/类，只有同名常量时才退而用它。
function defLocation(worktree, filePath, name, nearLine, kind) {
  const sc = scanAll(worktree, filePath);
  if (!sc) return null;
  const mine = sc.all.filter((d) => d.name === name);
  if (!mine.length) return null;
  let pool = kind ? [] : mine.filter((d) => !d.value);
  if (kind) {
    for (const tag of kindTags(kind)) {
      pool = mine.filter((d) => d.tag === tag);
      if (pool.length) break;
    }
    if (!pool.length) return null;
  }
  if (!pool.length) pool = mine;
  let idx = pool[0];
  if (Number.isInteger(nearLine) && pool.length > 1) {
    for (const d of pool) {
      if (Math.abs(d.line - nearLine) < Math.abs(idx.line - nearLine)) idx = d;
    }
  }
  return { line: idx.line, endLine: idx.endLine, candidates: pool.map((d) => d.line), ambiguous: pool.length > 1 };
}

// 给 context 结果里的调用方 / 被调方补真实行号（CALLS 边本身不带行号）。
// 同一文件里同名定义不止一处时（多个类都有 run/execute），用报告行/离报告行最近的那一个，
// 无法判断时标 lineAmbiguous，让调用方知道这个位置需要人工确认。
function fillCallLines(worktree, ctx) {
  if (!ctx || !worktree) return ctx;
  for (const dir of ['incoming', 'outgoing']) {
    const calls = (ctx[dir] && ctx[dir].calls) || [];
    for (const c of calls) {
      if (!c || !c.filePath || !c.name) continue;
      const loc = defLocation(worktree, c.filePath, c.name, c.line, c.type || c.kind);
      if (!loc) continue;
      if (c.line == null) c.line = loc.line;
      if (c.endLine == null) c.endLine = loc.endLine;
      if (loc.candidates.length > 1) c.lineAmbiguous = true;
    }
  }
  return ctx;
}

module.exports = {
  scanAll, scanDefs, encloseLine, locateSymbol, verifySymbolLines, defLocation, fillCallLines, readLines,
  isSourceFile, walkSource, statementSpan, pyDefEnd, skeleton, kindTags,
};
