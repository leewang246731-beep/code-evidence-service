# -*- coding: utf-8 -*-
"""RAG 服务的单元测试（不联网、不连 Chroma/MySQL）。
运行：D:\\chromadb_env\\Scripts\\python.exe -m unittest test_rag -v
"""
import os
import shutil
import sys
import tempfile
import unittest
import unittest.mock

import numpy

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

# rag_server 在模块级加载 rag_config.json（部署机上才有）。
# 在未部署环境（例如刚解压的交付包）里，整模块优雅跳过，而不是报 import error。
if not os.path.exists(os.path.join(HERE, "rag_config.json")):
    raise unittest.SkipTest(
        "rag_config.json 不存在（本环境尚未部署 RAG 服务）；"
        "复制 config/rag_config.example.json 为 rag_config.json（或跑一次 install/install.mjs）后再运行完整测试"
    )

import rag_server as R  # noqa: E402
from py_extract import extract_python_spans, spans_from_lines  # noqa: E402


def write(dirname, name, text):
    p = os.path.join(dirname, name)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write(text)
    return p


class ExtractPython(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)

    def test_list_and_dict_strings_are_not_docstrings(self):
        p = write(self.d, "a.py", 'X = [\n    "共同表述",\n    "共同表述",\n]\n\n\ndef f():\n    """真正的文档字符串"""\n    return {"k": "字典值中文"}\n')
        spans = extract_python_spans(p)
        self.assertEqual([s[0] for s in spans], ["真正的文档字符串"])
        self.assertEqual(spans[0][1], 8)
        self.assertEqual(spans[0][2], "docstring")

    def test_indented_comment_and_hash_inside_string(self):
        p = write(self.d, "b.py", 'class C:\n    def m(self):\n        # 缩进的中文注释\n        s = "字符串里的 # 不是注释"\n        return s\n')
        spans = extract_python_spans(p)
        self.assertEqual([(s[0], s[1], s[2]) for s in spans], [("缩进的中文注释", 3, "comment")])

    def test_single_line_docstring_does_not_desync(self):
        p = write(self.d, "c.py", 'def a():\n    """单行文档A"""\n    return 1\n\n\ndef b():\n    """单行文档B"""\n    code = "x"\n')
        spans = extract_python_spans(p)
        self.assertEqual([(s[0], s[1]) for s in spans], [("单行文档A", 2), ("单行文档B", 7)])

    def test_multiline_docstring_lines_map_to_source(self):
        p = write(self.d, "d.py", 'def f():\n    """第一行\n    第二行\n    第三行\n    """\n')
        spans = extract_python_spans(p)
        self.assertEqual(len(spans), 1)
        self.assertEqual(spans[0][1], 2)  # 指向 docstring 起始行

    def test_no_ids_duplicated_and_lines_correct(self):
        p = write(self.d, "e.py", 'def f():\n    """文档"""\n    # 注释一\n    # 注释二\n    return [\n        "数据一",\n        "数据二",\n    ]\n')
        spans = extract_python_spans(p)
        ids = [R.chunk_id("r", "b", "e.py", ln, t) for t, ln, _ in spans]
        self.assertEqual(len(ids), len(set(ids)))
        with open(p, encoding="utf-8") as fh:
            lines = fh.read().split("\n")
        for text, ln, _kind in spans:
            self.assertIn(text.split(" ")[0][:4], lines[ln - 1])

    def test_syntax_error_falls_back_to_comments(self):
        p = write(self.d, "f.py", "def broken(:\n    # 仍然能抽到的中文注释\n")
        spans = extract_python_spans(p)
        self.assertEqual([s[0] for s in spans], ["仍然能抽到的中文注释"])


class SpansFromLines(unittest.TestCase):
    def test_gap_breaks_block(self):
        self.assertEqual(spans_from_lines([(10, "第一段说明"), (11, "续"), (50, "第二段说明")], "docstring"),
                         [("第一段说明 续", 10, "docstring"), ("第二段说明", 50, "docstring")])

    def test_long_block_is_split_with_own_start_lines(self):
        numbered = [(5, "甲" * 150), (6, "乙" * 150), (7, "丙" * 150)]
        spans = spans_from_lines(numbered, "text")
        self.assertGreater(len(spans), 1)
        for text, ln, _ in spans:
            self.assertLessEqual(len(text), 400)
            self.assertEqual(text[0], {5: "甲", 6: "乙", 7: "丙"}[ln])  # 每块指向自己真正开始的行

    def test_chinese_only(self):
        self.assertEqual(spans_from_lines([(1, "english only")], "text"), [])


class OtherExtractors(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)

    def test_js_indented_comments(self):
        p = write(self.d, "x.js", 'function f() {\n  // 缩进的中文注释\n  /* 块注释\n     第二行 */\n  const s = "// 字符串里的不是注释";\n}\n')
        spans = R.extract_spans(p, "x.js")
        texts = [s[0] for s in spans]
        self.assertIn("缩进的中文注释", texts)
        self.assertTrue(any("块注释" in t and "第二行" in t for t in texts))
        self.assertFalse(any("字符串里的不是注释" in t for t in texts))

    def test_text_heading_merges_into_next_paragraph(self):
        p = write(self.d, "a.md", "# 标题\n\n第一段第一行\n第一段第二行\n\n第二段\n")
        spans = R.extract_spans(p, "a.md")
        # 纯标题不再单独成块：并进下一段，块从标题那一行开始
        self.assertEqual([(s[1], s[2]) for s in spans], [(1, "text"), (6, "text")])
        self.assertTrue(spans[0][0].startswith("# 标题 第一段第一行"))

    def test_text_heading_chain_and_trailing_heading(self):
        p = write(self.d, "b.md", "## 一级\n\n### 二级\n\n正文内容在这里\n\n## 文末孤立标题\n")
        spans = R.extract_spans(p, "b.md")
        self.assertEqual([(s[1], s[0]) for s in spans], [(1, "## 一级 ### 二级 正文内容在这里")])  # 连续标题并到最后一段正文；孤立标题丢弃

    def test_text_separator_lines_are_dropped(self):
        p = write(self.d, "c.py", "# --------------------------------\n# 中文说明一\n# ================================\n#\n# 中文说明二\n")
        spans = extract_python_spans(p)
        self.assertEqual([s[0] for s in spans], ["中文说明一 中文说明二"])  # 两条说明之间只隔着分隔线
        self.assertEqual(spans[0][1], 2)  # 块从真正的文字开始，不是分隔线那一行

    def test_split_and_chunk_id_unique(self):
        items = R.extract_items("repo", "branch", self.d)
        self.assertEqual(len(items), len({it[0] for it in items}))


class DecodeAndSearch(unittest.TestCase):
    def test_decode_qs_gbk_and_utf8(self):
        gbk = "工单".encode("gbk")
        self.assertEqual(R.decode_qs(gbk.decode("latin-1")), "工单")          # 裸字节
        self.assertEqual(R.decode_qs("".join("%%%02X" % b for b in gbk)), "工单")  # 百分号编码
        self.assertEqual(R.decode_qs("工单".encode("utf-8").decode("latin-1")), "工单")
        self.assertEqual(R.decode_qs("a+b"), "a b")

    def test_parse_query(self):
        self.assertEqual(R.parse_query("repo=x&q=%E5%B7%A5%E5%8D%95&k"), {"repo": "x", "q": "工单", "k": ""})

    def test_exact_search(self):
        class S:
            corpus = [{"id": "1", "repo": "r", "branch": "b", "file": "a.py", "line": 3, "kind": "comment", "text": "这里是 报错文案 哦"},
                      {"id": "2", "repo": "r", "branch": "b", "file": "b.py", "line": 9, "kind": "text", "text": "无关内容"}]
        hits = R._exact_search(S, "报错文案", 10)
        self.assertEqual([(h["file"], h["line"]) for h in hits], [("a.py", 3)])

    def test_hybrid_weighting_lets_vector_hits_compete(self):
        """向量通道要能跟 BM25 竞争：BM25 为 0 但向量相似的块，不应被 BM25 很低的块压过。"""
        class Coll:
            def query(self, **kw):
                return {"ids": [["vec_only"]], "distances": [[0.2]]}
        class S:
            collection = Coll()
            corpus = [{"id": "lex_weak", "repo": "r", "branch": "b", "file": "a.py", "line": 1, "kind": "text",
                       "text": "只是碰巧有一个查询词的一段比较长的文字，关键词分很低"},
                      {"id": "vec_only", "repo": "r", "branch": "b", "file": "b.py", "line": 2, "kind": "text",
                       "text": "语义上确实相关的一段足够长的文字内容，可以凭向量相似度单独成立"}]
            id_to_idx = {"lex_weak": 0, "vec_only": 1}
            class bm25:
                @staticmethod
                def get_scores(q):
                    return numpy.array([0.05, 0.0])
        orig = R.embed
        R.embed = lambda texts: [[0.0] * 4]
        try:
            results, err, _terms = R._hybrid_search(S, "查询", 10)
        finally:
            R.embed = orig
        self.assertIsNone(err)
        self.assertEqual(results[0]["file"], "b.py")


