#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""GitNexus RAG 知识层服务（中文文档/注释检索）—— 本机服务，默认 127.0.0.1:9998，经 9999 代理对外。

职责：把已建索引的各 git 仓库里的「中文文档 / 注释 / docstring / PDF / DOCX」抽出来，分块、向量化
（GLM embedding-3，1024 维），写入本机 Chroma（每 repo 一个 collection）+ MySQL（元数据），
提供混合检索：jieba BM25 + 向量 + 精确子串；另提供 mode=exact 的逐字精确检索。

设计要点（对应一轮只读审查发现的问题）：
- 按 repo 严格隔离：独立 collection + 独立 BM25；检索必须带 repo。
- 文件清单取自 `git ls-files --cached --others --exclude-standard`：遵守 .gitignore，不把临时目录扫进来。
- git 一律加 `-c core.quotepath=false`、diff 加 `--no-renames`：中文路径、重命名都能正确进入增量。
- 摄取按 git 提交增量；旧基线不存在（force push/重建 worktree）时自动回退全量。
- 内存态（corpus / BM25）构建完再一次性发布，不存在「bm25 为空」的窗口。
- 摄取结果写入状态并经 /rag/state 暴露；失败不再静默。
- 全量模式按「当前扫描出的合法 id 集合」清理孤儿块（旧抽取规则留下的错误块、已删除/改名的文件）。

