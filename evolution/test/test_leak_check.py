# -*- coding: utf-8 -*-
"""防泄漏检查单测：任务身份归一、train/test 切分、泄漏检测。"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
EVO = os.path.dirname(HERE)
sys.path.insert(0, EVO)
sys.path.insert(0, os.path.join(EVO, "lib"))

from lib.leak_check import normalize_task_key, split_samples, check_leak  # noqa: E402


def sample(sid, seg_id):
    return {"sample_id": sid, "task_segment_id": seg_id}


class NormalizeKeyTests(unittest.TestCase):
    def test_version_suffix_stripped(self):
        self.assertEqual(normalize_task_key("对账_v2"), normalize_task_key("对账"))

    def test_paren_note_stripped(self):
        self.assertEqual(normalize_task_key("对账（2026）"), normalize_task_key("对账"))

    def test_case_insensitive(self):
        self.assertEqual(normalize_task_key("Refund"), normalize_task_key("refund"))


class SplitTests(unittest.TestCase):
    def test_same_segment_never_split(self):
        samples = [sample("s1", "seg-1"), sample("s2", "seg-1"), sample("s3", "seg-2")]
        out = split_samples(samples, test_ratio=0.5, seed=42)
        segs_train = {s["task_segment_id"] for s in out["train"]}
        segs_test = {s["task_segment_id"] for s in out["test"]}
        self.assertFalse(segs_train & segs_test)  # 同段绝不同侧

    def test_seed_reproducible(self):
        samples = [sample("s%d" % i, "seg-%d" % i) for i in range(10)]
        a = split_samples(samples, seed=42)
        b = split_samples(samples, seed=42)
        self.assertEqual([x["sample_id"] for x in a["test"]], [x["sample_id"] for x in b["test"]])


class LeakCheckTests(unittest.TestCase):
    def test_no_leak_passes(self):
        r = check_leak(["seg-1", "seg-2"], ["seg-3"])
        self.assertTrue(r["ok"])

    def test_leak_detected_after_normalization(self):
        # 「对账_v2」与「对账」归一后同一任务 → 泄漏
        r = check_leak(["对账_v2"], ["对账"])
        self.assertFalse(r["ok"])
        self.assertTrue(r["leaked"])


if __name__ == "__main__":
    unittest.main()