class FakeColl:
    """iter_pages 的最小替身：验证分页读取而不是一次性整库 get。"""
    def __init__(self, n):
        self.n = n
        self.max_limit_seen = 0

    def get(self, include=None, limit=None, offset=None):
        self.max_limit_seen = max(self.max_limit_seen, limit or 10 ** 9)
        ids = ["c%d" % i for i in range(offset or 0, min((offset or 0) + (limit or self.n), self.n))]
        return {"ids": ids, "documents": ["d"] * len(ids), "metadatas": [None] * len(ids)}


class Paging(unittest.TestCase):
    def test_all_ids_pages_through_large_collection(self):
        old = R.PAGE
        R.PAGE = 7
        try:
            coll = FakeColl(23)
            self.assertEqual(len(R.all_ids(coll)), 23)
            self.assertEqual(coll.max_limit_seen, 7)  # 从不一次取整库
        finally:
            R.PAGE = old


class ClientSingleton(unittest.TestCase):
    def test_concurrent_first_calls_create_exactly_one_client(self):
        """启动瞬间多个线程同时要客户端：只能创建一个（无锁时同一目录被并发打开，Chroma 会报错）。"""
        import threading
        import time

        created = []
        real = R.chromadb.PersistentClient

        class Fake:
            def __init__(self, path=None):
                created.append(path)
                time.sleep(0.05)  # 放大竞态窗口

        old = R._client
        R._client = None
        R.chromadb.PersistentClient = lambda path=None: Fake()
        try:
            got = []
            threads = [threading.Thread(target=lambda: got.append(R.client())) for _ in range(20)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        finally:
            R.chromadb.PersistentClient = real
            R._client = old
        self.assertEqual(len(created), 1)
        self.assertTrue(all(g is got[0] for g in got))


class RelevanceRules(unittest.TestCase):
    """相关度规则：停用词、多词命中要求、弱结果返回空。"""

    class FakeBm25:
        def __init__(self, table):
            self.table = table  # {term: [每个文档的分]}

        def get_scores(self, tokens):
            return numpy.array(self.table.get(tokens[0], [0.0] * self.n))

    def _state(self, table, dists, corpus):
        st = type("S", (), {})()
        st.bm25 = self.FakeBm25(table)
        st.bm25.n = len(corpus)
        base = {"repo": "r", "branch": "b", "kind": "text", "file": "a.py", "line": 1}
        st.corpus = [dict(base, **c, id="c%d" % i) for i, c in enumerate(corpus)]
        st.id_to_idx = {d["id"]: i for i, d in enumerate(st.corpus)}

        class Coll:
            def query(self, **kw):
                return {"ids": [[d["id"] for d in st.corpus]], "distances": [dists]}
        st.collection = Coll()
        return st

    def _run(self, st, query):
        orig = R.embed
        R.embed = lambda texts: [[0.0] * 4]
        try:
            return R._hybrid_search(st, query, 10)
        finally:
            R.embed = orig

    def test_stopwords_removed_and_single_generic_term_is_not_enough(self):
        terms = R._query_terms("隐私信息泄露怎么处理")
        self.assertNotIn("怎么", terms)
        self.assertTrue({"隐私", "泄露"} <= set(terms))
        # 文档 0 只命中通用词「处理」；文档 1 命中「隐私」「泄露」两个词
        st = self._state({"隐私": [0, 9.0, 0], "泄露": [0, 9.0, 0], "处理": [8.0, 0, 0]},
                         [0.5, 0.3, 0.5],  # 只有文档 1 的向量相似度达到 0.7
                         [{"text": "如何处理异常"}, {"text": "隐私信息泄露的防护"}, {"text": "无关"}])
        results, _err, _terms = self._run(st, "隐私信息泄露怎么处理")
        self.assertEqual([r["text"][:6] for r in results], ["隐私信息泄露"])
        self.assertEqual(sorted(results[0]["matchedTerms"]), ["泄露", "隐私"])

    def test_one_specific_identifier_term_is_enough(self):
        st = self._state({"lite_acceptance": [0, 9.0], "报错": [0, 0]},
                         [0.5, 0.3],
                         [{"text": "别的"}, {"text": "lite_acceptance 的入口"}])
        results, _err, _terms = self._run(st, "lite_acceptance 报错")
        self.assertEqual(len(results), 1)

    def test_all_weak_vector_only_returns_empty(self):
        st = self._state({}, [0.37, 0.38, 0.39], [{"text": "甲"}, {"text": "乙"}, {"text": "丙"}])  # 相似度 0.61~0.63
        results, _err, _terms = self._run(st, "量子色动力学泡茶壶")
        self.assertEqual(results, [])

    def test_strong_vector_hit_without_lexical_support_is_kept(self):
        long_text = "语义上确实相关的一段足够长的文字内容，可以凭向量相似度单独成立"
        st = self._state({}, [0.25, 0.5], [{"text": long_text}, {"text": "无关"}])  # 0.75 / 0.5
        results, _err, _terms = self._run(st, "换个说法的查询")
        self.assertEqual(len(results), 1)
        self.assertNotIn("weak", results[0])
        self.assertEqual(results[0].get("why"), None)  # 对外结果不带内部判定字段

    def test_short_chunk_cannot_pass_on_vector_alone(self):
        # 真实案例：「失败怎么办」搜出「失败不重拉」0.82、「迟到的失败」0.78。短块的向量相似度不可信
        st = self._state({}, [0.18, 0.22, 0.25],
                         [{"text": "失败不重拉"}, {"text": "迟到的失败"}, {"text": "一段足够长的文字，讲的是失败之后怎么重试与兜底的处理方式"}])
        results, _err, _terms = self._run(st, "失败怎么办")
        self.assertEqual([r["text"][:4] for r in results], ["一段足够"])


class JudgeCandidate(unittest.TestCase):
    def setUp(self):
        R.reset_policy_defaults()  # 部署态 rag_policy.json 不影响断言默认阈值的测试
    """相关度判定（纯函数，线上检索与标定脚本共用）。"""

    def test_lexical_rules(self):
        J = R.judge_candidate
        self.assertEqual(J({"exact": True, "lexical": False, "matched": [], "vector": 0.1})[0], True)
        # 只命中 2 个词：还要向量 ≥ 0.55
        self.assertEqual(J({"lexical": True, "matched": ["严重", "校准"], "vector": 0.56}), (True, "terms+vector"))
        self.assertEqual(J({"lexical": True, "matched": ["严重", "校准"], "vector": 0.50}), (False, "lexical-weak"))
        # 命中 ≥3 个不同的词：不看向量（真实案例：质控仓库「表格合计尾差怎么豁免」0.528 被旧下限误杀）
        self.assertEqual(J({"lexical": True, "matched": ["表格", "合计", "尾差", "豁免"], "vector": 0.528}), (True, "many-terms"))
        self.assertEqual(J({"lexical": True, "matched": ["免责", "声明", "截断"], "vector": 0.45}), (True, "many-terms"))
        # 命中 1 个有辨识度的词
        self.assertEqual(J({"lexical": True, "matched": ["lite_acceptance"], "vector": 0.30}), (True, "specific-term"))
        self.assertEqual(J({"lexical": True, "matched": ["merge"], "vector": 0.30}), (True, "specific-term"))  # 5 个字母的标识符
        # test / data 虽然有 4 个字母，但是通用词，不算有辨识度
        self.assertEqual(J({"lexical": True, "matched": ["test"], "vector": 0.90}), (False, "lexical-weak"))
        self.assertFalse(R._is_specific("test"))
        self.assertFalse(R._is_specific("data"))
        self.assertFalse(R._is_specific("xx"))
        self.assertTrue(R._is_specific("running"))
        # 向量取不到：退回只看词法
        self.assertEqual(J({"lexical": True, "matched": ["严重", "校准"], "vector": None}), (True, "lexical-no-vector"))
        self.assertEqual(J({"lexical": True, "matched": ["严重"], "vector": None})[0], False)
        # 查询里只有 2 个以上的词、这块全都命中了：问什么它都有，不看向量
        # （真实案例：「段级对齐是怎么做的」的 2 个词都在的那一块，向量只有 0.51）
        self.assertEqual(J({"lexical": True, "matched": ["段级", "对齐"], "vector": 0.51, "nTerms": 2}), (True, "all-terms"))
        self.assertEqual(J({"lexical": True, "matched": ["段级", "对齐"], "vector": 0.51, "nTerms": 3})[0], False)
        self.assertEqual(J({"lexical": True, "matched": ["失败"], "vector": 0.9, "nTerms": 1})[0], False, "只有 1 个词的查询不适用：否则「失败怎么办」会把所有含「失败」的块都放进来")

    def test_vector_only_rules(self):
        J = R.judge_candidate
        self.assertEqual(J({"lexical": False, "matched": [], "vector": 0.82, "chars": 5}), (False, "too-short"))
        self.assertEqual(J({"lexical": False, "matched": [], "vector": 0.74, "chars": 20}), (False, "short-low"))
        self.assertEqual(J({"lexical": False, "matched": [], "vector": 0.76, "chars": 20}), (True, "vector"))
        self.assertEqual(J({"lexical": False, "matched": [], "vector": 0.74, "chars": 60}), (True, "vector"))
        self.assertEqual(J({"lexical": False, "matched": [], "vector": 0.72, "chars": 60}), (False, "vector-low"))
        self.assertEqual(J({"lexical": False, "matched": [], "vector": None}), (False, "vector-low"))
        # 没给 chars 时按 text 现算
        self.assertEqual(J({"lexical": False, "matched": [], "vector": 0.9, "text": "## 部署"}), (False, "too-short"))

    def test_eff_len_and_separators(self):
        self.assertEqual(R._eff_len("## 部署"), 2)
        self.assertEqual(R._eff_len("失败不重拉"), 5)
        self.assertEqual(R._eff_len("# " + "-" * 70 + "\n# 中文说明的内容足够长了吧"), 12)
        self.assertEqual(R._strip_separators("# ----------\n# 说明\n\n* =====\n正文"), "# 说明\n正文")
        self.assertEqual(R._strip_separators("-----"), "")
        # 块是按「空格拼接」存成一行的：分隔线不在行首也要能去掉（真实案例：app/settings.py 的注释块开头是 70 个横线）
        line = "# " + "-" * 70 + " # 根因 agent 工作区配置说明这一段文字足够长了"
        self.assertTrue(R._strip_separators(line).startswith("# 根因 agent"), R._strip_separators(line)[:30])
        self.assertEqual(R._strip_separators("普通用户的数据-范围-说明"), "普通用户的数据-范围-说明")  # 短横线不是分隔线
        self.assertEqual(R._strip_separators("a-b-c-d-e"), "a-b-c-d-e")


class QueryTerms(unittest.TestCase):
    def test_pieces_and_substrings_are_dropped(self):
        # merge_audits 的各段不再单独成词（「merge」自己成一个检索词时，会命中一堆只含 merge 的块）
        self.assertEqual(R._query_terms("merge_audits 模式会交付什么"), ["merge_audits", "模式", "交付"])
        # 「真实」是「真实性」的一部分：只留最大的词，避免同一个词被数两次
        terms = R._query_terms("事实真实性核查联不上网怎么办")
        self.assertIn("真实性", terms)
        self.assertNotIn("真实", terms)
        self.assertNotIn("怎么办", terms)
        self.assertNotIn("动力", R._query_terms("量子色动力学泡茶壶"))

    def test_generic_query(self):
        st = type("S", (), {})()
        for q in ("系统", "公司", "怎么办", "功能 介绍", "流程 说明", "xx yy zz", "CP", "test value", "测试 test", "测试"):
            self.assertTrue(R._too_generic(st, R._query_terms(q)), q)
        for q in ("环境 变量", "部署 步骤", "失败", "失败怎么办", "报错", "轮次 证据", "merge_audits 模式"):
            self.assertFalse(R._too_generic(st, R._query_terms(q)), q)


class HybridOrdering(unittest.TestCase):
    """先过滤「算数的」再取前 top_k 条；关键词命中的块取不到向量时如实说明。"""

    def _state(self, corpus, table, dists, only_vec=0):
        st = type("S", (), {})()
        st.bm25 = RelevanceRules.FakeBm25(table)
        st.bm25.n = len(corpus)
        base = {"repo": "r", "branch": "b", "kind": "text", "file": "a.py", "line": 1}
        st.corpus = [dict(base, **c, id="c%d" % i) for i, c in enumerate(corpus)]
        st.id_to_idx = {d["id"]: i for i, d in enumerate(st.corpus)}

        class Coll:
            def query(self, **kw):
                return {"ids": [[d["id"] for d in st.corpus[:only_vec]]], "distances": [dists[:only_vec]]}

            def get(self, **kw):
                raise RuntimeError("chroma get failed")
        st.collection = Coll()
        return st

    def _run(self, st, query, top_k=10):
        orig = R.embed
        R.embed = lambda texts: [[0.0] * 4]
        try:
            return R._hybrid_search(st, query, top_k)
        finally:
            R.embed = orig

    def test_filter_before_truncate(self):
        n_weak = 12
        corpus = [{"text": "弱候选：只提到轮次和测评，其余内容是一段比较长的占位文字（第 %d 条）" % i} for i in range(n_weak)]
        table = {"轮次": [9.0] * n_weak, "测评": [9.0] * n_weak}
        # 两个强命中：命中 4 个词，向量不高，BM25 也不高 → 综合分排在 12 个弱候选后面
        corpus += [{"text": "轮次测评门禁证据四项都提到的完整说明，文字足够长"}, {"text": "轮次测评门禁证据的另一处说明，同样足够长"}]
        for k in ("轮次", "测评"):
            table[k] += [1.0, 1.0]
        for k in ("门禁", "证据"):
            table[k] = [0.0] * n_weak + [1.0, 1.0]
        st = self._state(corpus, table, [0.6] * n_weak + [0.45, 0.45], only_vec=n_weak + 2)
        results, err, terms = self._run(st, "轮次 测评 门禁 证据", 10)
        self.assertEqual(terms, ["轮次", "测评", "门禁", "证据"])
        self.assertEqual(len(results), 2)  # 旧版先截到前 10（全是弱候选）再过滤 → 0 条
        self.assertTrue(all("四项" in r["text"] or "另一处" in r["text"] for r in results))
        self.assertIsNone(err)

    def test_embeddings_unavailable_falls_back_to_lexical_and_reports(self):
        corpus = [{"text": "轮次测评门禁证据四项都提到的完整说明，文字足够长"}, {"text": "轮次测评两个词的一行短文字"}]
        table = {"轮次": [1.0, 9.0], "测评": [1.0, 9.0], "门禁": [1.0, 0.0], "证据": [1.0, 0.0]}
        st = self._state(corpus, table, [], only_vec=0)  # 向量候选为空 → 两个关键词命中都要按 id 取向量，而 get 会失败
        results, err, terms = self._run(st, "轮次 测评 门禁 证据")
        self.assertIsNotNone(err, "取不到向量不能静默吞掉")
        self.assertIn("取不到向量", err)
        # 取不到向量时退回只看词法：两个都算数，结果里不编造 vector 字段
        self.assertEqual(sorted(r["text"][:4] for r in results), ["轮次测评", "轮次测评"])
        self.assertTrue(all("vector" not in r for r in results))
        self.assertEqual(len(results[0]["matchedTerms"]) >= 2, True)


class Tokenize(unittest.TestCase):
    """分词：标识符整词保留、单字不当检索词、有辨识度的词的判定。"""

    def test_identifier_kept_whole_with_pieces(self):
        toks = R._tokenize("evidence_id 不能为空，lite_acceptance")
        self.assertIn("evidence_id", toks)
        self.assertIn("lite_acceptance", toks)
        self.assertIn("evidence", toks)  # 各段也放进去：分开写的「evidence id」也能搜到
        self.assertNotIn("_", toks)

    def test_query_terms(self):
        terms = R._query_terms("lite_acceptance 报错")
        self.assertIn("lite_acceptance", terms)
        self.assertIn("报错", terms)
        self.assertNotIn("_", terms)
        # 单个汉字不当检索词（「色」到处都是）；整个查询就一个字时才保留
        self.assertNotIn("色", R._query_terms("量子色动力学泡茶壶"))
        self.assertEqual(R._query_terms("色"), ["色"])
        self.assertEqual(R._query_terms("怎么做"), [])

    def test_is_specific(self):
        self.assertTrue(R._is_specific("lite_acceptance"))
        self.assertTrue(R._is_specific("running"))
        self.assertTrue(R._is_specific("轮次证据"))
        self.assertFalse(R._is_specific("xx"))
        self.assertFalse(R._is_specific("CP"))
        self.assertFalse(R._is_specific("处理"))
        self.assertFalse(R._is_specific("id"))

    def test_too_generic(self):
        st = type("S", (), {})()
        st.corpus = []
        self.assertTrue(R._too_generic(st, []), "没有检索词（全是疑问词）→ 笼统")
        self.assertTrue(R._too_generic(st, ["处理", "信息"]), "每个词都是通用词 → 笼统")
        self.assertTrue(R._too_generic(st, ["test", "value"]))
        self.assertFalse(R._too_generic(st, ["轮次", "账本"]), "有业务词就不算笼统")
        self.assertFalse(R._too_generic(st, ["处理", "轮次"]), "通用词 + 业务词：按业务词算")


class ExtractorDetails(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)

    def test_js_trailing_comment_and_jsdoc_stars(self):
        p = write(self.d, "x.js", "\n".join([
            "/**",
            " * 文档第一行",
            " * 文档第二行",
            " */",
            "function f() {",
            '  const u = "http://example.com/x"; // 行尾中文注释',
            "  return u; // 另一个行尾",
            "}",
        ]))
        texts = [s[0] for s in R.extract_spans(p, "x.js")]
        self.assertTrue(any("文档第一行" in t and "文档第二行" in t for t in texts), texts)
        self.assertFalse(any(t.startswith("*") for t in texts), texts)
        self.assertTrue(any("行尾中文注释" in t for t in texts), texts)
        self.assertTrue(any("另一个行尾" in t for t in texts), texts)
        self.assertFalse(any("http://example.com" in t for t in texts), texts)

    def test_coding_declaration_not_merged_into_first_comment(self):
        p = write(self.d, "y.py", "# -*- coding: utf-8 -*-\n# 第一段中文注释\nx = 1\n")
        spans = R.extract_spans(p, "y.py")
        self.assertEqual([s[0] for s in spans], ["第一段中文注释"])

    def test_percent_2b_is_a_real_plus(self):
        self.assertEqual(R.decode_qs("a%2Bb"), "a+b")
        self.assertEqual(R.decode_qs("a+b"), "a b")


class LocalOnly(unittest.TestCase):
    """9998 被直接访问时同样只接受本机回环：网页脚本 / DNS 重绑定一律 403。"""

    def _ok(self, **headers):
        class Fake:
            pass

        f = Fake()
        f.headers = headers
        return R.Handler._local_only(f)

    def test_rejects_non_loopback(self):
        self.assertFalse(self._ok(**{"Host": "evil.example:9998"}))
        self.assertFalse(self._ok(**{"Host": "127.0.0.1:9998", "Origin": "https://evil.example"}))
        self.assertFalse(self._ok(**{"Host": "127.0.0.1:9998", "Origin": "not a url"}))
        self.assertFalse(self._ok(**{"Host": "127.0.0.1:9998", "Sec-Fetch-Site": "cross-site"}))

    def test_allows_loopback_and_plain_clients(self):
        self.assertTrue(self._ok())
        self.assertTrue(self._ok(**{"Host": "127.0.0.1:9998"}))
        self.assertTrue(self._ok(**{"Host": "localhost:9998"}))
        self.assertTrue(self._ok(**{"Host": "[::1]:9998"}))
        # 本机前端页面（localhost:5173）调本机检索：同站，放行
        self.assertTrue(self._ok(**{"Host": "127.0.0.1:9998", "Origin": "http://localhost:5173", "Sec-Fetch-Site": "same-site"}))
        self.assertTrue(self._ok(**{"Host": "127.0.0.1:9998", "Sec-Fetch-Site": "none"}))


class DocExtractFixtures(unittest.TestCase):
    """PDF / DOCX 用仓库里的样例文件回归：PDF 每页带 [第N页] 前缀，DOCX 段落正常抽出中文。"""

    def test_pdf_and_docx_fixtures(self):
        pdf = R.extract_spans(os.path.join(HERE, "fixtures", "test_zh.pdf"), "test_zh.pdf")
        self.assertEqual(len(pdf), 1)
        self.assertEqual(pdf[0][2], "pdf")
        self.assertTrue(pdf[0][0].startswith("[第1页] 证据服务抽取功能验证文档"))
        self.assertIn("人工复核", pdf[0][0])
        docx = R.extract_spans(os.path.join(HERE, "fixtures", "test_zh.docx"), "test_zh.docx")
        self.assertEqual(docx[0][2], "docx")
        self.assertIn("DOCX", docx[0][0])
        self.assertIn("跳过条件", docx[0][0])


class _FakeColl:
    """内存里的 collection 替身：count / 分页 get / 按 id 或文件 get / delete。"""

    def __init__(self, chunks):
        self.chunks = dict(chunks)  # id -> {"file": ..., "text": ...}
        self.deleted = []

    def count(self):
        return len(self.chunks)

    def get(self, include=None, limit=None, offset=0, ids=None, where=None, **_kw):
        if ids is not None:
            return {"ids": list(ids),
                    "metadatas": [{"file": self.chunks.get(i, {}).get("file", ""), "kind": "text"} for i in ids]}
        items = list(self.chunks.items())
        if where and "file" in where:
            cond = where["file"]
            names = set(cond["$in"]) if isinstance(cond, dict) else {cond}
            items = [(i, c) for i, c in items if c["file"] in names]
        items = items[offset:offset + (limit or len(items))]
        out = {"ids": [i for i, _ in items], "metadatas": [{"file": c["file"]} for _, c in items]}
        if "documents" in (include or []):
            out["documents"] = [c["text"] for _, c in items]
        return out

    def delete(self, ids=None, where=None):
        for i in ids or []:
            self.chunks.pop(i, None)
            self.deleted.append(i)


class _FakeMysql:
    """只实现 reconcile_mysql 用到的那几条语句。"""

    def __init__(self, ids):
        self.ids = set(ids)
        self.log = []
        self.added = 0
        self._rows = []

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.log.append(sql.split(" ")[0])
        if sql.startswith("DELETE"):
            for p in params[1:]:
                self.ids.discard(p)
        elif sql.startswith("SELECT chroma_id"):
            self._rows = [(i,) for i in self.ids]

    def fetchall(self):
        return list(self._rows)

    def executemany(self, sql, seq):
        self.log.append("INSERT")
        self.added += len(seq)
        for row in seq:
            self.ids.add(row[-1])  # 最后一列是 chroma_id

    def commit(self):
        pass

    def close(self):
        pass


class ReconcileSafety(unittest.TestCase):
    def _run(self, mysql_ids, chroma_chunks):
        conn = _FakeMysql(mysql_ids)
        coll = _FakeColl(chroma_chunks)
        orig = R.mysql
        R.mysql = lambda: conn
        try:
            return R.reconcile_mysql("r", coll), conn
        finally:
            R.mysql = orig

    def test_deletes_stale_and_adds_missing(self):
        r, conn = self._run(["old1", "keep1", "keep2"],
                            {"keep1": {"file": "a", "text": "甲"}, "keep2": {"file": "a", "text": "乙"}, "new1": {"file": "b", "text": "丙"}})
        self.assertEqual(conn.ids, {"keep1", "keep2", "new1"})
        self.assertEqual((r["stale"], r["missing"], r["chromaDepleted"]), (1, 1, False))

    def test_refuses_to_delete_when_chroma_side_is_depleted(self):
        ids = ["m%d" % i for i in range(200)]
        r, conn = self._run(ids, {"m5": {"file": "a", "text": "甲"}})  # Chroma 只剩 1 块
        self.assertEqual(conn.ids, set(ids))  # 一行都没删：集合丢了不能再把 MySQL 也清空
        self.assertNotIn("DELETE", conn.log)
        self.assertTrue(r["chromaDepleted"])


class IngestSafety(unittest.TestCase):
    """全量 / 增量摄取里对「读取失败的文件」和「Chroma 侧丢失」的保护。"""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)

    def _run(self, chroma_chunks, extracted, failed, prev="c1", mysql_count=None, changed=None):
        coll = _FakeColl(chroma_chunks)
        log = {"deleted": [], "written": [], "changed_called": False}

        def fake_extract(repo, branch, worktree, only_files=None, errors=None):
            if errors is not None:
                errors.extend(failed)
            return extracted

        def fake_changed(*a, **k):
            log["changed_called"] = True
            return changed if changed is not None else (None, None)

        names = ("get_collection", "head_commit", "load_state", "commit_exists", "extract_items", "_write_chunks",
                 "_delete_chunks", "update_state", "_mysql_count", "changed_files")
        saved = {k: getattr(R, k) for k in names}
        R.get_collection = lambda repo: coll
        R.head_commit = lambda wt: "c2"
        R.load_state = lambda: {"r": {"commit": prev}} if prev else {}
        R.commit_exists = lambda wt, c: True
        R.extract_items = fake_extract
        R._write_chunks = lambda repo, branch, c, items: log["written"].extend(items)
        R._delete_chunks = lambda c, ids: (coll.delete(ids=ids), log["deleted"].extend(ids))
        R.update_state = lambda repo, commit: log.update(state=commit)
        R._mysql_count = lambda repo: mysql_count
        R.changed_files = fake_changed
        try:
            return R._ingest_core({"repo": "r", "branch": "b", "worktree": self.d}, False), log
        finally:
            for k, v in saved.items():
                setattr(R, k, v)

    OLD = {"a1": {"file": "a.py", "text": "旧"}, "b1": {"file": "b.py", "text": "旧一"}, "b2": {"file": "b.py", "text": "旧二"}}

    def test_full_keeps_chunks_of_files_that_failed_to_read(self):
        res, log = self._run(self.OLD, [("a1", "新", "a.py", 1, "comment")], ["b.py"], prev=None)
        self.assertEqual(res["mode"], "full")
        self.assertEqual(sorted(log["deleted"]), [])  # b.py 这次没读出来：旧块必须留着
        self.assertEqual(res["failedFiles"], ["b.py"])
        self.assertEqual(log["state"], "c2")

    def test_full_cleans_real_orphans_after_writing(self):
        res, log = self._run(self.OLD, [("a1", "新", "a.py", 1, "comment")], [], prev=None)
        self.assertEqual(sorted(log["deleted"]), ["b1", "b2"])
        self.assertEqual(res["orphans"], 2)

    def test_incremental_falls_back_to_full_when_chroma_is_depleted(self):
        res, log = self._run({"m1": {"file": "a.py", "text": "一"}, "m2": {"file": "a.py", "text": "二"}, "m3": {"file": "a.py", "text": "三"}},
                             [("m1", "一", "a.py", 1, "comment")], [], prev="c1", mysql_count=1000)
        self.assertEqual(res["mode"], "full")  # 不能只补改动文件：基线会追平 HEAD，库里却只剩几块
        self.assertFalse(log["changed_called"])

    def test_incremental_keeps_old_chunks_of_failed_file(self):
        write(self.d, "b.py", "x = 1\n")
        res, log = self._run(self.OLD, [("b_new", "新", "b.py", 1, "comment")], ["b.py"], prev="c1", changed=(["b.py"], []))
        self.assertEqual(res["mode"], "incremental")
        self.assertEqual(sorted(log["deleted"]), [])
        # 同一场景、读取成功：旧的 b1 / b2 被替换成新块
        res2, log2 = self._run(self.OLD, [("b_new", "新", "b.py", 1, "comment")], [], prev="c1", changed=(["b.py"], []))
        self.assertEqual(sorted(log2["deleted"]), ["b1", "b2"])
        self.assertEqual(res2["replaced"], 2)