运行：D:\\chromadb_env\\Scripts\\python.exe rag_server.py
"""
import hashlib
import json
import logging
import math
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "rag_config.json")
STATE_PATH = os.path.join(HERE, "rag_state.json")
LOG_PATH = os.path.join(HERE, "rag-server.log")
sys.path.insert(0, HERE)

# Windows 控制台/重定向默认可能是 GBK：遇到表示不了的字符 print 会抛异常中断摄取，统一改成 UTF-8
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import chromadb  # noqa: E402
import jieba  # noqa: E402
import numpy  # noqa: E402
import pymysql  # noqa: E402
from rank_bm25 import BM25Okapi  # noqa: E402
from py_extract import extract_python_spans, spans_from_lines  # noqa: E402
import envfill  # noqa: E402

try:
    jieba.setLogLevel(logging.WARNING)
except Exception:
    pass

# 领域词典：业务生词（jieba 会拆成单字，或并进别的词——「续跑」被切成 续|跑 / 并进「会话续」）。
# 查词里出现这些词就一定是检索词（按子串命中语料），不依赖 jieba 也不依赖单字拼接。
# 词表是活的：随业务积累往 domain_words.txt 里加词、修正；一行一个词，# 开头是注释，重启 9998 生效。
# 注意：这里**不改 jieba 词典**（改了会让语料 BM25 的分词口径漂移、要重建 BM25）；只做查询侧的子串兜底。
DOMAIN_WORDS_FILE = os.path.join(HERE, "domain_words.txt")
DOMAIN_WORDS = set()
try:
    with open(DOMAIN_WORDS_FILE, encoding="utf-8") as _f:
        for _ln in _f:
            _w = _ln.split("#", 1)[0].strip()
            if _w:
                DOMAIN_WORDS.add(_w)
except FileNotFoundError:
    pass  # 没有词表也能跑，只是少了领域词的兜底

LOG = logging.getLogger("rag")
COLLECTION_PREFIX = "code_chunks__"
MAX_FILE_BYTES = 2 * 1024 * 1024
JIEBA_LOCK = threading.Lock()             # jieba 分词不是线程安全的
STATE_LOCK = threading.RLock()         # 保护 STATE 与状态文件（可重入：update_state 里还会调 load_state）
EMBED_SEMAPHORE = threading.Semaphore(2)  # 最多 2 个 repo 同时向量化，避免触发限流

TEXT_EXTS = {".md", ".txt", ".rst", ".markdown"}
DOC_EXTS = {".pdf", ".docx"}
JS_EXTS = {".js", ".ts", ".jsx", ".tsx", ".vue", ".mjs", ".cjs"}
ALL_EXTS = TEXT_EXTS | DOC_EXTS | JS_EXTS | {".py"}
SKIP_DIRS = {".git", "node_modules", "__pycache__", "venv", ".venv", "dist", "build", ".next", "chroma-data"}
CHINESE_RE = re.compile(r"[\u4e00-\u9fff]")

def _init_logging():
    global _setup_logging
    LOG.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    for handler in (logging.StreamHandler(sys.stdout), logging.FileHandler(LOG_PATH, encoding="utf-8")):
        handler.setFormatter(fmt)
        LOG.addHandler(handler)

    def _hook(exc_type, exc, tb):
        LOG.error("uncaught", exc_info=(exc_type, exc, tb))

    sys.excepthook = _hook
    threading.excepthook = lambda args: _hook(args.exc_type, args.exc_value, args.exc_traceback)


def _load_config():
    with open(CONFIG_PATH, encoding="utf-8-sig") as f:
        return json.load(f)


def _load_config_with_env():
    """读 rag_config.json 并展开 ${VAR} 占位符（环境变量注入）。
    配置里不再写明文的 key / 口令：真正的环境变量优先，没设置的从 secrets.env 补
    （和 9999 守护进程共用同一份，换 key 只改那一个文件）。占位符取不到值 → 启动失败，一次列出缺哪几个变量。"""
    raw = _load_config()
    envfill.load_secrets_file(envfill.secrets_path_for(CONFIG_PATH))
    cfg = envfill.expand_config(raw)
    emb = cfg.get("embedding")
    if not isinstance(emb, dict):
        raise ValueError("rag_config.json 缺少 embedding 配置段")
    dims = emb.get("dims")
    if isinstance(dims, bool) or not isinstance(dims, int):
        try:  # 占位符展开后一定是字符串："${GITNEXUS_EMBEDDING_DIMS}" → "1024"
            dims = int(str(dims).strip())
        except (TypeError, ValueError):
            raise ValueError("embedding.dims 必须是正整数（当前 %r）" % (dims,)) from None
    if dims < 1 or not re.fullmatch(r"\d+", str(emb.get("dims")).strip()):
        raise ValueError("embedding.dims 必须是纯数字的正整数（当前 %r；和 CLI 的校验一致）" % (emb.get("dims"),))
    emb["dims"] = dims
    if not str(emb.get("apiKey") or "").strip():
        raise ValueError("embedding.apiKey 是空的：配置里给了 ${…:-} 这种空默认值，或者环境变量 / secrets.env 里没有这一项")
    try:
        int(str((cfg.get("mysql") or {}).get("port", 3306)).strip())
    except (TypeError, ValueError):
        raise ValueError("mysql.port 必须是整数（当前 %r）" % ((cfg.get("mysql") or {}).get("port"),)) from None
    return cfg


try:
    CFG = _load_config_with_env()
except Exception as _e:  # noqa: BLE001 —— 配置错就不该带病启动；原因要进日志文件，不能只留在 stderr
    with open(LOG_PATH, "a", encoding="utf-8") as _f:
        _f.write("%s [ERROR] 配置加载失败：%s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), _e))
    raise


def has_chinese(s):
    return bool(CHINESE_RE.search(s))


# ---------------------------------------------------------------- git
def _resolve_git():
    candidates = [
        r"C:\Program Files\Git\cmd\git.exe",
        r"C:\Program Files\Git\bin\git.exe",
        r"C:\Program Files (x86)\Git\cmd\git.exe",
    ]
    for c in candidates:
        if os.path.isfile(c):
            return c
    return "git"


GIT = _resolve_git()


def run_git(worktree, args, timeout=120):
    """返回 (returncode, stdout, stderr)。core.quotepath=false 让中文路径原样输出。"""
    try:
        # git 子进程不需要任何密钥：不把 embedding key、数据库口令带进它的环境
        env = {k: v for k, v in os.environ.items() if k not in SECRET_KEYS}
        env.update({"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"})
        r = subprocess.run([GIT, "-c", "core.quotepath=false", "-C", worktree] + list(args),
                           capture_output=True, timeout=timeout, env=env)
        out = r.stdout.decode("utf-8", "replace").lstrip("\ufeff")
        err = r.stderr.decode("utf-8", "replace")
        return r.returncode, out, err
    except Exception as e:  # noqa: BLE001
        return -1, "", str(e)


def head_commit(worktree):
    code, out, _ = run_git(worktree, ["rev-parse", "--verify", "HEAD"])
    return out.strip() if code == 0 else None


def commit_exists(worktree, commit):
    code, _, _ = run_git(worktree, ["cat-file", "-e", commit + "^{commit}"])
    return code == 0


def changed_files(worktree, old, new):
    """返回 (changed_or_added, deleted)。--no-renames 让改名前的旧路径进入 deleted。"""
    code, out, _ = run_git(worktree, ["diff", "--name-only", "--no-renames", "--diff-filter=ACMRT", f"{old}..{new}"])
    if code != 0:
        return None, None
    changed = [p for p in out.splitlines() if p.strip()]
    code2, out2, _ = run_git(worktree, ["diff", "--name-only", "--no-renames", "--diff-filter=D", f"{old}..{new}"])
    deleted = [p for p in out2.splitlines() if p.strip()] if code2 == 0 else []
    return changed, deleted


def list_files(worktree):
    """仓库内受支持的文件（相对路径，正斜杠）。遵守 .gitignore：已跟踪 + 未跟踪但未被忽略。"""
    code, out, _ = run_git(worktree, ["ls-files", "-z", "--cached", "--others", "--exclude-standard"])
    if code == 0:
        for rel in out.split("\0"):
            rel = rel.strip().replace("\\", "/")
            if not rel or os.path.splitext(rel)[1].lower() not in ALL_EXTS:
                continue
            if any(seg in SKIP_DIRS for seg in rel.split("/")[:-1]):
                continue
            yield rel
        return
    for root, dirs, files in os.walk(worktree):  # git 不可用时的兜底
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for fn in files:
            if os.path.splitext(fn)[1].lower() in ALL_EXTS:
                yield os.path.relpath(os.path.join(root, fn), worktree).replace("\\", "/")


# ---------------------------------------------------------------- 抽取
def _read_text(filepath):
    with open(filepath, "rb") as f:
        raw = f.read(MAX_FILE_BYTES + 1)
    raw = raw[:MAX_FILE_BYTES]
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


_HEADING_ONLY = re.compile(r"^#{1,6}\s+\S")


def _extract_text_spans(filepath):
    """Markdown/TXT：按空行分段，段内相邻行合并成块（每块记录自己的起始行）。

    纯标题的段（只有一行「## 部署」）并入下一段，不再单独成块：标题本身没有信息量，
    单独成块后对任何短查询都能得到虚高的向量相似度（实测「失败怎么办」搜出「### 说明」），
    还占去了 9%~20% 的块。文末孤立的标题直接丢弃。"""
    lines = _read_text(filepath).split("\n")
    paras, para = [], []

    def flush():
        nonlocal para
        if para:
            paras.append(para)
        para = []

    for i, ln in enumerate(lines, 1):
        if ln.strip():
            para.append((i, ln.strip()))
        else:
            flush()
    flush()
    # 第一遍：把纯标题的段并到它后面最近的有内容的段（从后往前，连续多个标题会一路并到最后一段正文上）
    for idx in range(len(paras) - 1, -1, -1):
        p = paras[idx]
        if len(p) == 1 and _HEADING_ONLY.match(p[0][1]):
            paras[idx] = []
            for j in range(idx + 1, len(paras)):
                if paras[j]:
                    paras[j] = p + paras[j]
                    break
            # 后面再没有正文的孤立标题：丢弃
    # 第二遍：成块（块从标题那一行开始，行号仍指向文件里的真实行）
    out = []
    for p in paras:
        out.extend(spans_from_lines(p, "text"))
    out.sort(key=lambda x: x[1])
    return out


def _unquoted_index(s, token, start=0):
    """在 s 里找第一个不在字符串字面量里的 token（简单的引号状态机，够用于识别注释）。"""
    quote = None
    i = start
    while i < len(s):
        c = s[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = None
            i += 1
            continue
        if c in "\"'`":
            quote = c
        elif s.startswith(token, i):
            return i
        i += 1
    return -1


def _clean_comment(s):
    """去掉 JSDoc 每行开头的 `*`。"""
    return re.sub(r"^\*\s?", "", s.strip())


def _extract_js_spans(filepath, ext):
    """JS/TS/Vue：整行注释（允许缩进）、行尾注释、/* */ 块注释；.vue 另抽 <!-- -->。"""
    text = _read_text(filepath)
    lines = text.split("\n")
    out, pending, block = [], [], []
    in_block = False

    def flush_pending():
        nonlocal pending
        if pending:
            out.extend(spans_from_lines(pending, "comment"))
        pending = []

    for i, ln in enumerate(lines, 1):
        if in_block:
            if "*/" in ln:
                in_block = False
                block.append((i, _clean_comment(ln[:ln.index("*/")])))
                out.extend(spans_from_lines(block, "comment"))
                block = []
            else:
                block.append((i, _clean_comment(ln)))
            continue
        s = ln.strip()
        if s.startswith("/*"):
            flush_pending()
            rest = s[2:]
            if "*/" in rest:
                out.extend(spans_from_lines([(i, _clean_comment(rest[:rest.index("*/")]))], "comment"))
            else:
                in_block, block = True, [(i, _clean_comment(rest))]
            continue
        if s.startswith("//"):
            pending.append((i, s[2:]))  # 连续的 // 注释行合并成一块
            continue
        flush_pending()
        # 代码后面的注释：`const x = 1; // 中文`（85% 的中文 // 注释是缩进行，其中很多是行尾注释）
        b = _unquoted_index(ln, "/*")
        c = _unquoted_index(ln, "//")
        cands = [x for x in (b, c) if x >= 0]
        if not cands:
            continue
        at = min(cands)
        if ln[at:at + 2] == "/*":
            rest = ln[at + 2:]
            if "*/" in rest:
                out.extend(spans_from_lines([(i, _clean_comment(rest[:rest.index("*/")]))], "comment"))
            else:
                in_block, block = True, [(i, _clean_comment(rest))]
        else:
            out.extend(spans_from_lines([(i, ln[at + 2:])], "comment"))
    flush_pending()
    if block:
        out.extend(spans_from_lines(block, "comment"))
    if ext == ".vue":
        for m in re.finditer(r"<!--(.*?)-->", text, re.S):
            first = text.count("\n", 0, m.start()) + 1
            out.extend(spans_from_lines(
                [(first + k, seg) for k, seg in enumerate(m.group(1).split("\n"))], "comment"))
    out.sort(key=lambda x: x[1])
    return out


def _extract_doc_spans(filepath, ext):
    """PDF：每页单独成块、每块都带 [第N页]；DOCX：正文按抽取序号，表格单元格带 [表格] 标记。
    行号是文档内的抽取序号（不是版面行号）。解析失败会抛出（由 extract_items 记为失败文件、保护它的旧块）。"""
    out = []
    if ext == ".pdf":
        from pypdf import PdfReader
        ln = 0
        for pno, page in enumerate(PdfReader(filepath).pages, 1):
            pending = []
            for line in (page.extract_text() or "").split("\n"):
                line = line.strip()
                if not line:
                    continue
                ln += 1
                if has_chinese(line):
                    pending.append((ln, line))
            for text, ln_no, _kind in spans_from_lines(pending, "pdf"):  # 每页结束断块
                out.append((f"[第{pno}页] {text}", ln_no, "pdf"))
    elif ext == ".docx":
        import docx
        from docx.table import Table
        from docx.text.paragraph import Paragraph
        doc = docx.Document(filepath)
        numbered = []
        n = 0
        # 按文档里的真实顺序走正文：段落和表格谁先出现谁先编号
        # （旧版先列全部段落、再列全部表格单元格，顺序和原文对不上，还会并进同一块）
        for child in doc.element.body.iterchildren():
            tag = child.tag.rsplit("}", 1)[-1]
            if tag == "p":
                t = Paragraph(child, doc).text
                if t and has_chinese(t):
                    n += 1
                    numbered.append((n, t))
            elif tag == "tbl":
                for row in Table(child, doc).rows:
                    seen = set()
                    for cell in row.cells:  # 合并单元格会重复出现，按底层元素去重
                        if id(cell._tc) in seen:
                            continue
                        seen.add(id(cell._tc))
                        t = (cell.text or "").strip()
                        if t and has_chinese(t):
                            n += 1
                            numbered.append((n, "[表格] " + t))  # 在 Word 里找不到「段落 N」，标明是表格
        out.extend(spans_from_lines(numbered, "docx"))
    return out


def extract_spans(filepath, rel):
    """返回 [(text, line, kind)]。只保留含中文的内容；每块记录自己的起始行。读取/解析失败会抛出，由调用方处理。"""
    ext = os.path.splitext(filepath)[1].lower()
    if ext == ".py":
        return extract_python_spans(filepath)
    if ext in JS_EXTS:
        return _extract_js_spans(filepath, ext)
    if ext in DOC_EXTS:
        return _extract_doc_spans(filepath, ext)
    if ext in TEXT_EXTS:
        return _extract_text_spans(filepath)
    return []


def chunk_id(repo, branch, rel, line, text):
    return "c_" + hashlib.sha1(f"{repo}|{branch}|{rel}|{line}|{text}".encode("utf-8")).hexdigest()[:40]


def extract_items(repo, branch, worktree, only_files=None, errors=None):
    """扫描 worktree，返回 [(id, text, rel, line, kind)]。only_files 给定时只处理这些文件。

    errors：传入一个 list 时，读取/解析失败的文件会记进去。调用方必须据此保护这些文件的旧块——
    「这次没读出来」不等于「这个文件已经没有中文内容」，当成后者的旧块会被当孤儿删掉。

    按 id 去重：id 是内容寻址的（仓库|分支|文件|行|文本），同一位置抽出两段相同文本时 id 会重复，
    而 Chroma 的 upsert 要求 id 唯一——不在这里去重会让整个仓库的摄取在那一批失败。
    """
    seen = {}
    for rel in list_files(worktree):
        if only_files is not None and rel not in only_files:
            continue
        fp = os.path.join(worktree, *rel.split("/"))
        if not os.path.isfile(fp):
            continue
        try:
            spans = extract_spans(fp, rel)
        except Exception as e:  # noqa: BLE001
            LOG.warning("extract failed %s: %s", rel, e)
            if errors is not None:
                errors.append(rel)
            continue
        for text, line, kind in spans:
            if has_chinese(text):
                cid = chunk_id(repo, branch, rel, line, text)
                if cid not in seen:
                    seen[cid] = (cid, text, rel, line, kind)
    return list(seen.values())


# ---------------------------------------------------------------- 向量
def _redact(text):
    """错误信息里不能带出密钥：向量接口的报错体万一回显了请求头，先把 key / 口令换掉再往外传（响应、状态文件、日志）。"""
    s = str(text)
    for v in (CFG["embedding"].get("apiKey"), CFG["mysql"].get("password")):
        if v:
            s = s.replace(v, "***")
    return s


def _embed_batch(texts):
    cfg = CFG["embedding"]
    body = json.dumps({"model": cfg["model"], "input": texts, "dimensions": cfg["dims"]}).encode("utf-8")
    req = urllib.request.Request(cfg["url"].rstrip("/") + "/embeddings", data=body, method="POST",
                                 headers={"Content-Type": "application/json",
                                          "Authorization": "Bearer " + cfg["apiKey"]})
    with urllib.request.urlopen(req, timeout=60) as r:
        d = json.load(r)
    data = d.get("data") or []
    if len(data) != len(texts):
        raise RuntimeError(f"embedding 返回条数不符：期望 {len(texts)}，实际 {len(data)}")
    return [item["embedding"] for item in data]


def embed(texts):
    """批量向量化。仅对超时 / 429 / 5xx 重试；4xx（请求本身有问题）立即失败，不做无意义重试。"""
    if not texts:
        return []
    bs = int(CFG["embedding"].get("batchSize", 25))
    out = []
    for i in range(0, len(texts), bs):
        batch = texts[i:i + bs]
        last = None
        for attempt in range(3):
            try:
                with EMBED_SEMAPHORE:
                    out.extend(_embed_batch(batch))
                last = None
                break
            except urllib.error.HTTPError as e:
                if 400 <= e.code < 500 and e.code != 429:
                    raise RuntimeError(_redact(f"embedding HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:200]}")) from e
                last = e
            except Exception as e:  # noqa: BLE001
                last = e
            time.sleep(1.5 * (attempt + 1))
        if last is not None:
            raise RuntimeError(_redact(f"embedding 失败: {last}"))
        time.sleep(0.05)
    return out


# ---------------------------------------------------------------- 存储
_client = None
_CLIENT_LOCK = threading.Lock()


def client():
    """进程内唯一的 Chroma 客户端。
    必须加锁：服务是先绑端口、再后台加载，启动瞬间「加载线程 + 多个摄取线程」会同时走到这里，
    无锁时同一个目录被并发打开多次，Chroma 会报 "Could not connect to tenant" 之类的错误。
    """
    global _client
    with _CLIENT_LOCK:
        if _client is None:
            _client = chromadb.PersistentClient(path=CFG["chromaDir"])
        return _client


def embedding_tag():
    """当前向量模型 / 维度的标识，记在每个 Chroma 集合的元数据里。"""
    return {"embedding_model": str(CFG["embedding"].get("model") or ""),
            "embedding_dims": int(CFG["embedding"]["dims"])}


def _new_collection(repo):
    return client().get_or_create_collection(name=COLLECTION_PREFIX + repo,
                                             metadata=dict({"hnsw:space": "cosine"}, **embedding_tag()))


def get_collection(repo):
    return _new_collection(repo)


def ensure_embedding_tag():
    """换过向量模型 / 维度之后，新旧向量不能留在同一个集合里：维度不同时 Chroma 直接报错，
    维度相同但模型不同时会悄悄搜出垃圾。启动时核对每个仓库集合元数据里记的模型 / 维度——
      一致            → 不动；
      集合里没有记录  → 只补记（升级上来的旧集合），不动数据；
      不一致          → 删掉该仓库的向量库和 MySQL 镜像、抹掉基线。
    抹掉基线之后守护进程下一轮轮询会发现「基线缺失」并自动触发该仓库的全量重建（新模型重新向量化）。"""
    tag = embedding_tag()
    for r in CFG["repos"]:
        repo, name = r["repo"], COLLECTION_PREFIX + r["repo"]
        try:
            try:
                coll = client().get_collection(name)
            except Exception:  # noqa: BLE001 —— 集合还不存在（首次运行）：建的时候带上标签即可
                _new_collection(repo)
                continue
            meta = dict(coll.metadata or {})
            if all(meta.get(k) == v for k, v in tag.items()):
                continue
            if "embedding_model" not in meta:
                # 只传新标签：chromadb 规定 modify 的 metadata 里不能带 hnsw:space（带了就报「不能改距离函数」，
                # 独立复检实测旧写法对现有 5 个集合每次启动都补记失败）。不带它，原有的距离函数保持不变。
                coll.modify(metadata=tag)
                continue
            old = "%s / %s 维" % (meta.get("embedding_model"), meta.get("embedding_dims"))
            LOG.warning("%s: 向量模型从「%s」换成了「%s / %d 维」——清空该仓库的向量库并抹掉基线，等待全量重建",
                        repo, old, tag["embedding_model"], tag["embedding_dims"])
            client().delete_collection(name)
            try:
                conn = mysql()
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM rag_chunk WHERE repo=%s", [repo])
                conn.commit()
                conn.close()
            except Exception as e:  # noqa: BLE001 —— MySQL 只是镜像，重建时会按 id 重新写入；删不掉不影响检索
                LOG.warning("%s: 清理 MySQL 镜像失败（不影响重建）: %s", repo, e)
            update_state(repo, None)
            _new_collection(repo)
        except Exception as e:  # noqa: BLE001
            LOG.error("%s: 核对向量模型标签失败: %s", repo, e)


PAGE = 8000  # 分页大小：一次性 get 整库会撞上 SQLite 的变量数上限（约 32766），大仓库直接失败
LEX_SATURATION = 10.0  # BM25 饱和常数：40 分 ≈ 0.8，16 分 ≈ 0.62，5 分 ≈ 0.33（按本语料实测的分数范围取）
HEAD_CACHE_SECONDS = 30


def iter_pages(coll, include):
    """分页读取整个 collection（按 limit/offset），返回每一页的 get() 结果。"""
    offset = 0
    while True:
        got = coll.get(include=include, limit=PAGE, offset=offset)
        n = len(got.get("ids") or [])
        if n == 0:
            return
        yield got
        if n < PAGE:
            return
        offset += n


def all_ids(coll):
    return [i for got in iter_pages(coll, []) for i in (got.get("ids") or [])]


def mysql():
    cfg = CFG["mysql"]
    return pymysql.connect(host=cfg["host"], port=int(cfg["port"]), user=cfg["user"], password=cfg["password"],
                           database=cfg["database"], charset="utf8mb4", connect_timeout=10,
                           read_timeout=60, write_timeout=60)


def init_db():
    conn = mysql()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS rag_chunk (
                    id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
                    repo VARCHAR(128) NOT NULL,
                    branch VARCHAR(128) NOT NULL,
                    file_path VARCHAR(1024) NOT NULL,
                    line INT NOT NULL,
                    chunk_text TEXT NOT NULL,
                    chroma_id VARCHAR(64) NOT NULL,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE KEY uq_chroma_id (chroma_id),
                    KEY idx_repo (repo)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """)
            try:
                cur.execute("CREATE INDEX idx_repo_file ON rag_chunk (repo, file_path)")
            except pymysql.err.OperationalError:
                pass  # 索引已存在
        conn.commit()
    finally:
        conn.close()


