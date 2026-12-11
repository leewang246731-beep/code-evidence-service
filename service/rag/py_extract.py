#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Python 源码中文抽取（精确版）。返回 [(text, line, kind)]，按行号排序。

kind ∈ {'comment', 'docstring'}；每块的 line 是**这一块自己的起始行**。

- 注释：用 tokenize 的 COMMENT token——任何缩进层级都认，字符串里的 # 不会被误判。
- docstring：用 ast 取「模块 / 类 / 函数体的首语句字符串」，这才是 docstring 的定义。
  不能靠 tokenize 的「行首字符串」判断：括号内的换行发的是 NL 而不是 NEWLINE，
  多行列表/字典里的字符串元素会被误当成 docstring（实测把测试数据列表里的元素抽了进去）。
  docstring 的文本直接取源码里它占用的那几行（lineno..end_lineno），和源码行一一对应——
  按「解析后的字符串值」数行的话，值里有反斜杠续行时行数比源码少，后面的行号会整体错位。
- 分隔线（# ----------）直接丢掉；两段注释中间隔着代码时不并成一块。
"""
import ast
import io
import re
import tokenize

CHINESE_RE = re.compile(r"[\u4e00-\u9fff]")
MAX_CHARS = 400
MAX_GAP_LINES = 2          # 两段注释之间最多隔几个空行还能并成一块；中间隔着代码不行
_BREAK_CHARS = "。！？；，、,;)"
# 分隔线：只有符号、没有内容（「# ----------」「* =====」「|---|---|」）
_SEP_LINE = re.compile(r"^[\s\-=_*#|~—─━•·+/]*$")
# 字符串的开头定界符（可带 r / b / u / f 前缀）
_QUOTE_OPEN = re.compile(r"[rRbBuUfF]{0,2}(?:\"\"\"|'''|\"|')")
# 任意一种结尾定界符（长的在前，保证「"""」不会被当成两个「"」）
_QUOTE_ANY = re.compile("'''|\"\"\"|'|\"")


def _has_chinese(s):
    return bool(CHINESE_RE.search(s))


def _cut_long(frag, max_len):
    """单行超长：优先在靠近 max_len 的标点处切，找不到就硬切。"""
    pieces = []
    while len(frag) > max_len:
        window = frag[max_len - 80:max_len]
        pos = max(window.rfind(c) for c in _BREAK_CHARS)
        at = (max_len - 80 + pos + 1) if pos >= 0 else max_len
        pieces.append(frag[:at])
        frag = frag[at:]
    pieces.append(frag)
    return pieces


def spans_from_lines(numbered, kind, max_len=MAX_CHARS, blocked=None):
    """把 [(line_no, text_fragment), ...] 合并成不超过 max_len 的块，每块记录自己的起始行。

    - 相邻行合并成一块（只要总长不超过 max_len）；
    - 行号跳跃超过 MAX_GAP_LINES、或中间隔着代码（blocked(prev_line, cur_line) 返回 True）先断块：
      不同位置的注释/文档不能并成一块；
    - 分隔线直接丢掉：它们没有内容，却常常排在注释块的开头（检索结果的第一行是一串横线）；
    - 超长段落被切成多块时，第 2 块起指向它真正开始的那一行。

    blocked 是可选回调：给定前后两个行号，返回这两行之间是否隔着不能合并的东西。
    """
    out, cur, cur_start, last_no = [], [], None, None

    def flush():
        nonlocal cur, cur_start
        if cur:
            text = " ".join(cur)
            if _has_chinese(text):
                out.append((text, cur_start, kind))
        cur, cur_start = [], None

    for line_no, frag in numbered:
        frag = (frag or "").strip()
        if not frag or _SEP_LINE.match(frag):
            continue
        # 中间隔的行数（不含两端）超过 MAX_GAP_LINES 才断块：被丢掉的空行、分隔线都算「隔着」
        if cur and last_no is not None and (line_no - last_no - 1 > MAX_GAP_LINES or (blocked and blocked(last_no, line_no))):
            flush()
        last_no = line_no
        for piece in (_cut_long(frag, max_len) if len(frag) > max_len else [frag]):
            if cur and len(" ".join(cur)) + 1 + len(piece) > max_len:
                flush()
            if cur_start is None:
                cur_start = line_no
            cur.append(piece)
    flush()
    return out


