# -*- coding: utf-8 -*-
"""rag_policy.json 覆盖机制的单测：默认行为不变、合法覆盖生效、坏键被忽略、坏文件不炸。"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

# 与 test_rag.py 相同的优雅跳过：rag_server 模块级加载 rag_config.json（部署机才有）
if not os.path.exists(os.path.join(HERE, "rag_config.json")):
    raise unittest.SkipTest(
        "rag_config.json 不存在（本环境尚未部署 RAG 服务）；"
        "复制 config/rag_config.example.json 为 rag_config.json 后再运行完整测试"
    )

import rag_server as R  # noqa: E402


class PolicyLoaderTests(unittest.TestCase):
    """覆盖测试会改 rag_server 的模块级策略常量——setUp 快照、tearDown 恢复，
    绝不把污染带给后面的 test_rag（它按字母序排在本文件之后）。"""

    def setUp(self):
        R.reset_policy_defaults()  # 每个用例从出厂默认开始（部署态 rag_policy.json 不影响断言）

    def tearDown(self):
        R.reset_policy_defaults()  # 给后面的 test_rag 交接干净状态

    def test_no_file_returns_none_and_defaults_intact(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(R, "HERE", td):
                self.assertIsNone(R._load_policy_overrides())
        self.assertEqual(R.WEIGHTS["bm25"], 0.5)
        self.assertEqual(R.REL["vec_strong"], 0.73)

    def test_valid_override_applies(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "rag_policy.json")
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"rel": {"vec_strong": 0.70}, "vec_weak_min": 0.55,
                           "weights": {"bm25": 0.6}, "generic_terms_add": ["自进化"]}, f)
            with mock.patch.object(R, "HERE", td):
                pol = R._load_policy_overrides()
            self.assertEqual(pol["rel"]["vec_strong"], 0.70)
            self.assertEqual(R.REL["vec_strong"], 0.70)
            self.assertEqual(R.VEC_WEAK_MIN, 0.55)
            self.assertEqual(R.WEIGHTS["bm25"], 0.6)
            self.assertIn("自进化", R.GENERIC_TERMS)

    def test_bad_keys_ignored_service_still_boots(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "rag_policy.json")
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"rel": {"nonsense_key": 1, "vec_strong": "not-a-number"},
                           "weights": {"bm25": -5}, "unexpected_top": 1}, f)
            with mock.patch.object(R, "HERE", td):
                R._load_policy_overrides()
            self.assertEqual(R.REL["vec_strong"], 0.73)  # 非法值被忽略
            self.assertEqual(R.WEIGHTS["bm25"], 0.5)     # 负权重被忽略

    def test_broken_file_does_not_crash(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "rag_policy.json")
            with open(p, "w", encoding="utf-8") as f:
                f.write("{ broken json !!!")
            with mock.patch.object(R, "HERE", td):
                self.assertIsNone(R._load_policy_overrides())  # 坏文件 → 用默认，服务照常起
            self.assertEqual(R.WEIGHTS["bm25"], 0.5)


if __name__ == "__main__":
    unittest.main()