def load_state():
    """读状态文件。加锁读；Windows 上另一个线程正在 os.replace 时会短暂 PermissionError，重试即可。"""
    for _attempt in range(6):
        try:
            with STATE_LOCK:
                with open(STATE_PATH, encoding="utf-8") as f:
                    d = json.load(f)
            return d if isinstance(d, dict) else {}
        except FileNotFoundError:
            return {}
        except PermissionError:
            time.sleep(0.05)
        except Exception as e:  # noqa: BLE001
            LOG.warning("state file unreadable, starting empty: %s", e)
            return {}
    LOG.warning("state file 一直被占用，按空状态处理（可能触发一次全量，不会丢数据）")
    return {}


def _write_state(st):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)
    for attempt in range(6):
        try:
            os.replace(tmp, STATE_PATH)
            return
        except PermissionError:
            time.sleep(0.05)  # Windows：读方正好打开着目标文件
        except Exception:
            if attempt == 5:
                raise
    LOG.warning("state file 替换失败，保留旧文件")


def update_state(repo, commit):
    with STATE_LOCK:
        st = load_state()
        st[repo] = {"commit": commit, "updatedAt": time.strftime("%Y-%m-%d %H:%M:%S")}
        _write_state(st)


# ---------------------------------------------------------------- 内存态
class RepoState:
    """一个 repo 的只读快照：corpus / id_to_idx / bm25 / df 同时构建、同时发布。
    df：每个词出现在多少个块里（文档频率），用来判断查询词是不是「到处都有」的通用词。"""
    __slots__ = ("collection", "corpus", "id_to_idx", "bm25", "df")

    def __init__(self, collection, corpus, id_to_idx, bm25, df=None):
        self.collection = collection
        self.corpus = corpus
        self.id_to_idx = id_to_idx
        self.bm25 = bm25
        self.df = df or {}


STATE = {"repos": {}, "ingest": {}, "loading": True}
_INGEST_LOCKS = {}
_PENDING = set()  # 已受理、线程还没真正开始跑的仓库（防止并发重复请求都回「已启动」）


def _ingest_lock(repo):
    with STATE_LOCK:
        return _INGEST_LOCKS.setdefault(repo, threading.Lock())


def _set_ingest(repo, **fields):
    with STATE_LOCK:
        cur = dict(STATE["ingest"].get(repo) or {})
        cur.update(fields)
        STATE["ingest"][repo] = cur


def load_repo(repo):
    """从 Chroma 全量加载并重建 BM25，构建完成后一次性发布。
    （旧版先发布 bm25=None 再构建，期间搜索会直接抛异常并断连。）"""
    coll = get_collection(repo)
    ids, docs, metas = [], [], []
    for page in iter_pages(coll, ["documents", "metadatas"]):  # 分页：整库一次 get 会撞 SQLite 变量上限
        ids.extend(page.get("ids") or [])
        docs.extend(page.get("documents") or [])
        metas.extend(page.get("metadatas") or [])
    corpus, id_to_idx = [], {}
    for i, cid in enumerate(ids):
        m = metas[i] if i < len(metas) and metas[i] else {}
        id_to_idx[cid] = len(corpus)
        corpus.append({"id": cid, "repo": repo, "branch": m.get("branch", ""), "file": m.get("file", ""),
                       "line": int(m.get("line") or 0), "kind": m.get("kind", ""), "text": docs[i] or ""})
    bm25 = None
    df = {}
    if corpus:
        # 分词分批持锁：重建一次要十几秒，全程占着 jieba 全局锁会让所有仓库的搜索排队
        tokens = []
        for i in range(0, len(corpus), 500):
            with JIEBA_LOCK:
                cut = lambda s: [t for t in jieba.cut_for_search(s) if t.strip()]  # noqa: E731 —— 锁已由外层持有
                tokens.extend(_tokenize(d["text"], cut) for d in corpus[i:i + 500])
        bm25 = BM25Okapi(tokens)
        for toks in tokens:
            for t in set(toks):
                df[t] = df.get(t, 0) + 1
    with STATE_LOCK:
        STATE["repos"][repo] = RepoState(coll, corpus, id_to_idx, bm25, df)
    LOG.info("repo %s: %d chunks loaded", repo, len(corpus))


def repo_ready(repo):
    """该仓库的内存语料是否已加载（按仓库判断，不再用一个全局 loading 挡住所有仓库）。"""
    with STATE_LOCK:
        return STATE["repos"].get(repo) is not None


def load_all():
    """启动时加载全部仓库。首轮结束后就放开 loading（已加载的仓库可以检索）；
    加载失败的仓库按退避重试（15s → 30s → … 上限 4 分钟，最多 8 次），
    期间它一直回 503、/rag/health 的 ok 为 false——旧版失败一次就永远不再重试。"""
    pending = [r["repo"] for r in CFG["repos"]]
    wait = 15
    try:
        for attempt in range(1, 9):
            failed = []
            for repo in pending:
                try:
                    load_repo(repo)
                except Exception as e:  # noqa: BLE001
                    LOG.error("load %s failed (attempt %d): %s", repo, attempt, e)
                    failed.append(repo)
            with STATE_LOCK:
                STATE["loading"] = False
            if not failed:
                return
            pending = failed
            LOG.warning("有仓库加载失败（%s），%d 秒后重试", ", ".join(pending), wait)
            time.sleep(wait)
            wait = min(wait * 2, 240)
        LOG.error("以下仓库多次加载失败，已停止重试: %s", ", ".join(pending))
    except Exception as e:  # noqa: BLE001
        LOG.error("load_all error: %s", e)
        with STATE_LOCK:
            STATE["loading"] = False


# ---------------------------------------------------------------- 摄取
def _delete_chunks(coll, ids):
    for i in range(0, len(ids), 1000):
        part = [x for x in ids[i:i + 1000] if x]
        if part:
            coll.delete(ids=part)


def _delete_files(repo, coll, files):
    """按文件删除旧块（Chroma + MySQL）。分批用 $in，失败时逐个兜底。"""
    files = [f for f in files if f]
    if not files:
        return
    for i in range(0, len(files), 500):
        part = files[i:i + 500]
        try:
            coll.delete(where={"file": {"$in": part}})
        except Exception as e:  # noqa: BLE001
            LOG.warning("bulk delete by file failed (%s), fallback one-by-one: %s", repo, e)
            for f in part:
                try:
                    coll.delete(where={"file": f})
                except Exception as e2:  # noqa: BLE001
                    LOG.warning("delete file %s failed: %s", f, e2)
    conn = mysql()
    try:
        with conn.cursor() as cur:
            for i in range(0, len(files), 500):
                part = files[i:i + 500]
                ph = ",".join(["%s"] * len(part))
                cur.execute(f"DELETE FROM rag_chunk WHERE repo=%s AND file_path IN ({ph})", [repo] + part)
        conn.commit()
    finally:
        conn.close()


def _mysql_count(repo):
    """该仓库在 MySQL 里的行数（读不到返回 None）。"""
    try:
        conn = mysql()
    except Exception:  # noqa: BLE001
        return None
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM rag_chunk WHERE repo=%s", (repo,))
            return int(cur.fetchone()[0])
    except Exception:  # noqa: BLE001
        return None
    finally:
        conn.close()


def reconcile_mysql(repo, coll):
    """MySQL 与 Chroma 双向对账（以 Chroma 为准）：
    - 删除 MySQL 里 Chroma 已经没有的行；
    - 补上 Chroma 有、MySQL 没有的行。
    旧版只删不补：摄取中途失败时 Chroma 的写入已落盘、MySQL 事务被回滚，
    之后成功的轮次只补新增的块，于是 MySQL 永久少了一大截（实测少 6.8 万行）。

    保护：Chroma 侧远小于 MySQL（集合被清空 / 目录损坏）时**不删** MySQL 行，只报错——
    否则一次 Chroma 丢失会被对账放大成两边都没有了。
    """
    stale, missing = [], []
    depleted = False
    try:
        conn = mysql()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT chroma_id FROM rag_chunk WHERE repo=%s", (repo,))
                mysql_ids = {r[0] for r in cur.fetchall()}
                chroma_ids = set()
                rows_to_add = []
                for page in iter_pages(coll, ["documents", "metadatas"]):
                    for cid, doc, meta in zip(page.get("ids") or [], page.get("documents") or [], page.get("metadatas") or []):
                        chroma_ids.add(cid)
                        if cid not in mysql_ids:
                            rows_to_add.append((cid, doc or "", meta or {}))
                stale = [m for m in mysql_ids if m not in chroma_ids]
                if len(mysql_ids) >= 100 and len(chroma_ids) < len(mysql_ids) * 0.5:
                    depleted = True
                    LOG.error("%s: Chroma 侧只有 %d 块、MySQL 有 %d 行，疑似集合丢失；本次不删除 MySQL 行。"
                              "对该仓库做一次摄取即可重建（会自动回退全量）。", repo, len(chroma_ids), len(mysql_ids))
                    stale = []
                for i in range(0, len(stale), 500):
                    part = stale[i:i + 500]
                    ph = ",".join(["%s"] * len(part))
                    cur.execute(f"DELETE FROM rag_chunk WHERE repo=%s AND chroma_id IN ({ph})", [repo] + part)
                for i in range(0, len(rows_to_add), 500):
                    part = rows_to_add[i:i + 500]
                    cur.executemany(
                        "INSERT INTO rag_chunk (repo, branch, file_path, line, chunk_text, chroma_id) VALUES (%s,%s,%s,%s,%s,%s)",
                        [(repo, m.get("branch", ""), m.get("file", ""), int(m.get("line") or 0), text, cid)
                         for cid, text, m in part])
                    missing.extend(cid for cid, _t, _m in part)
            conn.commit()
        finally:
            conn.close()
        if stale:
            LOG.info("%s: 清理 MySQL 残留 %d 条", repo, len(stale))
        if missing:
            LOG.info("%s: 补写 MySQL 缺失 %d 条", repo, len(missing))
    except Exception as e:  # noqa: BLE001
        LOG.warning("reconcile mysql failed %s: %s", repo, e)
    return {"stale": len(stale), "missing": len(missing), "chromaDepleted": depleted}


def _ids_with_file(coll):
    """Chroma 里全部块的 id → 所属文件（分页读元数据）。判断孤儿块时要知道它属于哪个文件。"""
    out = {}
    for page in iter_pages(coll, ["metadatas"]):
        for cid, meta in zip(page.get("ids") or [], page.get("metadatas") or []):
            out[cid] = (meta or {}).get("file", "")
    return out


def _ids_for_files(coll, files):
    """取这些文件当前在 Chroma 里的全部块 id（分批用 $in）。"""
    ids = []
    for i in range(0, len(files), 500):
        part = files[i:i + 500]
        try:
            got = coll.get(where={"file": {"$in": part}}, include=[])
            ids.extend(got.get("ids") or [])
        except Exception as e:  # noqa: BLE001
            LOG.warning("批量读取文件旧块失败，回退逐个: %s", e)
            for f in part:
                try:
                    ids.extend(coll.get(where={"file": f}, include=[]).get("ids") or [])
                except Exception:  # noqa: BLE001
                    pass
    return ids


def _write_chunks(repo, branch, coll, items):
    """向量化并写入 Chroma。MySQL 尽力而为：检索从不读 MySQL，它故障不应让 Chroma 的写入半途而废
    （缺的行由对账补齐）。embedding 失败会抛出，由调用方按退避重试。"""
    conn = None
    try:
        conn = mysql()
    except Exception as e:  # noqa: BLE001
        LOG.warning("%s: MySQL 不可用，本次只写 Chroma（%s）", repo, e)
    try:
        for i in range(0, len(items), 100):
            batch = items[i:i + 100]
            emb = embed([b[1] for b in batch])
            coll.upsert(ids=[b[0] for b in batch], embeddings=emb, documents=[b[1] for b in batch],
                        metadatas=[{"repo": repo, "branch": branch, "file": b[2], "line": b[3], "kind": b[4]}
                                   for b in batch])
            if conn is None:
                continue
            try:
                with conn.cursor() as cur:
                    for cid, text, rel, line, _kind in batch:
                        cur.execute(
                            "INSERT INTO rag_chunk (repo, branch, file_path, line, chunk_text, chroma_id) "
                            "VALUES (%s,%s,%s,%s,%s,%s) AS new "
                            "ON DUPLICATE KEY UPDATE branch=new.branch, chunk_text=new.chunk_text",
                            (repo, branch, rel, line, text, cid))
                conn.commit()
            except Exception as e:  # noqa: BLE001
                LOG.warning("%s: MySQL 写入失败，后续批次只写 Chroma（%s）", repo, e)
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
                conn = None
    finally:
        if conn is not None:
            conn.close()