def _read_source(filepath):
    with open(filepath, "rb") as f:
        return f.read()


def _docstring_nodes(text):
    """用 ast 找出全部 docstring 节点（模块 / 类 / 函数体的首语句字符串）。语法错误时返回 []。"""
    try:
        tree = ast.parse(text)
    except Exception:
        return []
    nodes = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", None)
            if (body and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str)):
                nodes.append(body[0])
    return nodes


def _docstring_source(expr, lines):
    """docstring 在源码里占用的各行（去掉首尾的定界符）。
    返回 ([(line_no, text_line), ...], 字符串是否从行首开始)。"""
    seg = [ln.rstrip("\r") for ln in lines[expr.lineno - 1:expr.end_lineno]]
    if not seg:
        return [], False
    first = seg[0]
    col = getattr(expr.value, "col_offset", None)
    m = None
    # col_offset 是 UTF-8 字节偏移，只有它前面全是 ASCII 时才正好是字符下标；否则退回「找第一个定界符」
    if isinstance(col, int) and 0 <= col < len(first) and first[:col].isascii():
        m = _QUOTE_OPEN.match(first, col)
    if m is None:
        m = _QUOTE_OPEN.search(first)
    if m is None:
        return [], False
    pure = first[:m.start()].strip() == ""
    seg[0] = first[m.end():]
    seg[-1] = _QUOTE_ANY.split(seg[-1], maxsplit=1)[0]
    return [(expr.lineno + k, part) for k, part in enumerate(seg)], pure


def extract_python_spans(filepath):
    """返回 [(text, line, kind)]。注释来自 tokenize，docstring 来自 ast；两者都失败则退回注释正则。"""
    try:
        raw = _read_source(filepath)
    except Exception:
        return []
    try:
        encoding, _ = tokenize.detect_encoding(io.BytesIO(raw).readline)
    except Exception:
        encoding = "utf-8"
    text = raw.decode(encoding, "replace")
    src_lines = [ln.rstrip("\r") for ln in text.split("\n")]

    comments, out = [], []
    comment_lines = set()
    try:
        toks = list(tokenize.tokenize(io.BytesIO(raw).readline))
        for tok in toks:
            if tok.type == tokenize.COMMENT:
                # 去掉 # 与 docstring 风格的冒号（"#: xxx" / "#!xxx"）
                body = re.sub(r"^#!?\s*:?\s*", "", tok.string).strip()
                # shebang / 编码声明（# -*- coding: utf-8 -*-）不是给人看的注释，不并入第一个注释块
                if re.match(r"^!|-\*-|coding[:=]", body):
                    continue
                comments.append((tok.start[0], body))
                comment_lines.add(tok.start[0])
    except Exception:
        comments = []
        try:
            for i, ln in enumerate(src_lines, 1):
                m = re.match(r"\s*#\s*(.*)$", ln)
                if m:
                    comments.append((i, m.group(1)))
                    comment_lines.add(i)
        except Exception:
            pass

    # docstring：文本取自源码行，行号与源码一一对应
    string_lines = set()   # 被多行 docstring 占掉的行（这些行不是代码）
    for expr in _docstring_nodes(text):
        group, pure = _docstring_source(expr, src_lines)
        if not group:
            continue
        out.extend(spans_from_lines(group, "docstring"))
        if len(group) > 1:
            string_lines.update(range(expr.lineno + (0 if pure else 1), expr.end_lineno + 1))

    # 两段注释之间隔着的「代码行」：非空、不是注释行、也不是多行 docstring 的内部
    code_lines = {i for i, ln in enumerate(src_lines, 1) if ln.strip()} - comment_lines - string_lines
    out.extend(spans_from_lines(comments, "comment",
                                blocked=lambda a, b: any(ln in code_lines for ln in range(a + 1, b))))
    out.sort(key=lambda x: x[1])
    return out