class LoadRetry(unittest.TestCase):
    def test_failed_repo_is_retried_and_loading_flag_released(self):
        calls = {"a": 0, "b": 0}

        def fake_load(repo):
            calls[repo] += 1
            if repo == "b" and calls["b"] < 3:
                raise RuntimeError("boom")
            with R.STATE_LOCK:
                R.STATE["repos"][repo] = object()

        saved_cfg, saved_repos = R.CFG, dict(R.STATE["repos"])
        saved_load, saved_sleep = R.load_repo, R.time.sleep
        R.CFG = {"repos": [{"repo": "a"}, {"repo": "b"}]}
        R.STATE["repos"], R.STATE["loading"] = {}, True
        R.load_repo, R.time.sleep = fake_load, (lambda s: None)
        try:
            R.load_all()
        finally:
            R.CFG, R.load_repo, R.time.sleep = saved_cfg, saved_load, saved_sleep
            R.STATE["repos"] = saved_repos
        self.assertEqual(calls, {"a": 1, "b": 3})  # 失败的仓库会重试，成功的不会重复加载
        self.assertFalse(R.STATE["loading"])


class ExtractPythonV2(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)

    def test_comments_separated_by_code_are_not_merged(self):
        p = write(self.d, "a.py", "# 注释一\nx = 1\n# 注释二\n")
        self.assertEqual([(s[0], s[1]) for s in extract_python_spans(p)], [("注释一", 1), ("注释二", 3)])

    def test_docstring_lines_follow_the_source(self):
        # 反斜杠续行在「解析后的字符串值」里不存在：按值数行会让行号错位。这里直接取源码行。
        p = write(self.d, "b.py", "\n".join([
            "def f():",
            '    """第一行 \\',
            "    第二行\\",
            '    第三行"""',
            "",
            "",
            "def g():",
            '    """另一段"""',
            "",
        ]))
        spans = extract_python_spans(p)
        self.assertEqual([(s[1], s[2]) for s in spans], [(2, "docstring"), (8, "docstring")])
        self.assertTrue(spans[0][0].startswith("第一行") and "第三行" in spans[0][0])

    def test_one_line_docstring_on_def_line(self):
        p = write(self.d, "c.py", 'def f(): """说明"""\n')
        self.assertEqual([(s[0], s[1]) for s in extract_python_spans(p)], [("说明", 1)])

    def test_docx_paragraphs_and_tables_keep_document_order(self):
        import docx
        doc = docx.Document()
        doc.add_paragraph("第一段中文")
        t = doc.add_table(rows=1, cols=1)
        t.cell(0, 0).text = "表格中文"
        doc.add_paragraph("第二段中文")
        p = os.path.join(self.d, "x.docx")
        doc.save(p)
        spans = R.extract_spans(p, "x.docx")
        self.assertEqual(len(spans), 1)
        text = spans[0][0]
        self.assertLess(text.index("第一段"), text.index("[表格] 表格中文"))
        self.assertLess(text.index("[表格] 表格中文"), text.index("第二段"))