def _ingest_core(repo_cfg, force):
    repo, branch, worktree = repo_cfg["repo"], repo_cfg["branch"], repo_cfg["worktree"]
    coll = get_collection(repo)
    commit = head_commit(worktree)
    if not commit:
        raise RuntimeError("无法读取 HEAD")
    prev = (load_state().get(repo) or {}).get("commit")
    if not force and prev == commit:
        return {"repo": repo, "skipped": "unchanged", "commit": commit}

    # 旧块的删除一律推迟到新块写入成功之后。
    # 旧实现「先删后写」：删完再做 embedding，一旦限流/网络失败，被改文件的块就整块消失，
    # 而基线没前进、又没人重试——最近改过的文件会一直从中文检索里缺失。
    pending_delete = []
    orphans = []
    orphan_count = 0
    failed_files = []  # 这次读取/解析失败的文件：它们的旧块必须原样保留
    incremental = bool(prev) and not force and commit_exists(worktree, prev)
    if incremental:
        # Chroma 侧远小于 MySQL（集合被清空 / 目录损坏）时不能只补改动文件：
        # 基线会追平 HEAD，库里却只剩几块，而且 freshness 还显示「不落后」。
        n_coll, n_mysql = coll.count(), _mysql_count(repo)
        if n_mysql and n_coll < n_mysql * 0.5:
            LOG.warning("%s: Chroma 只有 %d 块而 MySQL 有 %d 行，回退全量重建", repo, n_coll, n_mysql)
            incremental = False
    if incremental:
        changed, deleted = changed_files(worktree, prev, commit)
        if changed is None:
            incremental = False  # 旧基线 diff 失败 → 回退全量
        else:
            if deleted:
                _delete_files(repo, coll, list(deleted))  # 文件已经不存在，可以直接清
            alive = [f for f in changed if os.path.isfile(os.path.join(worktree, *f.split("/")))]
            if not alive:
                update_state(repo, commit)
                return {"repo": repo, "mode": "incremental", "files": 0, "chunks": 0, "commit": commit}
            items = extract_items(repo, branch, worktree, set(alive), errors=failed_files)
            new_ids = {it[0] for it in items}
            # 读取失败的文件不动旧块：「这次没读出来」不等于「这个文件已经没有中文内容」
            ok_files = [f for f in alive if f not in set(failed_files)]
            pending_delete = [i for i in _ids_for_files(coll, ok_files) if i not in new_ids]
            mode, n_files = "incremental", len(alive)

    if not incremental:
        mode = "full"
        items = extract_items(repo, branch, worktree, None, errors=failed_files)
        valid = {it[0] for it in items}
        id_file = _ids_with_file(coll)
        current = set(id_file)
        # 孤儿 = 文件这次被成功读取、却不再产出这个块（旧抽取规则 / 内容已不含中文 / 文件已删除或改名）。
        # 读取失败的文件的块不算孤儿——旧版把它们一并删掉，基线还照常推进，之后永远回「unchanged」不会自愈。
        # 删除推迟到新块写入之后（见下）。
        failed = set(failed_files)
        orphans = [cid for cid in current if cid not in valid and id_file.get(cid) not in failed]
        n_files = len({it[2] for it in items})
        kept = [it for it in items if it[0] in current]
        items = [it for it in items if it[0] not in current]  # 内容未变的块不重复向量化
        # 保留下来的旧块：早期版本写入的元数据里没有 kind，补齐（不重新向量化）。
        # 注意必须按 id 取元数据：Chroma 的 get(ids=…) 按写入顺序返回、不按请求顺序，
        # 直接 zip 会错位，导致每轮只补一小部分、约 14% 的块永远没有 kind。
        stale_meta = []
        for i in range(0, len(kept), 500):
            part = kept[i:i + 500]
            try:
                got = coll.get(ids=[x[0] for x in part], include=["metadatas"])
            except Exception as e:  # noqa: BLE001
                LOG.warning("%s: 读取旧块元数据失败: %s", repo, e)
                continue
            meta_by_id = dict(zip(got.get("ids") or [], got.get("metadatas") or []))
            for it in part:
                m = meta_by_id.get(it[0])
                if not m or not m.get("kind"):
                    stale_meta.append(it)
        for i in range(0, len(stale_meta), 500):
            part = stale_meta[i:i + 500]
            try:
                coll.update(ids=[x[0] for x in part],
                            metadatas=[{"repo": repo, "branch": branch, "file": x[2], "line": x[3], "kind": x[4]}
                                       for x in part])
            except Exception as e:  # noqa: BLE001
                LOG.warning("%s: 补齐旧块元数据失败: %s", repo, e)
        if stale_meta:
            LOG.info("%s: 补齐 %d 个旧块的元数据", repo, len(stale_meta))

    LOG.info("%s[%s]: %d 文件, 待写入 %d 中文块", repo, mode, n_files, len(items))
    if failed_files:
        LOG.warning("%s: 有 %d 个文件读取/解析失败，它们的旧块保持不变: %s", repo, len(failed_files), ", ".join(failed_files[:5]))
    _write_chunks(repo, branch, coll, items)  # 失败会抛出：此时旧块还在，检索不受影响
    if pending_delete:
        _delete_chunks(coll, pending_delete)  # 新块已落盘，再清这些文件里已经不存在的旧块
    if orphans:
        LOG.info("%s: 清理孤儿块 %d 个（旧抽取规则 / 已删除或改名 / 已不含中文）", repo, len(orphans))
        _delete_chunks(coll, orphans)  # 同样在新块落盘之后
        orphan_count = len(orphans)
    update_state(repo, commit)  # 成功后才推进基线；失败时基线不动，下次会重做
    return {"repo": repo, "mode": mode, "files": n_files, "chunks": len(items), "commit": commit,
            "replaced": len(pending_delete), "orphans": orphan_count, "failedFiles": failed_files}


RETRY_BASE_SECONDS = 60.0
RETRY_MAX_SECONDS = 3600.0


def ingest_repo(repo_cfg, force=False):
    """同 repo 摄取串行；结果与异常都写入 STATE['ingest'] 并经 /rag/state 暴露；失败按退避自动重试。"""
    repo = repo_cfg["repo"]
    lock = _ingest_lock(repo)
    if not lock.acquire(blocking=False):
        return {"repo": repo, "started": False, "reason": "busy"}
    need_reload = True
    with STATE_LOCK:
        fail_count = int((STATE["ingest"].get(repo) or {}).get("failCount") or 0)
    _set_ingest(repo, status="running", startedAt=time.strftime("%Y-%m-%d %H:%M:%S"),
                error=None, result=None, finishedAt=None, nextRetryAt=None)
    try:
        result = _ingest_core(repo_cfg, force)
        need_reload = result.get("skipped") != "unchanged"
        _set_ingest(repo, status=result.get("skipped") or "ok",
                    finishedAt=time.strftime("%Y-%m-%d %H:%M:%S"), result=result,
                    failCount=0, nextRetryAt=None)
        LOG.info("%s 摄取完成: %s", repo, result)
        return result
    except Exception as e:  # noqa: BLE001
        fail_count += 1
        wait_s = min(RETRY_BASE_SECONDS * 2 ** (fail_count - 1), RETRY_MAX_SECONDS)
        retry_at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() + wait_s))
        LOG.error("%s 摄取失败（第 %d 次，%d 秒后自动重试）: %s", repo, fail_count, int(wait_s), e, exc_info=True)
        _set_ingest(repo, status="error", finishedAt=time.strftime("%Y-%m-%d %H:%M:%S"), error=str(e),
                    failCount=fail_count, nextRetryAt=retry_at)
        return {"repo": repo, "error": str(e), "retryAt": retry_at}
    finally:
        if need_reload:
            try:
                load_repo(repo)  # 无论成败都让内存与 Chroma 一致
                reconcile_mysql(repo, get_collection(repo))
            except Exception as e:  # noqa: BLE001
                LOG.error("%s 重载失败: %s", repo, e)
        lock.release()


def retry_loop():
    """后台线程：摄取失败的仓库到了退避时间就自动重试（守护进程只在 analyze 成功后触发一次，
    没有这条重试的话，一次限流就会让该仓库的中文检索一直落后）。"""
    while True:
        time.sleep(15)
        try:
            now = time.time()
            with STATE_LOCK:
                pending = [(repo, dict(v)) for repo, v in STATE["ingest"].items()
                           if v.get("status") == "error" and v.get("nextRetryAt")]
            for repo, v in pending:
                due = time.mktime(time.strptime(v["nextRetryAt"], "%Y-%m-%d %H:%M:%S"))
                if now < due:
                    continue
                cfg = next((r for r in CFG["repos"] if r["repo"] == repo), None)
                lock = _ingest_lock(repo)
                if cfg is None or not lock.acquire(blocking=False):
                    continue
                lock.release()
                LOG.info("%s: 到达重试时间，自动重试摄取", repo)
                threading.Thread(target=ingest_repo, args=(cfg, False), daemon=True).start()
        except Exception as e:  # noqa: BLE001
            LOG.warning("retry loop error: %s", e)


# ---------------------------------------------------------------- 检索
# 分隔线（「# ----------」「* =====」「|---|---|」之类）：只有符号没有内容，却常常排在注释块的开头
_SEP_LINE = re.compile(r"^[\s\-=_*#|~—─━•·+]*$")
# 一行中间的分隔线串（块是按「空格拼接」存成一行的，分隔线不在行首也要能去掉）：连续 5 个以上的横线 / 等号 / 星号
_SEP_RUN = re.compile(r"(?:^|\s)(?:[#*]\s*)?[\-=_*#|~—─━•·]{5,}(?=\s|$)")


def _strip_separators(text):
    """去掉文本里的分隔线：它们没有内容，留着会让检索结果的开头是一串横线。"""
    parts = []
    for ln in str(text or "").split("\n"):
        if not ln.strip() or _SEP_LINE.match(ln):
            continue
        parts.append(_SEP_RUN.sub(" ", ln))
    return "\n".join(parts).strip()


def _eff_len(text):
    """块的有效长度：汉字各算 1，连续的字母数字串算 1；标点、markdown 符号、分隔线都不算。
    很短的块（纯标题「## 部署」、三五个字的注释）对任何短查询都能得到虚高的向量相似度，
    实测「失败怎么办」能搜出「失败不重拉」0.82、「迟到的失败」0.78——所以短块不能只凭向量放行。"""
    t = _strip_separators(text)
    return len(CHINESE_RE.findall(t)) + len(re.findall(r"[A-Za-z0-9_]{2,}", t))


def _brief(d):
    return {"repo": d["repo"], "branch": d["branch"], "file": d["file"], "line": d["line"],
            "kind": d["kind"], "text": _strip_separators(d["text"])[:200], "chars": _eff_len(d["text"])}


def _exact_search(st, query, top_k):
    q = query.strip().lower()
    hits = []
    if q:
        for d in st.corpus:
            pos = d["text"].lower().find(q)
            if pos >= 0:
                hits.append((pos, d))
    hits.sort(key=lambda x: x[0])
    return [dict(_brief(d), score=round(1.0 / (1 + pos), 5)) for pos, d in hits[:top_k]]


# 疑问词 / 口语词 / 单字虚词：不参与 BM25（否则「怎么」「处理」这种通用词会把大量无关块拉进来）
STOPWORDS = {
    "怎么", "为什么", "什么", "如何", "是否", "哪里", "哪个", "哪些", "怎样", "多少", "可以", "能不能",
    "没有", "这个", "那个", "时候", "之后", "以前", "一下", "请问", "一下", "一些", "以及", "还是",
    "的", "了", "吗", "呢", "啊", "吧", "把", "被", "给", "对", "在", "和", "与", "或", "及", "而",
    "是", "不", "有", "就", "都", "也", "还", "要", "会", "能", "我", "你", "他", "她", "它", "们",
    "并", "但", "又", "则", "等", "个", "上", "下", "中", "里", "来", "去", "做", "用", "很", "太",
    # 口语问句里的功能词：单独出现时没有指向（「失败怎么办」只剩「失败」这一个检索词）
    "怎么办", "以后", "之前", "还会", "不会", "会不", "的话", "有没有", "要不要",
    "干什么", "干嘛", "干啥", "咋",
    # 否定 / 商量的说法：jieba 把「要不要」切成 要|不要、「用不用」切成 用|不用、「要多久」切成 要|多久
    "不要", "不用", "不能", "不该", "不必", "不行", "不是", "不好", "多久", "好不好", "行不行", "是不是", "可不可以",
}


