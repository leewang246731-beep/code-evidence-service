# -*- coding: utf-8 -*-
"""补丁应用管线单测：宽松归一、严格校验、落盘对应复核、simulate_load。
这些测试直接对应实战教训——多轮补丁叠加导致结构错乱的三种形态。"""
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
EVO = os.path.dirname(HERE)
sys.path.insert(0, EVO)
sys.path.insert(0, os.path.join(EVO, "lib"))

from lib import patch_apply  # noqa: E402


class PolicyNormalizationTests(unittest.TestCase):
    def test_dict_passthrough_valid(self):
        errors, warnings = [], []
        out = patch_apply.normalize_policy_patch(
            {"rel": {"vec_strong": 0.70}, "weights": {"bm25": 0.55}}, errors, warnings)
        self.assertEqual(out["rel"]["vec_strong"], 0.70)
        self.assertEqual(out["weights"]["bm25"], 0.55)
        self.assertEqual(errors, [])

    def test_json_string_ingested(self):
        errors, warnings = [], []
        out = patch_apply.normalize_policy_patch('{"rel": {"vec_strong": 0.70}}', errors, warnings)
        self.assertEqual(out["rel"]["vec_strong"], 0.70)

    def test_numeric_string_coerced(self):
        errors, warnings = [], []
        out = patch_apply.normalize_policy_patch({"rel": {"vec_strong": "0.70"}}, errors, warnings)
        self.assertEqual(out["rel"]["vec_strong"], 0.70)

    def test_out_of_range_rejected(self):
        errors, warnings = [], []
        out = patch_apply.normalize_policy_patch({"rel": {"vec_strong": 1.5}}, errors, warnings)
        self.assertNotIn("vec_strong", out.get("rel", {}))
        self.assertTrue(any("超出安全范围" in e for e in errors))

    def test_negative_weight_rejected(self):
        errors, warnings = [], []
        out = patch_apply.normalize_policy_patch({"weights": {"bm25": -0.5}}, errors, warnings)
        self.assertNotIn("bm25", out.get("weights", {}))

    def test_unknown_keys_ignored_with_warning(self):
        errors, warnings = [], []
        out = patch_apply.normalize_policy_patch({"rel": {"vec_strong": 0.7, "hacker_key": 1}}, errors, warnings)
        self.assertNotIn("hacker_key", out.get("rel", {}))
        self.assertTrue(any("未知键" in w for w in warnings))

    def test_top_level_not_dict_rejected(self):
        errors, warnings = [], []
        out = patch_apply.normalize_policy_patch([1, 2, 3], errors, warnings)
        self.assertEqual(out, {})
        self.assertTrue(any("顶层必须是对象" in e for e in errors))


class DomainWordsNormalizationTests(unittest.TestCase):
    def test_string_with_comments_and_blanks(self):
        errors, warnings = [], []
        words = patch_apply.normalize_domain_words("续跑\n\n# 注释\n执行闸\n\n", errors, warnings)
        self.assertEqual(words, ["续跑", "执行闸"])

    def test_list_ingested(self):
        errors, warnings = [], []
        words = patch_apply.normalize_domain_words(["退款对账", "退款账本"], errors, warnings)
        self.assertEqual(words, ["退款对账", "退款账本"])

    def test_duplicates_deduped(self):
        errors, warnings = [], []
        words = patch_apply.normalize_domain_words("续跑\n续跑\n续跑", errors, warnings)
        self.assertEqual(words, ["续跑"])

    def test_over_limit_rejected(self):
        errors, warnings = [], []
        patch_apply.normalize_domain_words("\n".join("词%d" % i for i in range(600)), errors, warnings)
        self.assertTrue(any("超过上限" in e for e in errors))

    def test_forbidden_chars_dropped(self):
        errors, warnings = [], []
        words = patch_apply.normalize_domain_words("好词\n坏;词|rm", errors, warnings)
        self.assertEqual(words, ["好词"])


class SopAddendumTests(unittest.TestCase):
    def test_control_chars_stripped(self):
        errors, warnings = [], []
        text = patch_apply.normalize_sop_addendum("规则一\x00\x07\n规则二\x08", errors, warnings)
        self.assertNotIn("\x00", text)
        self.assertIn("规则一", text)

    def test_over_limit_truncated_with_error(self):
        errors, warnings = [], []
        text = patch_apply.normalize_sop_addendum("\n".join("行%d" % i for i in range(100)), errors, warnings)
        self.assertTrue(any("超过上限" in e for e in errors))

    def test_whitespace_only_returns_empty(self):
        errors, warnings = [], []
        text = patch_apply.normalize_sop_addendum("\n\n  \n", errors, warnings)
        self.assertEqual(text, "")


class WriteAndVerifyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cand = os.path.join(self.tmp.name, "policy-candidate")

    def tearDown(self):
        self.tmp.cleanup()

    def _norm(self):
        errors, warnings = [], []
        n = {"policy": patch_apply.normalize_policy_patch(
            {"rel": {"vec_strong": 0.70}, "weights": {"bm25": 0.55}}, errors, warnings),
             "domain_words": patch_apply.normalize_domain_words("退款对账\n退款账本", errors, warnings),
             "sop_addendum": patch_apply.normalize_sop_addendum("### 自进化增补\n- 规则", errors, warnings)}
        self.assertEqual(errors, [])
        return n

    def test_write_then_verify_roundtrip(self):
        n = self._norm()
        written = patch_apply.write_candidate(self.cand, n)
        self.assertIn("rag_policy.json", written)
        problems = patch_apply.verify_written(self.cand, n)
        self.assertEqual(problems, [])

    def test_verify_detects_tampering(self):
        n = self._norm()
        patch_apply.write_candidate(self.cand, n)
        # 模拟"落盘后被篡改"——写进去的和预期不一致
        with open(os.path.join(self.cand, "rag_policy.json"), "w", encoding="utf-8") as f:
            json.dump({"weights": {"bm25": 0.99}}, f)
        problems = patch_apply.verify_written(self.cand, n)
        self.assertTrue(any("不符" in p for p in problems))

    def test_verify_detects_missing_file(self):
        n = self._norm()
        patch_apply.write_candidate(self.cand, n)
        os.remove(os.path.join(self.cand, "domain_words.txt"))
        problems = patch_apply.verify_written(self.cand, n)
        self.assertTrue(any("未落盘" in p for p in problems))

    def test_simulate_load_accepts_valid(self):
        n = self._norm()
        patch_apply.write_candidate(self.cand, n)
        ok, detail = patch_apply.simulate_load(self.cand)
        self.assertTrue(ok, detail)

    def test_simulate_load_rejects_broken(self):
        os.makedirs(self.cand, exist_ok=True)
        with open(os.path.join(self.cand, "rag_policy.json"), "w", encoding="utf-8") as f:
            f.write("{ broken")
        ok, detail = patch_apply.simulate_load(self.cand)
        self.assertFalse(ok)


if __name__ == "__main__":
    unittest.main()