class SearchEndpoint(unittest.TestCase):
    def test_generic_query_top_k_and_freshness(self):
        st = type("S", (), {})()
        st.corpus = [{"id": "x", "repo": "r", "branch": "b", "file": "a.py", "line": 1, "kind": "text",
                      "text": "一段足够长的中文内容，用来充当语料里的一个块"}]
        st.id_to_idx, st.bm25, st.df = {"x": 0}, None, {}

        class Coll:
            def query(self, **kw):
                return {"ids": [["x"]], "distances": [[0.1]]}
        st.collection = Coll()
        saved_repos = dict(R.STATE["repos"])
        saved = {k: getattr(R, k) for k in ("load_state", "repo_head", "embed")}
        R.STATE["repos"] = {"r": st}
        R.load_state = lambda: {"r": {"commit": "c1"}}
        R.repo_head = lambda repo: "c1"
        R.embed = lambda texts: [[0.0] * 4]
        try:
            code, payload = R.search("r", "怎么做")
            self.assertEqual((code, payload["count"]), (200, 0))
            self.assertIn("没有可用于检索的词", payload["note"])
            code, payload = R.search("r", "失败怎么办", top_k=0)  # top_k=0 至少返回 1 条，而不是悄悄变成 10 条
            self.assertEqual((code, payload["count"]), (200, 1))
            self.assertFalse(payload["freshness"]["stale"])
            R.load_state = lambda: {}  # 从没摄取过（没有基线）也算落后
            _code, payload = R.search("r", "失败怎么办")
            self.assertTrue(payload["freshness"]["stale"])
            self.assertEqual(R.search("r", "x", top_k="abc")[0], 200)
            self.assertEqual(R.search("nope", "x")[0], 503)
        finally:
            for k, v in saved.items():
                setattr(R, k, v)
            R.STATE["repos"] = saved_repos