_SINGLE_CJK = re.compile(r"^[\u4e00-\u9fff]$")
_ASCII_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_CJK_RUN = re.compile(r"[\u4e00-\u9fff]")


def _jieba_search(text):
    with JIEBA_LOCK:
        return [t for t in jieba.cut_for_search(text) if t.strip()]


def _tokenize(text, cut=None):
    """语料与查询共用的分词。

    ASCII 标识符整体保留：jieba 会把 evidence_id、lite_acceptance 拆成 evidence / _ / id——
    「_」「id」这种碎片在代码语料里到处都是，拿它当「有辨识度的命中」等于放噪声进来。
    带下划线的标识符另外把各段也放进去（evidence_id → evidence_id + evidence + id），
    这样分开写的「evidence id」也能搜到。连续中文交给 jieba 搜索模式。

    cut：批量建索引时传入「不再自己加锁」的 jieba 调用（调用方已经持有 JIEBA_LOCK）。
    """
    cut = cut or _jieba_search
    wordy = re.compile(r"[\u4e00-\u9fffA-Za-z0-9_]")  # 纯标点/符号的 token 不进索引
    out = []
    pos = 0
    for m in _ASCII_IDENT.finditer(text):
        seg = text[pos:m.start()]
        out.extend(t for t in cut(seg) if wordy.search(t)) if _CJK_RUN.search(seg) else []
        ident = m.group(0)
        out.append(ident)
        if "_" in ident.strip("_"):
            out.extend(p for p in ident.split("_") if len(p) >= 2)
        pos = m.end()
    tail = text[pos:]
    if _CJK_RUN.search(tail):
        out.extend(t for t in cut(tail) if wordy.search(t))
    return out


def _is_pseudo_word(t):
    """jieba 的 HMM 在整句里拼出来的伪词：不在词典里，而且首或尾是虚词 / 停用字
    （「什么情况|下会|拦住」里的「下会」，「被续」「重是」）。它不是检索词——否则会和别的通用词凑够「命中 3 个词」，
    把无关块放进来（独立复检实测）。词典里的真词（能力、并行、自由）不在此列。"""
    t = str(t)
    if not _CJK_RUN_RE.fullmatch(t) or len(t) < 2 or not jieba.dt.FREQ:
        return False
    edge = (t[0] in _FN_CHARS or t[-1] in _FN_CHARS or t[0] in STOPWORDS or t[-1] in STOPWORDS)
    return edge and jieba.dt.FREQ.get(t) is None


def _query_terms(query):
    toks = [t.strip() for t in _tokenize(query) if t.strip()]
    toks = [t for t in toks if not _is_pseudo_word(t)]
    terms = []
    for t in toks:
        if t not in STOPWORDS and t not in terms and t != "_":
            terms.append(t)
    # 单个汉字几乎到处都是（jieba 把生僻词拆出来的「色」「力」之类），不能当检索词：
    # 「量子色动力学泡茶壶」靠「色」也能命中一堆文档。只有整个查询就是一个字时才保留。
    multi = [t for t in terms if not _SINGLE_CJK.match(t)]
    terms = multi or terms
    # 只留「最大」的词：merge_audits 的各段 merge / audits、「真实性」拆出的「真实」都去掉。
    # 否则「merge」这种碎片自己成了一个检索词，命中一堆只含 merge 的块；同一个词还被重复计数。
    return [t for t in terms if not any(t != o and t in o for o in terms)]


def _jieba_accurate(text):
    """jieba 精确模式：不重叠，拼起来就是原文（搜索模式会把子词也吐出来，不能用来判断「哪几个字被拆散了」）。"""
    with JIEBA_LOCK:
        return jieba.lcut(text)


_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
# 虚词 / 方位 / 数量 / 疑问字的集合。两条规则用它：
#   候选的首字在集合里 → 丢弃（「在执」「会丢」「能进」是跨词边界的碎片）；
#   候选的尾字在集合里且不在 _TAIL_OK 里 → 丢弃（「在哪」「务并」「用的」「现的」）。
# 不能当「词的锚点」的也是这些字（见 _salvage_oov）。
# 「等」「可」不放进集合：「幂等」「可选」是以它们结尾 / 开头的真实业务词；「因」「过」「得」同理（根因、跳过、值得）。
_FN_CHARS = set("的了吗呢吧啊呀嘛么是这那有无所以在会能并或而且也都还又就才却便即则乃于至从向往由为对把被将让给跟和同"
                "但曾已再只皆均各每某本该此一二三四五六七八九十百千万亿几些哪谁什怎令使需须")
# 这些字放在词尾是正常的（幂等、样本、自由、行为、涉及）：只挡以它们开头的碎片
_TAIL_OK = set("等本该此以及至由往为对和同与所")
_OOV_MAX_LEN = 6       # 拼出来的候选最长 6 个字
_OOV_MAX_RUN = 40      # 一段连续中文超过 40 字是整句话，不在里面找词
_OOV_MAX_KEYS = 8      # 每段最多为 8 个被拆散的字各建一次「出现在哪些块」的集合
_OOV_MAX_SCANS = 8     # 每次查询最多做这么多次全库重数（每次 5~10ms）
_OOV_BUDGET_SECONDS = 0.15  # 拼词的总时间预算：超过了就用已经拼到的，不让一条长查询占住 CPU


def _chunks_with_token(st, token):
    """哪些块的分词结果里有这个 token（BM25 索引里每个块的词频表）。"""
    return [i for i, fq in enumerate(st.bm25.doc_freqs) if token in fq]


def _salvage_oov(query, st):
    """把 jieba 不认识、被拆成单个汉字的业务词拼回来（续跑、去重、执行闸、自进化、幂等……）。

    jieba 不认识的词会被拆成单字，而单字不能当检索词——旧版到这里就把这个词丢了：
    「续跑是怎么实现的」只剩「实现」，语料里 50 多处「续跑」一条都搜不到，还提示「没有可用于检索的词」。
    同一个词在别的上下文里还会被 jieba 拼成怪词（「去重是怎么做的」→ 去|重是|怎么，「跳过率」→ 跳|过率），
    所以不能只看「挨着的单字」，要看这一整段连续中文。

    做法：一段连续中文里只要有被单独切出来的字，就把这段里 2~6 字的子串都当候选，回语料反查：
      1. 候选自己用 jieba 精确切一遍，必须还剩「不属于虚词 / 停用词的单字」，或者含着这一段里被单独切出来的字——
         全是词典里的词和虚词的（「干什么用」「下跳过」「是怎么」）不是被拆散的业务词；
      2. 候选至少出现在 1 个块里，而且剩下的那个单字在语料里的出现，有 ≥ oov_ratio 是落在候选里的
         ——「闸」30 次里 25 次是「执行闸」→ 是个词；「跳」出现 40 次里 38 次是「跳过」→ 跳过是个词，
           而「过率」一次也没有 → 不是；
      3. 按「出现在多少个块里」从多到少挑，挑中一个就把和它重叠的候选去掉，剩下的位置继续挑。
    返回 [{term, df, hits(块下标)}]；这些词 BM25 索引里没有 token，命中按 hits 算。"""
    out = []
    if st is None or st.bm25 is None or not getattr(st, "corpus", None) or not hasattr(st.bm25, "doc_freqs"):
        return out  # 没有 BM25 词频表（空语料 / 测试里的假索引）：无从反查，不拼
    corpus, df = st.corpus, getattr(st, "df", None) or {}
    started = time.monotonic()
    full_scans = [0]  # 这次查询已经做的全库重数次数
    for m in _CJK_RUN_RE.finditer(query):
        run = m.group(0)
        if len(run) > _OOV_MAX_RUN:
            continue  # 一整句话不是在找一个词；拼词有代价，不能让一条长查询把 CPU 占住
        singles = {p for p in _jieba_accurate(run) if len(p) == 1}
        # 这一段里被单独切出来的实字（「去重是怎么做的」被切成 去|重是|怎么：单独出来的只有「去」，它是停用词但不是虚词，要留着）
        keys = sorted(c for c in singles if c not in _FN_CHARS)[:_OOV_MAX_KEYS]
        if not keys:
            continue  # 没有被拆散的实字（拆出来的全是「的 / 是 / 了 / 在」）：不需要拼
        # 每个被拆散的字出现在哪些块里（单字作为独立 token 出现 = jieba 在那些块里也不认识它所在的词）。
        # 候选先在它所含的最小的那个集合里找：真正的生词（闸、续）集合很小，几乎不花时间。
        pos_of = {ch: frozenset(_chunks_with_token(st, ch)) for ch in keys}
        scored = []
        for a in range(len(run)):
            if time.monotonic() - started > _OOV_BUDGET_SECONDS:
                break  # 超时：到此为止，已经拼到的照常使用
            for b in range(a + 2, min(len(run), a + _OOV_MAX_LEN) + 1):
                text = run[a:b]
                if text in STOPWORDS or text in GENERIC_TERMS:
                    continue
                # 候选里「在语料中单独出现过的字」（它们才有预筛集合）。整词 token 化的生词（续跑）的字从不单独出现，
                # 这里会是空的——那就只能走全库扫，不能因此跳过，否则「续跑」一条都搜不到（线上实测回归）
                chars = [c for c in set(text) if pos_of.get(c)]
                # 首字是虚词、或尾字是虚词的（「在哪」「务并」「用的」「现的」「是什」）是跨词边界的碎片，不是词
                if text[0] in _FN_CHARS or (text[-1] in _FN_CHARS and text[-1] not in _TAIL_OK):
                    continue
                # 锚点：候选自己切一遍后仍不成词的实字；以及这一段里被单独切出来、又落在候选里的实字
                # （「跳过率」被切成 跳|过率：「跳过」单独切是词典里的词，锚点就是整段里那个单出来的「跳」；
                #   单出来的虚词不能当锚点——「用的」在语料里到处都是，靠「用」撑不住）
                anchors = {p for p in _jieba_accurate(text) if len(p) == 1 and p not in STOPWORDS and p not in _FN_CHARS}
                anchors |= {c for c in chars if c not in STOPWORDS}
                if not anchors:
                    continue  # 全是词典里的词和虚词（「干什么用」「是怎么」）：不是被拆散的业务词
                # 全量重数（每次查询最多 _OOV_MAX_SCANS 次、总时长 _OOV_BUDGET_SECONDS）：
                # 不再用「单字单独出现的块」做预筛——占比这类词的字经常单独出现（比较/比例），
                # 但词本身以整词形式出现在别的块里，预筛集合里没有整词所在的块，会把它误杀（「占比是什么」回归）。
                # 真伪由下面的 hits 和 ratio 判断，预算上限保证长查询不会把 CPU 占住。
                if full_scans[0] >= _OOV_MAX_SCANS or time.monotonic() - started > _OOV_BUDGET_SECONDS:
                    break
                full_scans[0] += 1
                hits = [i for i, d in enumerate(corpus) if text in d["text"]]
                if not hits:
                    continue  # 语料里根本没有这个写法（「量子色动力学」「单执行」）：不是这里要找的词
                ratios = [len(hits) / df[ch] for ch in anchors if df.get(ch)]
                if ratios and max(ratios) < REL["oov_ratio"]:
                    continue  # 锚点字的出现大都不在这个候选里（「下」3000 次里只有 2 次是「下跳过」）→ 不是词
                scored.append({"term": text, "df": len(hits), "hits": frozenset(hits), "a": a, "b": b})
            else:
                continue
            break  # 内层是 break（超预算）出来的：外层也停
        while scored:
            best = max(scored, key=lambda c: (c["df"], len(c["term"])))
            # 往两头延伸：更长的候选只要还保住七成以上的出现，多出来的字就也是这个词的一部分
            #（子串一定不比包含它的词少见：「自进」120 次、「自进化」100 次 → 自进化；「幂等性」只占「幂等」的一部分 → 幂等）
            while True:
                longer = [c for c in scored if len(c["term"]) > len(best["term"]) and c["a"] <= best["a"] and c["b"] >= best["b"]
                          and c["df"] >= REL["oov_extend"] * best["df"]]
                if not longer:
                    break
                best = max(longer, key=lambda c: len(c["term"]))
            out.append(best)
            scored = [c for c in scored if c["b"] <= best["a"] or c["a"] >= best["b"]]  # 去掉和它重叠的
    return out


