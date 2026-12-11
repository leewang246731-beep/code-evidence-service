# -*- coding: utf-8 -*-
"""环境变量注入（envfill.py）的单元测试：${VAR} 展开、secrets.env 加载、真正的环境变量优先。"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import envfill as E  # noqa: E402


class Expand(unittest.TestCase):
    def test_placeholders_defaults_and_non_strings(self):
        cfg = {
            "url": "${GITNEXUS_EMBEDDING_URL:-https://default.example/v4}",
            "key": "${GITNEXUS_EMBEDDING_API_KEY}",
            "nested": {"list": ["${A}", 1024, True, None], "n": 7},
            "plain": "no placeholder",
        }
        out = E.expand_config(cfg, {"GITNEXUS_EMBEDDING_API_KEY": "k1", "A": "a"})
        self.assertEqual(out["url"], "https://default.example/v4")
        self.assertEqual(out["key"], "k1")
        self.assertEqual(out["nested"], {"list": ["a", 1024, True, None], "n": 7})
        self.assertEqual(out["plain"], "no placeholder")
        self.assertEqual(cfg["key"], "${GITNEXUS_EMBEDDING_API_KEY}")  # 不改原对象
        real = E.expand_config({"url": "${GITNEXUS_EMBEDDING_URL:-x}"}, {"GITNEXUS_EMBEDDING_URL": "https://real"})
        self.assertEqual(real["url"], "https://real")

    def test_missing_variables_listed_at_once(self):
        with self.assertRaises(ValueError) as cm:
            E.expand_config({"a": "${ZMISS_ONE}", "b": ["${ZMISS_TWO}", "${ZMISS_ONE}"]}, {})
        self.assertIn("ZMISS_ONE", str(cm.exception))
        self.assertIn("ZMISS_TWO", str(cm.exception))
        with self.assertRaises(ValueError):  # 空字符串按「没设置」处理
            E.expand_config({"a": "${ZEMPTY}"}, {"ZEMPTY": ""})
        self.assertEqual(E.expand_config({"a": "${ZEMPTY:-}"}, {"ZEMPTY": ""})["a"], "")


class SecretsFile(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.d, True))

    def _write(self, name, text):
        p = os.path.join(self.d, name)
        with open(p, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        return p

    def test_parse(self):
        o = E.parse_secrets("\ufeff# c\r\nA=1\r\n\r\n  B=x=y  \r\nC=\"q v\"\r\nD='s'\r\n")
        self.assertEqual(o, {"A": "1", "B": "x=y", "C": "q v", "D": "s"})
        with self.assertRaises(ValueError):
            E.parse_secrets("NOT_A_LINE")
        with self.assertRaises(ValueError):
            E.parse_secrets("1BAD=x")

    def test_real_env_wins_and_missing_file_is_fine(self):
        p = self._write("secrets.env", "T_A=from_file\nT_B=from_file\n")
        env = {"T_A": "from_env"}
        loaded = E.load_secrets_file(p, env)
        self.assertEqual(loaded, ["T_B"])
        self.assertEqual(env, {"T_A": "from_env", "T_B": "from_file"})
        self.assertEqual(E.load_secrets_file(os.path.join(self.d, "nope.env"), {}), [])
        bad = self._write("bad.env", "broken line")
        with self.assertRaises(ValueError):
            E.load_secrets_file(bad, {})

    def test_sources_have_no_values(self):
        p = self._write("secrets.env", "Q1=file_value\nQ2=file_value\n")
        env = {"Q2": "env_value"}
        E.from_file.clear()
        E.load_secrets_file(p, env)
        s = E.sources_of(["Q1", "Q2", "Q3"], env)
        self.assertEqual(s, {"Q1": "file", "Q2": "env", "Q3": "missing"})
        self.assertNotIn("value", str(s))

    def test_secrets_path_next_to_daemon(self):
        old = os.environ.get("GITNEXUS_SECRETS_FILE")
        try:
            os.environ.pop("GITNEXUS_SECRETS_FILE", None)
            p = E.secrets_path_for(r"D:\evidence-service\daemon\rag\rag_config.json")
            self.assertEqual(os.path.normcase(os.path.normpath(p)), os.path.normcase(os.path.normpath(r"D:\evidence-service\daemon\secrets.env")))
        finally:
            if old is not None:
                os.environ["GITNEXUS_SECRETS_FILE"] = old


if __name__ == "__main__":
    unittest.main()