class OovSalvage(unittest.TestCase):
    def setUp(self):
        R.reset_policy_defaults()  # 同上：GENERIC_TERMS/阈值恢复出厂默认
    """jieba 不认识的业务词被拆成单字后不能再丢：从语料反查拼回整词；拼回的词单独命中就算数。"""

    TEXTS = [
        "续跑入口：从上次中断的轮次继续执行",
        "续跑前先校验基线，再恢复活动",
        "失败后续跑三次，每次间隔一分钟",
        "全局执行闸：同一时刻只允许一个执行在跑",
        "执行闸打开的时候新任务只能排队",
        "执行日志里记录了闸的开关时间",
        "去重后的候选补丁写入账本",
        "按内容哈希去重，重复的只留一条",
        "跳过校验的几种情况",
        "条件不满足时跳过后续步骤",
        "幂等写入保证重试安全",
        "幂等性靠版本号实现",
        "甲乙丙等三项",
        "自进化不是让模型自由改写一切",
        "自进化平台的工程设计说明",
        "这是心跳上报的入口",
        "心跳每 30 秒上报一次",
        "阈值以下跳过的样本不算失败",
        "同比环比的核对脚本",
        "尾差在阈值以内可以豁免",
        "周末值班表按轮换排",
        "日志文件按天滚动",
        "来源在哪一轮哪一侧需要标注",
        "可选参数列表",
        "服务并保证写入",
    ]

    def setUp(self):
        base = {"repo": "r", "branch": "b", "kind": "text", "file": "a.py"}
        self.corpus = [dict(base, id="c%d" % i, line=i + 1, text=t) for i, t in enumerate(self.TEXTS)]
        tokens = [R._tokenize(d["text"]) for d in self.corpus]
        df = {}
        for toks in tokens:
            for t in set(toks):
                df[t] = df.get(t, 0) + 1
        self.st = R.RepoState(None, self.corpus, {d["id"]: i for i, d in enumerate(self.corpus)}, R.BM25Okapi(tokens), df)

        class Coll:
            def query(self, **kw):
                return {"ids": [[]], "distances": [[]]}

            def get(self, **kw):
                raise RuntimeError("no chroma")
        self.st.collection = Coll()

    def _run(self, query):
        orig = R.embed
        R.embed = lambda texts: [[0.0] * 4]
        try:
            return R._hybrid_search(self.st, query, 10)
        finally:
            R.embed = orig

    def test_salvaged_words(self):
        # 每个 jieba 的切法都不一样：续|跑、执行|闸、去|重是、跳|过率、幂|等|性、自|进化
        for q, words in [("续跑是怎么实现的", {"续跑": 3}), ("执行闸是干什么用的", {"执行闸": 2}), ("去重是怎么做的", {"去重": 2}),
                         ("跳过率怎么算", {"跳过": 3}), ("幂等性是怎么保证的", {"幂等": 2}), ("自进化是什么意思", {"自进化": 2}),
                         ("下跳过", {"跳过": 3})]:
            terms, oov, _ = R.plan_query(q, self.st)
            self.assertEqual({k: v["df"] for k, v in oov.items()}, words, q)
            for w in words:
                self.assertIn(w, terms, q)
        # 只留最大的词：执行 ⊂ 执行闸；命中「跳过」的是全部 3 个块，不是预筛集合里碰巧有的那 1 个
        terms, oov, _ = R.plan_query("执行闸是干什么用的", self.st)
        self.assertEqual(terms[:1], ["执行闸"])
        self.assertNotIn("执行", terms)
        self.assertEqual(sorted(R.plan_query("跳过率怎么算", self.st)[1]["跳过"]["hits"]), [8, 9, 17])

    def test_not_salvaged(self):
        for q in ("阈值以下跳过怎么办", "这是什么意思", "量子色动力学泡茶壶", "轮次 测评 门禁", "merge_audits 模式"):
            self.assertEqual(R._salvage_oov(q, self.st), [], q)
        # 线上实测出现过的碎片：首尾是虚词的「用的」「现的」「是什」，以及「干什么」这类疑问词
        for q, keep in (("执行闸是干什么用的", "执行闸"), ("续跑是怎么实现的", "续跑"), ("自进化是什么意思", "自进化")):
            terms, oov, strong = R.plan_query(q, self.st)
            for junk in ("用的", "现的", "是什", "干什么"):
                self.assertNotIn(junk, terms, "%s terms=%s" % (q, terms))
                self.assertNotIn(junk, strong, q)
            self.assertIn(keep, terms, q)
        # 真实的词不会被「多一个字」的更长写法吃掉：「幂等性」只占「幂等」的一半
        self.assertNotIn("幂等性", R.plan_query("幂等性是怎么保证的", self.st)[0])
        self.assertNotIn("去重后", R.plan_query("去重是怎么做的", self.st)[0])
        # 没有词频表（空语料 / 测试里的假索引）时不拼，也不抛异常
        self.assertEqual(R._salvage_oov("续跑", None), [])
        self.assertEqual(R._salvage_oov("续跑", type("S", (), {"bm25": RelevanceRules.FakeBm25({}), "corpus": []})()), [])

    def test_lone_term_must_be_the_whole_question(self):
        with unittest.mock.patch.dict(R.REL, {"oov_max_df": 0.5, "lone_max_df": 0.5}):
            self.assertEqual([r["line"] for r in self._run("周末")[0]], [21])  # 只问「周末」：命中就算数
            self.assertEqual([r["line"] for r in self._run("周末是什么")[0]], [21])  # 其余只是疑问词
            # 线上实测的漏出：「周末去哪玩」只留下「周末」一个检索词，但它还带着「哪」「玩」两个实字——不能凭「周末」就算数
            self.assertEqual(self._run("周末去哪玩")[0], [])
            self.assertEqual(R._lone_term_is_whole_question("周末去哪玩", ["周末"]), False)
            self.assertEqual(R._lone_term_is_whole_question("周末", ["周末"]), True)
            self.assertEqual(R._lone_term_is_whole_question("心跳是什么", ["心跳"]), True)

    def test_fragments_made_of_function_chars_are_not_words(self):
        # 独立复检实测（线上）：「日志在哪里」的检索词成了「在哪,日志」，10 条里 0 条含「日志」；
        # 「服务并保证幂等写入」有块只靠「务并」通过。碎片的首字或尾字是虚词 / 疑问字，不是词。
        for q, junk in [("日志在哪里", "在哪"), ("配置文件在哪里", "在哪"), ("尾差在哪里看", "在哪"), ("服务并保证幂等写入", "务并"),
                        ("续跑会不会丢数据", "会丢"), ("能不能进执行闸", "能进"), ("幂等性是怎么保证的", "等性")]:
            terms, oov, strong = R.plan_query(q, self.st)
            self.assertNotIn(junk, terms, "%s terms=%s" % (q, terms))
            self.assertNotIn(junk, strong, q)
        terms, _, _ = R.plan_query("日志在哪里", self.st)
        self.assertIn("日志", terms)
        terms, _, _ = R.plan_query("执行闸在哪里配置", self.st)
        self.assertIn("执行闸", terms)
        with unittest.mock.patch.dict(R.REL, {"oov_max_df": 0.5, "lone_max_df": 0.5}):
            results, _, _ = self._run("日志在哪里")
            self.assertTrue(results and all("日志" in r["text"] for r in results), [r["text"][:20] for r in results])

    def test_negation_and_filler_words_are_not_terms(self):
        # 独立复检实测：「要不要」→ 检索词「不要」返回 10 条；「用不用」→「不用」；「要多久」→「多久」
        for q in ("要不要", "用不用", "要多久", "好不好", "是不是"):
            terms, _, strong = R.plan_query(q, self.st)
            self.assertEqual(terms, [], "%s terms=%s" % (q, terms))

    def test_query_that_is_just_a_word_is_a_keyword_lookup(self):
        # 「可选」：jieba 切成 可|选，「可」不能被当成虚词挡掉（独立复检：「可选参数」返回 0，而语料里有 36 块同时含两词）
        terms, oov, strong = R.plan_query("可选参数", self.st)
        self.assertTrue(any("可选" in t for t in terms), terms)  # jieba 认得「可选参数」时是一个词；不认得时拼回「可选」
        with unittest.mock.patch.dict(R.REL, {"oov_max_df": 0.5, "lone_max_df": 0.5}):
            self.assertEqual([r["line"] for r in self._run("可选参数")[0]], [24])
        # 查询本身就是这个词：常见与否都算数（线上「占比」被 jieba 切成 占|比、拼回来后出现在 1.7% 的块里，过了 1.5% 的少见门槛，照样该返回）
        with unittest.mock.patch.dict(R.REL, {"lone_max_df": 0.0}):  # 少见门槛压到最低：只剩「查询就是这个词」这一条路
            self.assertIn("心跳", R.plan_query("心跳", self.st)[2])
            self.assertNotIn("心跳", R.plan_query("心跳是什么", self.st)[2])
            self.assertIn("续跑", R.plan_query("续跑", self.st)[2])  # 拼回来的词也一样

    def test_pseudo_words_from_search_mode_are_dropped(self):
        # jieba 搜索模式在整句里拼出的伪词（独立复检：「什么情况|下会|拦住」里的「下会」，以及「重是」「被续」）：不是检索词
        terms, _, strong = R.plan_query("全局单执行闸在什么情况下会拦住新的运行请求", self.st)
        for junk in ("下会",):
            self.assertNotIn(junk, terms, terms)
            self.assertNotIn(junk, strong)
        self.assertTrue(any("执行闸" in t for t in terms), terms)
        for q, junk in (("去重是怎么做的", "重是"), ("三次被续跑打断", "被续")):
            self.assertNotIn(junk, R.plan_query(q, self.st)[0], q)
        # 词典里的真词不受影响，哪怕首尾是虚词字（能力、并行、自由、对象、同步）
        for w in ("能力", "并行", "自由", "对象", "同步"):
            self.assertIn(w, R._query_terms(w), w)

    def test_salvage_when_chars_never_standalone(self):
        # 生词的每个字在语料里从不单独出现（整词 token 化）：预筛集合为空也不能跳过。
        # 线上实测回归：真实语料里「续跑」的续/跑从不单独出现，导致「续跑是怎么实现的」一条都搜不到。
        base = {"repo": "r", "branch": "b", "kind": "text", "file": "a.py"}
        corpus = [dict(base, id="c0", line=1, text="续跑入口：从上次中断的轮次继续执行"),
                  dict(base, id="c1", line=2, text="失败后续跑三次再上报"),
                  dict(base, id="c2", line=3, text="一段无关的内容")]

        class FakeBm25:
            n = 3
            doc_freqs = [{"续跑": 1}, {"续跑": 1}, {}]  # 没有单字 token：续 / 跑 从不单独出现
            k1, b, avgdl, doc_len = 1.5, 0.75, 6.0, [10, 8, 4]

            def get_scores(self, _toks):
                return numpy.zeros(len(corpus))
        st = type("S", (), {})()
        st.corpus = corpus
        st.bm25 = FakeBm25()
        st.id_to_idx = {d["id"]: i for i, d in enumerate(corpus)}
        st.df = {"续跑": 2}
        salvaged = R._salvage_oov("续跑是怎么实现的", st)
        self.assertEqual([s["term"] for s in salvaged], ["续跑"])
        self.assertEqual(sorted(salvaged[0]["hits"]), [0, 1])
        # 语料里不存在的写法（「单执行」）在同样「字从不单独出现」的路径下也不被拼出来
        st2 = type("S", (), {})()
        st2.corpus = corpus
        st2.bm25 = FakeBm25()
        st2.id_to_idx = st.id_to_idx
        st2.df = {}
        self.assertEqual(R._salvage_oov("单执行是什么", st2), [])

    def test_long_query_does_not_eat_cpu(self):
        # 独立复检实测：196 字的连续中文要 3 秒、1960 字要 24 秒（每个候选都扫一遍语料）。现在按预算截断。
        import time
        for q in ("续跑是怎么实现的" * 12, "执行闸" + "在哪里配置" * 40, "去重" * 60):
            t0 = time.monotonic()
            R._salvage_oov(q, self.st)
            self.assertLess(time.monotonic() - t0, 0.3, q[:12])

    def test_domain_words_recover_merged_or_split(self):
        # 领域词兜底两类 jieba 拼不出来的情况：拆成单字（续|跑）、或并进别的词（会话续|跑）
        base = {"repo": "r", "branch": "b", "kind": "text", "file": "a.py"}
        corpus = [dict(base, id="c%d" % i, line=i + 1, text=t) for i, t in enumerate([
            "会话续跑入口说明", "各项占比合计为一百", "一段无关内容",
        ])]
        tokens = [R._tokenize(d["text"]) for d in corpus]
        df = {}
        for toks in tokens:
            for t in set(toks):
                df[t] = df.get(t, 0) + 1
        st = R.RepoState(None, corpus, {d["id"]: i for i, d in enumerate(corpus)}, R.BM25Okapi(tokens), df)
        # 续跑 被并进「会话续跑」，占比 被拆成「占|比」：领域词都按子串命中
        self.assertEqual(R._domain_terms("会话续跑会丢数据吗", st)["续跑"]["hits"], frozenset([0]))
        self.assertEqual(R._domain_terms("占比是什么", st)["占比"]["hits"], frozenset([1]))
        terms, oov, strong = R.plan_query("会话续跑会丢数据吗", st)
        self.assertIn("续跑", terms)
        self.assertIn("续跑", strong)
        terms2, oov2, strong2 = R.plan_query("占比是什么", st)
        self.assertIn("占比", terms2)
        self.assertIn("占比", strong2)

    def test_search_uses_salvaged_word(self):
        # 语料只有 20 块：把「单独命中就算数」的占比门槛放宽到 50%，线上是 1.5%（33000 块 → 495 块）
        with unittest.mock.patch.dict(R.REL, {"oov_max_df": 0.5, "lone_max_df": 0.5}):
            for q, lines in [("续跑", [1, 2, 3]), ("续跑是怎么实现的", [1, 2, 3]), ("执行闸", [4, 5]), ("执行闸是干什么用的", [4, 5]),
                             ("去重", [7, 8]), ("去重是怎么做的", [7, 8]), ("自进化是什么意思", [14, 15]), ("跳过率怎么算", [9, 10, 18])]:
                results, err, terms = self._run(q)
                self.assertEqual(sorted(r["line"] for r in results), lines, "%s terms=%s" % (q, terms))
            self.assertEqual(sorted(r["line"] for r in self._run("心跳")[0]), [16, 17])  # 单个少见词：命中就算数
            self.assertEqual([r["line"] for r in self._run("尾差")[0]], [20])
            self.assertEqual(self._run("这是什么意思")[0], [])
            self.assertEqual(self._run("量子色动力学泡茶壶")[0], [])
            # 向量取不到（Chroma 异常）时拼回的词照样算数，且响应里如实说明
            results, err, _ = self._run("执行闸")
            self.assertEqual(results[0]["matchedTerms"], ["执行闸"])
            self.assertIn("取不到向量", err)
        # 领域词（续跑）是人工确认的业务词：小语料里出现 3/20 也算「具体」，不再按出现占比卡
        self.assertEqual(sorted(r["line"] for r in self._run("续跑是怎么实现的")[0]), [1, 2, 3])

    def test_judge_strong_terms(self):
        cand = {"lexical": True, "matched": ["续跑"], "vector": 0.2, "chars": 50, "nTerms": 2}
        self.assertEqual(R.judge_candidate(cand), (False, "lexical-weak"))  # 没有 strongTerms：只命中 1 个两字词不算
        self.assertEqual(R.judge_candidate(dict(cand, strongTerms=["续跑"])), (True, "specific-term"))
        self.assertEqual(R.judge_candidate(dict(cand, nTerms=1)), (False, "lexical-weak"))  # 查询只有 1 个词也一样要看 strongTerms
        # 查询里的少见词被一块全部命中（至少 2 个）：算数；只命中其中 1 个、或只有 1 个少见词时不算
        two = {"lexical": True, "matched": ["同比", "环比"], "vector": 0.54, "chars": 71, "nTerms": 4, "rareTerms": ["同比", "环比"]}
        self.assertEqual(R.judge_candidate(two), (True, "rare-terms"))
        self.assertEqual(R.judge_candidate(dict(two, matched=["同比", "核对"])), (False, "lexical-weak"))
        self.assertEqual(R.judge_candidate(dict(two, rareTerms=["同比"], matched=["同比"])), (False, "lexical-weak"))

    def test_rare_terms_live_case(self):
        # 线上实测（质控仓库）：「财务数据的同比环比怎么核对」最接近的块命中了同比、环比，向量 0.5437，只差 0.01 被丢
        with unittest.mock.patch.dict(R.REL, {"lone_max_df": 0.5}):
            terms, oov, _ = R.plan_query("财务数据的同比环比怎么核对", self.st)
            rare = R._rare_terms(self.st, terms, oov)
            self.assertIn("同比", rare)
            self.assertIn("环比", rare)
            self.assertNotIn("财务数据", rare)  # 语料里没有的词不算少见词（它不可能被命中）
            results, _, _ = self._run("财务数据的同比环比怎么核对")
            self.assertEqual([r["line"] for r in results], [19])