def _query_is_just(query, term):
    """查询（去掉标点和空白）就只是这一个词：「占比」「心跳？」——这是一次关键词查找。"""
    return re.sub(r"[^\u4e00-\u9fff]", "", str(query)) == term


def _lone_term_is_whole_question(query, terms):
    """查询是不是「只问这一个词」：这个词之外只剩疑问词 / 虚词（「心跳是什么」「尾差」）。
    像「周末去哪玩」这种还带着别的实字（哪、玩）的，唯一留下的词「周末」只是碰巧，不能凭它一个词就算数。"""
    if len(terms) != 1:
        return False
    # 这个词自己是由哪些字组成的不要紧（拼回来的业务词「占比」「续跑」本身就是被拆成单字的）：看的是词之外的字
    singles = [p for m in _CJK_RUN_RE.finditer(query) for p in _jieba_accurate(m.group(0)) if len(p) == 1 and p not in terms[0]]
    return all(p in STOPWORDS or p in _FN_CHARS for p in singles)


def _domain_terms(query, st):
    """领域词典里的词：查词里出现就一定是检索词（子串命中语料），不依赖 jieba 也不依赖单字拼接。
    兜底两类 jieba 拼不出来的情况：把词拆成单字（续跑 → 续|跑）、或并进别的词（会话续跑 → 会话续|跑）。
    不改 jieba 词典（改了会让语料 BM25 的分词口径漂移、要重建 BM25），只做查询侧的子串兜底。
    已知局限：2 字领域词按子串无条件命中，偶发跨词边界误触发（「不去重视」含「去重」）——只降相关度，不崩；
    词表里如果混进「语料里根本没有」的词（连续子串 0 命中）也不会有任何效果，加词前先 mode=exact 逐字核对。"""
    out = {}
    if not DOMAIN_WORDS or st is None or not getattr(st, "corpus", None):
        return out
    corpus = st.corpus
    for w in DOMAIN_WORDS:
        if w not in query:
            continue
        hits = frozenset(i for i, d in enumerate(corpus) if w in d["text"])
        if hits:
            out[w] = {"df": len(hits), "hits": hits}
    return out


def plan_query(query, st):
    """查询的检索词与「单独命中就算数」的词。返回 (terms, oov, strong)：
      terms  jieba 认识的词 + 从单字拼回来的业务词（只留最大的：执行 ⊂ 执行闸 时只留执行闸）
      oov    {业务词: {"df": 块数, "hits": 块下标}}，按子串命中
      strong 拼回来的业务词里在语料中出现在不超过 oov_max_df 的块里的（这种词本身就很具体）；
             查询只问一个词（见 _lone_term_is_whole_question）、且它出现在不超过 lone_max_df 的块里时，这个词自己
             （「心跳」「尾差」「豁免」）。"""
    base = _query_terms(query)
    salvaged = _salvage_oov(query, st)
    domain = _domain_terms(query, st)
    # 领域词是权威：先放进去；拼回来的词若「包含」了某个领域词（话续跑 ⊃ 续跑），说明拼过头了，丢弃
    oov = dict(domain)
    for s in salvaged:
        if any(w in s["term"] and w != s["term"] for w in domain):
            continue
        oov.setdefault(s["term"], {"df": s["df"], "hits": s["hits"]})
    terms = list(oov) + [t for t in base if not any(t in o for o in oov)]
    terms = [t for t in terms if not any(t != o and t in o for o in terms)]
    n = len(st.corpus) if st is not None and st.corpus else 0
    strong = set()
    if n:
        strong |= {t for t in domain if domain[t]["df"] > 0}  # 人工确认的业务词：语料里有就算具体
        strong |= {t for t in oov if t not in domain and oov[t]["df"] <= max(1, REL["oov_max_df"] * n)}
        if _lone_term_is_whole_question(query, terms):
            t = terms[0]
            df = oov[t]["df"] if t in oov else int((getattr(st, "df", None) or {}).get(t, 0))
            # 查询本身就是这个词（「占比」）：是关键词查找，常见与否都算数；
            # 词后面还跟着疑问词时（「心跳是什么」）要它足够少见——否则「周末」这种常见词一撞上就算
            if df > 0 and (_query_is_just(query, t) or df <= max(1, REL["lone_max_df"] * n)):
                strong.add(t)
    return terms, oov, strong


def _rare_terms(st, terms, oov):
    """查询里出现在不超过 lone_max_df 的块里的普通检索词（拼回来的业务词另算，见 plan_query 的 strong）。
    这些词全部被一个块命中（「同比 环比」），本身就是强证据——不必再要求向量相似度。"""
    n = len(st.corpus) if st is not None and st.corpus else 0
    df = getattr(st, "df", None) or {}
    if not n:
        return set()
    cap = max(1, REL["lone_max_df"] * n)
    return {t for t in terms if t not in oov and 0 < int(df.get(t, 0)) <= cap}


def _is_specific(term):
    """有辨识度的检索词：4 个字符以上，且不是通用词 / 停用词。
    两三个字母的短串（xx、CP、id）在语料里到处都是，不算——否则「xx yy zz」都能靠撞词进结果；
    test / data / name 这种 4 字母但毫无指向的词也不算。"""
    return len(term) >= 4 and term not in STOPWORDS and term not in GENERIC_TERMS


# 通用词：本身几乎不指向任何具体内容。查询里只有这类词时，命中的一定是语料里到处都有的东西。
# （不能按出现频率判：实测「处理」「信息」「系统」「说明」只出现在 1.5%~2.5% 的块里，和「证据」「审核」这些业务词差不多。）
GENERIC_TERMS = {
    "处理", "信息", "内容", "方式", "相关", "部分", "需要", "支持", "进行", "使用", "提供", "实现", "功能",
    "逻辑", "数据", "配置", "问题", "结果", "情况", "操作", "东西", "事情", "方法", "过程", "目的", "类型",
    "对象", "名称", "变化", "其他", "其它", "上面", "下面", "里面", "外面", "同时", "这里", "那里",
    "系统", "说明", "介绍", "流程", "公司", "方面", "地方", "需求", "业务", "服务", "项目", "模块",
    "平台", "描述", "总结", "备注", "注意", "事项", "原因", "影响", "定义", "概念", "结构", "文档",
    "文件", "接口", "用户", "代码", "版本", "列表", "详情", "测试",
    "test", "tests", "code", "data", "info", "name", "type", "value", "list", "self", "true", "false",
    "null", "none", "import", "export", "return", "class", "const", "string", "number", "object",
}


def _is_discriminative(term):
    """能不能凭这个词找到具体内容。ASCII 词至少 3 个字符（xx / CP / id 这种碎片不算）。"""
    if term in STOPWORDS or term in GENERIC_TERMS:
        return False
    if re.search(r"[A-Za-z0-9_]", term):
        return len(term) >= 3
    return len(term) >= 2


def _too_generic(st, terms):
    """查询里没有任何有辨识度的词：没有检索词（全是「怎么办」这类停用词），或每个词都是通用词。
    这种查询命中的是语料里到处都有的内容，返回什么都像噪声。"""
    return not any(_is_discriminative(t) for t in terms)


# 相关度阈值。用 rag/calibrate_relevance.py 在多个仓库的正/负样本上标定（脚本直接用下面的 judge_candidate）。
REL = {
    "vec_strong": 0.73,    # 纯向量命中（查询词一个都没出现在文本里，纯靠语义）要达到它才算数；无关查询的噪声顶在 0.70~0.72
    "min_vec_len": 12,     # 有效长度不到它的块（纯标题、几个字的注释）不接受纯向量命中
    "short_len": 30,       # 较短的块纯向量命中还要再加 short_extra
    "short_extra": 0.02,
    "lex_terms_free": 3,   # 关键词命中这么多不同的词：本身就是强证据，不看向量
    "lex_vec_min": 0.55,   # 只命中 2 个词时要求的向量相似度（命中 4 字以上有辨识度的词的除外）
    "oov_ratio": 0.15,     # 被拆散的字：至少一个实字有 15% 以上的出现落在拼回来的词里，才算拼出了一个词
    "oov_extend": 0.7,     # 更长的候选还保住七成以上的出现 → 多出来的字也是这个词的一部分（自进 → 自进化）；
                           #「幂等性」只占「幂等」的一部分 → 保留「幂等」
    "oov_max_df": 0.015,   # 拼回来的业务词出现在不超过 1.5% 的块里 → 它单独命中就算数
    "lone_max_df": 0.015,  # 查询只有 1 个词、且它出现在不超过 1.5% 的块里 → 命中它就算数（「心跳」「尾差」「豁免」）
}
VEC_WEAK_MIN = 0.60       # 低于它的纯向量候选直接不进候选集

# 打分权重（自进化系统的候选以 rag_policy.json 覆盖这些值；没有该文件 = 逐字节默认行为）
WEIGHTS = {"bm25": 0.5, "vector": 0.4, "exact": 0.3, "extra_term": 0.06, "strong_term": 0.12}


def _load_policy_overrides():
    """读 rag_policy.json（与 rag_config.json 同目录）覆盖上面的策略常量。
    自进化系统的「候选服务状态」就是对这个文件的替换——改文件不改代码，重启 9998 生效。
    文件不存在 = 默认行为；键不认识 / 类型不对 → 记 WARNING 并忽略该键，绝不因此起不来服务。
    注意：本函数在模块加载早期执行（logger 尚未就绪），一切告警走 sys.stderr。"""
    p = os.path.join(HERE, "rag_policy.json")
    if not os.path.isfile(p):
        return None
    try:
        with open(p, encoding="utf-8-sig") as f:
            pol = json.load(f)
        if not isinstance(pol, dict):
            raise ValueError("顶层必须是对象")
        notes = []
        if isinstance(pol.get("rel"), dict):
            for k, v in pol["rel"].items():
                if k in REL and isinstance(v, (int, float)) and not isinstance(v, bool):
                    REL[k] = v
                else:
                    notes.append(f"rel.{k}")
        if isinstance(pol.get("vec_weak_min"), (int, float)) and not isinstance(pol["vec_weak_min"], bool):
            globals()["VEC_WEAK_MIN"] = pol["vec_weak_min"]
        if isinstance(pol.get("weights"), dict):
            for k, v in pol["weights"].items():
                if k in WEIGHTS and isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
                    WEIGHTS[k] = v
                else:
                    notes.append(f"weights.{k}")
        if isinstance(pol.get("generic_terms_add"), list):
            GENERIC_TERMS.update(str(x) for x in pol["generic_terms_add"])
        if isinstance(pol.get("generic_terms_remove"), list):
            GENERIC_TERMS.difference_update(str(x) for x in pol["generic_terms_remove"])
        if notes:
            print(f"[WARN] rag_policy.json 以下键被忽略: {', '.join(notes)}", file=sys.stderr)
        return pol
    except Exception as e:  # noqa: BLE001 —— 策略文件坏了绝不能挡住服务启动
        print(f"[WARN] rag_policy.json 解析失败，使用内置默认策略: {e}", file=sys.stderr)
        return None


# 出厂默认快照（策略加载前抓取）——测试环境隔离与运行时回滚共用
_POLICY_DEFAULTS = {
    "rel": dict(REL),
    "vec_weak_min": VEC_WEAK_MIN,
    "weights": dict(WEIGHTS),
    "generic_terms": set(GENERIC_TERMS),
}


def reset_policy_defaults():
    """把策略常量恢复为出厂默认（丢弃 rag_policy.json 的覆盖）。
    测试用它隔离部署态策略；自进化回滚用它退回上一基线。幂等。"""
    REL.clear()
    REL.update(_POLICY_DEFAULTS["rel"])
    globals()["VEC_WEAK_MIN"] = _POLICY_DEFAULTS["vec_weak_min"]
    WEIGHTS.clear()
    WEIGHTS.update(_POLICY_DEFAULTS["weights"])
    GENERIC_TERMS.clear()
    GENERIC_TERMS.update(_POLICY_DEFAULTS["generic_terms"])


POLICY_LOADED = _load_policy_overrides()