class WriteGuard(unittest.TestCase):
    """写接口的浏览器判定和 9999 一致：Origin 或任何一个 Sec-Fetch-* 头都算浏览器。"""

    def _post(self, headers):
        import email.message
        h = R.Handler.__new__(R.Handler)
        h.command, h.path = "POST", "/rag/ingest"
        h.headers = email.message.Message()
        for k, v in headers.items():
            h.headers[k] = v
        with unittest.mock.patch.object(R.Handler, "_local_only", return_value=True):
            return h._dispatch()

    def test_browser_headers_are_rejected(self):
        err = {"error": "写接口只接受脚本 / 命令行直接调用，不接受来自浏览器页面的请求"}
        self.assertEqual(self._post({"Origin": "https://evil.example"}), (403, err))
        for k in ("Sec-Fetch-Site", "Sec-Fetch-Mode", "Sec-Fetch-Dest", "Sec-Fetch-User"):
            self.assertEqual(self._post({k: "same-site"}), (403, err), k)
        # 验证员误触事故里的那一条：只有 Sec-Fetch-Site: same-site + Sec-Fetch-Mode: cors、没有 Origin → 也必须拒绝
        self.assertEqual(self._post({"Sec-Fetch-Site": "same-site", "Sec-Fetch-Mode": "cors"}), (403, err))
        # 脚本 / 命令行（curl）不带这些头：通过拦截，走到参数校验
        status, body = self._post({})
        self.assertEqual(status, 400)
        self.assertTrue(body.get("error", "").startswith("需要指定"), body)
        self.assertEqual(self._post({"Content-Type": "application/json"})[0], 400)


class _FakeClient:
    """ensure_embedding_tag 用到的三个 Chroma 客户端方法；calls 记录删库 / 建库。"""

    def __init__(self, coll, calls):
        self.coll, self.calls = coll, calls

    def get_collection(self, name):
        return self.coll

    def delete_collection(self, name):
        self.calls.append("delete")

    def get_or_create_collection(self, name, metadata):
        self.calls.append(("create", metadata["embedding_model"]))


class EmbeddingTag(unittest.TestCase):
    """换向量模型 / 维度：集合元数据里记着当时的模型和维度，不一致就清库重建。"""

    def _coll(self, meta):
        class Coll:
            def __init__(self):
                self.metadata = meta
                self.modified = None

            def modify(self, metadata=None):
                # 和 chromadb 1.5.9 一致：新元数据里不能带 hnsw:space（带了就报「不能改距离函数」）。
                # 独立复检发现旧写法把读到的元数据原样写回，线上 5 个集合每次启动补记都失败，而这个假对象没发现。
                if metadata and "hnsw:space" in metadata:
                    raise ValueError("Changing the distance function of a collection is not supported")
                self.modified = metadata
        return Coll()

    def test_untagged_collection_is_tagged_in_place(self):
        coll = self._coll({"hnsw:space": "cosine"})
        calls = []
        fake = _FakeClient(coll, calls)
        with unittest.mock.patch.object(R, "client", lambda: fake), unittest.mock.patch.object(R, "mysql", side_effect=RuntimeError("no db")), \
                unittest.mock.patch.object(R, "update_state", side_effect=lambda repo, c: calls.append(("state", c))), \
                unittest.mock.patch.dict(R.CFG, {"repos": [{"repo": "a"}]}):
            R.ensure_embedding_tag()
        self.assertEqual(calls, [])
        self.assertEqual(coll.modified, R.embedding_tag())  # 只写新标签，不碰 hnsw:space
        self.assertIn("hnsw:space", coll.metadata)

    def test_changed_model_wipes_collection_and_baseline(self):
        tag = R.embedding_tag()
        coll = self._coll(dict(tag, embedding_model="old-model", **{"hnsw:space": "cosine"}))
        calls = []
        fake = _FakeClient(coll, calls)
        with unittest.mock.patch.object(R, "client", lambda: fake), unittest.mock.patch.object(R, "mysql", side_effect=RuntimeError("no db")), \
                unittest.mock.patch.object(R, "update_state", side_effect=lambda repo, c: calls.append(("state", c))), \
                unittest.mock.patch.dict(R.CFG, {"repos": [{"repo": "a"}]}):
            R.ensure_embedding_tag()
            self.assertEqual(calls, ["delete", ("state", None), ("create", tag["embedding_model"])])
            calls.clear()
            same = self._coll(dict(tag, **{"hnsw:space": "cosine"}))
            fake.coll = same
            R.ensure_embedding_tag()
            self.assertEqual(calls, [])  # 一致：什么都不动

    def test_config_values_are_ints(self):
        self.assertIsInstance(R.CFG["embedding"]["dims"], int)
        self.assertTrue(R.CFG["embedding"]["apiKey"])  # 占位符已展开（值不打印）


if __name__ == "__main__":
    unittest.main()