def judge_candidate(cand, rel=None):
    """判断一个候选块是否「算数」，返回 (算数, 原因)。纯函数，标定脚本和线上检索共用同一套规则。

    cand: {exact, lexical, matched, vector（未知为 None）, chars（有效长度，缺了按 text 现算）, nTerms（查询里的检索词总数）,
          strongTerms（单独命中就算数的词，见 plan_query；缺省为空）, rareTerms（查询里的少见词，见 _rare_terms；缺省为空）}
      - 逐字命中（查询词原样出现在文本里）→ 算数；
      - 关键词命中：命中 1 个有辨识度的词（4 字以上的具体词，或 strongTerms 里的词），或命中 ≥ lex_terms_free 个不同的词 → 算数；
        查询里 ≥ 2 个少见词被这块全部命中（rareTerms）→ 算数；
        查询本身只有 2 个以上的词而这块全都命中了 → 也算数（问什么它都有）；
        否则只命中 2 个词时还要求向量相似度 ≥ lex_vec_min（只碰巧撞上两个通用动词的不算）；
      - 纯向量命中：相似度 ≥ vec_strong，而且块不能太短（短块的相似度不可信）。
    """
    p = rel or REL
    matched = [t for t in (cand.get("matched") or []) if len(t) >= 2]
    strong = cand.get("strongTerms") or ()
    rare = cand.get("rareTerms") or ()
    v = cand.get("vector")
    if cand.get("exact"):
        return True, "exact"
    if cand.get("lexical"):
        if any(_is_specific(t) for t in matched) or any(t in strong for t in matched):
            return True, "specific-term"
        if len(rare) >= 2 and all(t in matched for t in rare):
            return True, "rare-terms"  # 查询里少见的词全部命中（「同比 环比」）：只差向量 0.01 就丢掉是误杀
        if len(matched) >= p["lex_terms_free"]:
            return True, "many-terms"
        n_terms = cand.get("nTerms")
        if isinstance(n_terms, int) and n_terms >= 2 and len(matched) >= n_terms:
            return True, "all-terms"  # 查询里的词全都在这一块里（单字、停用词已经不在检索词里）
        if v is None:
            # 向量取不到（按 id 取回失败 / 向量通道故障）：只能按词法判断，并在响应里说明
            return len(matched) >= 2, "lexical-no-vector"
        if len(matched) >= 2 and v >= p["lex_vec_min"]:
            return True, "terms+vector"
        return False, "lexical-weak"
    if v is None or v < p["vec_strong"]:
        return False, "vector-low"
    n = cand.get("chars")
    if n is None:
        n = _eff_len(cand.get("text") or "")
    if n < p["min_vec_len"]:
        return False, "too-short"
    if n < p["short_len"] and v < p["vec_strong"] + p["short_extra"]:
        return False, "short-low"
    return True, "vector"


def _idf_like(n, df):
    """rank_bm25 的 idf：log((N - df + 0.5) / (df + 0.5))。"""
    return math.log(n - df + 0.5) - math.log(df + 0.5) if 0 < df < n else 0.0


def _bm25_like(st, i, idf, tf):
    """给「子串命中的块」按 BM25Okapi 的同一个公式算分：拼回来的业务词和 BM25 那一路在同一尺度上。"""
    b = st.bm25
    k1 = getattr(b, "k1", 1.5)
    norm = 1 - b.b + b.b * b.doc_len[i] / b.avgdl if getattr(b, "avgdl", 0) else 1.0
    return idf * tf * (k1 + 1) / (tf + k1 * norm)


def _lexical(st, terms, top_k, oov=None, strong=None):
    """逐词 BM25：既算总分，也记录每块命中了哪几个查询词。
    多词查询要求至少命中 2 个词（或命中 1 个足够有辨识度的词）——
    否则只碰上「信息」「处理」这类通用词的块也能拿高分，全是噪声。
    从单字拼回来的业务词（oov，见 plan_query）在 BM25 索引里没有 token：按反查到的子串命中计入，分数按同一个公式算。"""
    if st.bm25 is None or not terms:
        return {}
    oov, strong = oov or {}, strong or set()
    n = len(st.corpus)
    per_term = []
    for t in terms:
        if t in oov:
            hits = sorted(oov[t]["hits"])
            sc = numpy.zeros(n)
            idf = _idf_like(n, len(hits))
            for i in hits:
                if idf > 0:
                    sc[i] = _bm25_like(st, i, idf, st.corpus[i]["text"].count(t))
            per_term.append((t, sc))
        else:
            per_term.append((t, st.bm25.get_scores([t])))
    total = per_term[0][1].copy()
    for _t, sc in per_term[1:]:
        total = total + sc
    ranked = [int(i) for i in (-total).argsort()[: top_k * 4] if total[i] > 0]
    out = {}
    for i in ranked:
        matched = [t for t, sc in per_term if sc[i] > 0]
        if len(matched) < 2 and not any(_is_specific(t) for t in matched) and not any(t in strong for t in matched):
            continue
        raw = float(total[i])
        # 按「绝对强度」饱和归一：raw/(raw+10)。不能按本查询的最高分归一——
        # 那样排第一的 BM25 命中永远是 1.0，哪怕它匹配得很弱。
        out[st.corpus[i]["id"]] = (raw / (raw + LEX_SATURATION), matched)
    return out


_HEAD_CACHE = {"repo": None, "at": 0.0, "commit": None}


def repo_head(repo):
    cfg = next((r for r in CFG["repos"] if r["repo"] == repo), None)
    if cfg is None:
        return None
    now = time.time()
    if _HEAD_CACHE["repo"] == repo and now - _HEAD_CACHE["at"] < HEAD_CACHE_SECONDS:
        return _HEAD_CACHE["commit"]
    commit = head_commit(cfg["worktree"])
    _HEAD_CACHE.update(repo=repo, at=now, commit=commit)
    return commit


def _cosine_to(qv, emb):
    n = float(numpy.linalg.norm(emb))
    qn = float(numpy.linalg.norm(qv))
    if n <= 0 or qn <= 0:
        return 0.0
    return max(0.0, min(1.0, float(numpy.dot(emb, qv)) / (n * qn)))


def _embeddings_for(st, ids):
    """按 id 取回块的向量，返回 ({{id: 向量}}, 错误文本或 None)。
    Chroma 的 get(ids=…) 不保证按请求顺序返回，必须用它自己给的 ids 对齐。"""
    out = {}
    err = None
    for i in range(0, len(ids), 200):
        part = list(ids[i:i + 200])
        try:
            got = st.collection.get(ids=part, include=["embeddings"])
        except Exception as e:  # noqa: BLE001 —— 失败不能吞：这些块只能退回「只看词法」的判断，要在响应里说明
            err = err or str(e)
            continue
        embs = got.get("embeddings")
        if embs is None:
            err = err or "embeddings 为空"
            continue
        for cid, e in zip(got.get("ids") or [], numpy.asarray(embs)):
            out[cid] = e
    return out, err


def _hybrid_search(st, query, top_k, raw=False, rel=None):
    """混合检索。返回 (results, vec_error, terms)。相关度规则见 judge_candidate。
    raw=True 时不做任何过滤，把两路候选、真实分数和判定结果都返回（标定阈值用）。"""
    p = rel or REL
    terms, oov, strong = plan_query(query, st)
    rare = _rare_terms(st, terms, oov)
    generic = _too_generic(st, terms)
    if generic and not raw:
        # 全是通用词/疑问词：返回什么都像噪声，如实返回空（note 由 search() 给出）
        return [], None, terms
    lex = _lexical(st, terms, top_k, oov, strong)

    vec, vec_error, qv = {}, None, None
    try:
        qv = numpy.asarray(embed([query])[0], dtype=float)
        res = st.collection.query(query_embeddings=[qv.tolist()], n_results=min(top_k * 3, len(st.corpus)))
        for cid, dist in zip(res.get("ids", [[]])[0], res.get("distances", [[]])[0]):
            vec[cid] = max(0.0, min(1.0, 1.0 - float(dist)))
        # 关键词命中但没进向量候选的块：没有真实相似度就没法判断「是不是只撞了词」。
        # 旧版把它们当成 v=0，既不敢用又没法过滤；这里按 id 取回向量补算出来。
        missing = [cid for cid in lex if cid not in vec]
        if missing:
            got, err = _embeddings_for(st, missing)
            for cid, e in got.items():
                vec[cid] = _cosine_to(qv, e)
            if err:
                vec_error = "部分关键词命中的块取不到向量，只能按词法判断：" + err
    except Exception as e:  # noqa: BLE001
        vec_error = str(e)

    # 排序分：BM25 归一分（0~1）×0.5 + 向量相似度（0~1）×0.4 + 逐字命中 +0.3 + 每多命中一个不同的词 +0.06。
    # 最后一项让「命中 4 个词」的块排在「只碰上 2 个通用动词」的块前面
    # （旧版 RRF 每路最多 0.016，被 BM25 加权项完全压过，向量通道等于没有）。
    ql = query.strip().lower()
    scored = []
    for cid in set(lex) | set(vec):
        idx = st.id_to_idx.get(cid)
        if idx is None:
            continue
        d = st.corpus[idx]
        exact = bool(ql) and ql in d["text"].lower()
        l, matched = lex.get(cid, (0.0, []))
        v = vec.get(cid)
        has_lex = cid in lex
        chars = _eff_len(d["text"])
        strong_hit, why = judge_candidate({"exact": exact, "lexical": has_lex, "matched": matched, "vector": v, "chars": chars,
                                           "nTerms": len(terms), "strongTerms": strong, "rareTerms": rare}, p)
        if not raw and not has_lex and not exact and (v is None or v < VEC_WEAK_MIN):
            continue  # 纯向量且相似度很低：不进候选集
        n = sum(1 for t in matched if len(t) >= 2)
        # 最后一项之外再加：命中「单独命中就算数」的具体词，每个 +0.12 ——
        # 「候选补丁是怎么去重的」里，只撞上「候选 / 补丁」两个常见词的块不该排在真正讲到「去重」的块前面
        s = (WEIGHTS["bm25"] * l + WEIGHTS["vector"] * (v or 0.0) + (WEIGHTS["exact"] if exact else 0.0)
             + WEIGHTS["extra_term"] * max(0, n - 2)
             + WEIGHTS["strong_term"] * sum(1 for t in matched if t in strong))
        scored.append((s, d, l, v, exact, matched, strong_hit, has_lex, why, chars))
    scored.sort(key=lambda x: -x[0])
    if raw:
        results = []
        for s, d, l, v, exact, matched, strong_hit, has_lex, why, chars in scored[: top_k * 3]:
            r = dict(_brief(d), score=round(s, 5), bm25=round(l, 4), lexical=has_lex, chars=chars, nTerms=len(terms))
            r["vector"] = round(v, 4) if v is not None else None
            r["matchedTerms"] = matched
            r["strongTerms"] = sorted(strong)  # 标定脚本回放 judge_candidate 时要原样带回去
            r["rareTerms"] = sorted(rare)
            r["exact"] = exact
            r["strong"] = strong_hit
            r["why"] = why
            results.append(r)
        return results, vec_error, terms
    # 先过滤「算数的」，再取前 top_k 条。
    # （旧版先按综合分截到 top_k 再过滤：弱候选带着 BM25 分挤在前面，把排在后面的强命中挤掉了——
    #   实测有 11 条业务查询因此返回不足 10 条。）
    results = []
    for s, d, l, v, exact, matched, strong_hit, has_lex, why, chars in scored:
        if not strong_hit:
            continue
        r = dict(_brief(d), score=round(s, 5), bm25=round(l, 4))
        if v is not None:
            r["vector"] = round(v, 4)
        if exact:
            r["exact"] = True
        if matched:
            r["matchedTerms"] = matched
        results.append(r)
        if len(results) >= top_k:
            break
    return results, vec_error, terms


def search(repo, query, top_k=10, mode="hybrid", raw=False):
    """返回 (http_status, payload)。raw=True：不过滤，返回两路候选与真实分数（标定阈值用）。"""
    if not repo_ready(repo):
        return 503, {"error": f"repo {repo} 的语料还在加载（通常 1~2 分钟），稍后重试同一条查询，不要换词",
                     "repo": repo, "loading": True}
    with STATE_LOCK:
        st = STATE["repos"].get(repo)
    if not st.corpus:
        return 200, {"repo": repo, "query": query, "count": 0, "results": [],
                     "note": "该仓库的中文语料为空（仓库里可能确实没有含中文的文档/注释，或尚未完成首次摄取）"}
    try:
        top_k = int(top_k if top_k is not None and top_k != "" else 10)
    except (TypeError, ValueError):
        top_k = 10
    top_k = max(1, min(top_k, 50))
    base = (load_state().get(repo) or {}).get("commit")
    head = repo_head(repo)
    # 还没有基线（从没摄取过）也算落后：这时库里的内容不可信
    freshness = {"baseline": base, "head": head, "stale": bool(head and head != base)}
    if mode == "exact":
        hits = _exact_search(st, query, top_k)
        return 200, {"repo": repo, "query": query, "mode": "exact", "count": len(hits), "results": hits,
                     "freshness": freshness}
    results, vec_error, terms = _hybrid_search(st, query, top_k, raw=raw)
    payload = {"repo": repo, "query": query, "mode": "hybrid", "count": len(results), "results": results,
               "terms": terms, "freshness": freshness}
    if raw:
        payload["raw"] = True
        payload["tooGeneric"] = _too_generic(st, terms)
        payload["thresholds"] = dict(REL)
    if not results:
        payload["note"] = (
            "查询词里没有可用于检索的词（只有「处理」「信息」这类通用词、疑问词，或语料里也没出现过的字）："
            "请加上业务里的具体词——术语、功能名、报错文案、函数名——再查；要逐字搜原文用 mode=exact 或 /grep。"
            if _too_generic(st, terms) else
            "没有足够相关的结果（关键词命中与向量相似度都低于下限）——这通常说明语料里确实没有，"
            "不要把无关内容当成答案；也可以换用业务里的原词（术语、报错文案、函数名）再查一次")
    if vec_error:
        payload["vectorError"] = vec_error  # 向量通道失败 / 部分块取不到向量时如实告知
    return 200, payload


# ---------------------------------------------------------------- HTTP
_PCT_RE = re.compile(rb"%([0-9A-Fa-f]{2})")
# 出现任何一个就说明请求来自浏览器页面（与 9999 守护进程的 isBrowserRequest 同一份判定）
BROWSER_HEADERS = ("origin", "sec-fetch-site", "sec-fetch-mode", "sec-fetch-dest", "sec-fetch-user")
# /rag/health 里要报告「从哪来」的配置项（只报告 env / file / missing，不带值）
SECRET_KEYS = ("GITNEXUS_EMBEDDING_API_KEY", "RAG_MYSQL_PASSWORD", "RAG_MYSQL_USER",
               "GITNEXUS_EMBEDDING_URL", "GITNEXUS_EMBEDDING_MODEL", "GITNEXUS_EMBEDDING_DIMS")
_LOOPBACK_HOST = re.compile(r"^(127\.0\.0\.1|localhost|\[::1\])(:\d+)?$", re.I)


def decode_qs(raw):
    """查询参数解码。http.server 把请求行按 latin-1 解码，所以先还原原始字节，
    再依次尝试 UTF-8 / GB18030（Git Bash 的 curl 会直接发 GBK 裸字节）。"""
    if raw is None:
        return ""
    try:
        b = raw.encode("latin-1", "replace")
    except Exception:
        b = raw.encode("utf-8", "replace")
    # 先把 + 换成空格，再解百分号编码：否则 %2B（真正的加号）会被错误地解成空格
    b = b.replace(b"+", b" ")
    if b"%" in b:
        b = _PCT_RE.sub(lambda m: bytes([int(m.group(1), 16)]), b)
    for enc in ("utf-8", "gb18030"):
        try:
            return b.decode(enc)
        except UnicodeDecodeError:
            continue
    return b.decode("utf-8", "replace")


def parse_query(qs):
    out = {}
    for part in (qs or "").split("&"):
        if not part:
            continue
        k, sep, v = part.partition("=")
        out[decode_qs(k)] = decode_qs(v) if sep else ""
    return out


def read_json(req):
    try:
        length = int(req.headers.get("Content-Length") or 0)
    except ValueError:
        return None, (400, {"error": "非法 Content-Length"})
    if length <= 0:
        return {}, None
    if length > 5 * 1024 * 1024:
        return None, (413, {"error": "请求体过大"})
    try:
        data = json.loads(req.rfile.read(length).decode("utf-8"))
    except Exception:
        return None, (400, {"error": "body 不是合法 JSON"})
    if not isinstance(data, dict):
        return None, (400, {"error": "body 必须是 JSON 对象"})
    return data, None


class Handler(BaseHTTPRequestHandler):
    timeout = 60  # 空连接不再无限占用线程

    def log_message(self, *args):  # 关闭默认访问日志
        pass

    def _send(self, code, obj):
        try:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except Exception:
            pass  # 客户端已断开

    def _local_only(self):
        """只接受本机回环地址的直接调用：Host 不是回环（DNS 重绑定）、Origin 来自非回环站点（网页脚本）、
        Sec-Fetch-Site 跨站 → 拒绝。9999 那层已有同样的检查，这里是 9998 被直接访问时的兜底。"""
        h = self.headers
        host = (h.get("Host") or "").strip().lower()
        origin = h.get("Origin")
        site = h.get("Sec-Fetch-Site")
        if host and not _LOOPBACK_HOST.match(host):
            return False
        if origin:
            try:
                if not _LOOPBACK_HOST.match(urlparse(origin).netloc):
                    return False
            except Exception:
                return False
        # 浏览器对跨站请求会带 cross-site；同站不同端口的本机页面（如 localhost:5173 的前端）是 same-site，放行
        if site == "cross-site":
            return False
        return True

    def _dispatch(self):
        if not self._local_only():
            return 403, {"error": "只接受本机回环地址的直接调用（拒绝来自网页脚本或非回环 Host 的请求）"}
        if self.command == "POST" and any(h in self.headers for h in BROWSER_HEADERS):
            # 带 Origin / Sec-Fetch-* 的请求来自浏览器页面。本机的 localhost 页面能通过上面的回环检查，
            # 而一个 text/plain 的表单就能拼出 {"force":true} 触发全库重嵌入——写接口只给脚本 / 命令行用。
            # 判定和 9999 守护进程的 isBrowserRequest 一致：除了 Origin，Sec-Fetch-* 任何一个出现都算浏览器
            # （真实浏览器发的 POST 一定带 Origin；curl 之类的脚本不会带这些头）。
            return 403, {"error": "写接口只接受脚本 / 命令行直接调用，不接受来自浏览器页面的请求"}
        u = urlparse(self.path)
        q = parse_query(u.query)
        path, method = u.path, self.command
        names = [r["repo"] for r in CFG["repos"]]

        if method == "GET" and path == "/rag/health":
            with STATE_LOCK:
                loading = STATE["loading"]
                counts = {k: len(v.corpus) for k, v in STATE["repos"].items()}
            not_ready = [r["repo"] for r in CFG["repos"] if r["repo"] not in counts]
            # 有仓库没加载成功时 ok 必须是 false：旧版只看 loading，加载失败的仓库一直回 503，健康检查却报 ok
            return 200, {"ok": not loading and not not_ready, "loading": loading, "repos": counts,
                         "ready": sorted(counts.keys()), "notReady": not_ready,
                         # 换 key / 换向量模型之后核对「服务实际在用什么」：模型和维度是明文，密钥只报来源不报值
                         "embedding": {"model": CFG["embedding"].get("model"), "dims": CFG["embedding"]["dims"]},
                         "config": {"secrets": envfill.sources_of(SECRET_KEYS)}}

        if method == "GET" and path == "/rag/repos":
            return 200, {"repos": names}

        if method == "GET" and path == "/rag/state":
            with STATE_LOCK:
                return 200, {"loading": STATE["loading"], "state": load_state(),
                             "corpus": {k: len(v.corpus) for k, v in STATE["repos"].items()},
                             "ingest": dict(STATE["ingest"])}

        if method == "GET" and path == "/rag/stats":
            # 每个仓库在内存语料里的块数、文件数、kind 分布（只读；用来核对元数据是否齐全）
            out = {}
            wanted = [t for t in q.get("terms", "").split(",") if t.strip()]
            with STATE_LOCK:
                loading = STATE["loading"]
                for repo, st in STATE["repos"].items():
                    kinds = {}
                    files = set()
                    for d in st.corpus:
                        k = d.get("kind") or "(none)"
                        kinds[k] = kinds.get(k, 0) + 1
                        files.add(d.get("file"))
                    entry = {"chunks": len(st.corpus), "files": len(files), "kinds": kinds}
                    if getattr(st, "df", None):
                        top = sorted(st.df.items(), key=lambda kv: -kv[1])[:40]
                        entry["topTerms"] = [{"term": t, "df": n, "ratio": round(n / max(1, len(st.corpus)), 4)} for t, n in top]
                        if wanted:  # 指定词的文档频率（标定「笼统查询」的阈值用）
                            entry["df"] = {t: {"df": st.df.get(t, 0), "ratio": round(st.df.get(t, 0) / max(1, len(st.corpus)), 4)}
                                           for t in wanted if st.df.get(t)}
                    out[repo] = entry
            return 200, {"loading": loading, "repos": out}

        if method == "GET" and path == "/rag/search":
            repo, query = q.get("repo", ""), q.get("q", "")
            if not repo or not query.strip():
                return 400, {"error": "缺少 repo 或 q（repo 用索引别名，如 repo_demo）"}
            if repo not in names:
                return 404, {"error": f"未知 repo {repo}", "repos": names}
            try:
                top_k = int(q.get("top_k", "10"))
            except ValueError:
                top_k = 10
            return search(repo, query.strip(), top_k, q.get("mode", "hybrid"), raw=q.get("raw") == "1")

        if method == "POST" and path == "/rag/ingest":
            body, err = read_json(self)
            if err:
                return err
            force = body.get("force") is True
            if body.get("all") is True:
                targets = list(CFG["repos"])
            elif body.get("repo"):
                targets = [r for r in CFG["repos"] if r["repo"] == body["repo"]]
                if not targets:
                    return 404, {"error": f"未知 repo {body['repo']}", "repos": names}
            else:
                return 400, {"error": '需要指定 {"repo": "<索引别名>"} 或 {"all": true}（空请求体不会摄取全部）'}
            started, busy = [], []
            for r in targets:
                # 「已在跑 / 已排队」在锁内判定并占位，避免两个几乎同时到达的请求都回「已启动」
                with STATE_LOCK:
                    running = ((STATE["ingest"].get(r["repo"]) or {}).get("status") == "running"
                               or r["repo"] in _PENDING)
                    if not running:
                        _PENDING.add(r["repo"])
                if running:
                    busy.append(r["repo"])
                    continue
                threading.Thread(target=_start_ingest, args=(r, force), daemon=True).start()
                started.append(r["repo"])
            return 202, {"started": started, "busy": busy, "force": force}

        return 404, {"error": "not found",
                     "endpoints": ["GET /rag/health", "GET /rag/repos", "GET /rag/state", "GET /rag/stats[?terms=a,b]",
                                   "GET /rag/search?repo=&q=&top_k=&mode=hybrid|exact&raw=1",
                                   "POST /rag/ingest {repo|all, force?}"]}

    def _handle(self):
        try:
            code, payload = self._dispatch()
        except Exception as e:  # noqa: BLE001 —— 任何异常都要有 HTTP 响应，不能直接断连
            LOG.error("handler error: %s", e, exc_info=True)
            code, payload = 500, {"error": str(e)}
        self._send(code, payload)

    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle()

    def _reject(self):
        # 不支持的方法要回 JSON（默认实现会回一段 HTML 501）
        self._send(405, {"error": f"不支持的方法 {self.command}"})

    do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = _reject

    def send_error(self, code, message=None, explain=None):
        """标准库默认回一段 HTML（未知方法 501、请求行语法错 400 等）。这里统一回 JSON。"""
        self.close_connection = True
        self._send(code, {"error": ("%d %s" % (code, message or "")).strip(), "detail": explain or None})


def _start_ingest(repo_cfg, force):
    with STATE_LOCK:
        _PENDING.discard(repo_cfg["repo"])
    ingest_repo(repo_cfg, force)


def main():
    _init_logging()
    try:
        init_db()
    except Exception as e:  # noqa: BLE001
        LOG.warning("MySQL 不可用：元数据写入降级为尽力而为，检索不受影响（%s）", e)
    # Windows 上 HTTPServer 默认开 SO_REUSEADDR，第二个进程能绑定同一个端口并打开同一个 Chroma 目录；
    # 这里关掉它，重复启动会在 bind 时直接失败。
    ThreadingHTTPServer.allow_reuse_address = False
    host, port = CFG.get("host", "127.0.0.1"), int(CFG.get("port", 9998))
    if not _LOOPBACK_HOST.match(host):
        # 这是一个无鉴权、能触发写库的本机服务：只允许绑回环地址（配置里写别的地址直接拒绝启动）
        LOG.error("host 必须是回环地址（127.0.0.1 / localhost / ::1），收到 %r，拒绝启动", host)
        sys.exit(2)
    server = ThreadingHTTPServer((host, port), Handler)
    client()  # 在主线程里（单线程）把 Chroma 客户端建好，之后任何线程拿到的都是同一个实例
    ensure_embedding_tag()  # 换过向量模型 / 维度：先清掉对不上的向量库，再加载
    LOG.info("RAG server listening on http://%s:%s，开始加载语料...（向量模型 %s / %d 维，密钥来源 %s）", host, port,
             CFG["embedding"].get("model"), CFG["embedding"]["dims"],
             ", ".join("%s=%s" % kv for kv in sorted(envfill.sources_of(SECRET_KEYS).items())))
    threading.Thread(target=load_all, daemon=True).start()
    threading.Thread(target=retry_loop, daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
