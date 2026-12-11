# -*- coding: utf-8 -*-
"""聚类 v2 单测：bigram 相似度合并、方向冲突门、确定性、覆盖账本。"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
EVO = os.path.dirname(HERE)
sys.path.insert(0, EVO)
sys.path.insert(0, os.path.join(EVO, "lib"))

from lib.clustering import cluster_signals, coverage_ledger  # noqa: E402


def sig(category, summary, sample_ids):
    return {"category": category, "summary": summary, "sample_ids": sample_ids}


class ClusteringTests(unittest.TestCase):
    def test_similar_summaries_merge(self):
        signals = [sig("retrieval:oov", "退款对账词典缺词导致检索空结果", ["s1"]),
                   sig("retrieval:oov", "退款对账词典缺失检索无结果", ["s2"])]
        out = cluster_signals(signals, similarity_threshold=0.25)
        self.assertEqual(len(out), 1)
        self.assertEqual(len(out[0]["sample_ids"]), 2)

    def test_different_categories_never_merge(self):
        signals = [sig("cat:a", "同一句话描述", ["s1"]), sig("cat:b", "同一句话描述", ["s2"])]
        out = cluster_signals(signals, similarity_threshold=0.25)
        self.assertEqual(len(out), 2)

    def test_opposite_actions_never_merge(self):
        signals = [sig("cat:a", "应该提高阈值", ["s1"]), sig("cat:a", "应该降低阈值", ["s2"])]
        out = cluster_signals(signals, similarity_threshold=0.25)
        self.assertEqual(len(out), 2)

    def test_deterministic(self):
        signals = [sig("c", "摘要A", ["s1"]), sig("c", "摘要B", ["s2"]), sig("c", "摘要AB", ["s3"])]
        a = cluster_signals(signals, similarity_threshold=0.25)
        b = cluster_signals(signals, similarity_threshold=0.25)
        self.assertEqual([c["cluster_id"] for c in a], [c["cluster_id"] for c in b])

    def test_coverage_ledger(self):
        signals = [sig("c", "摘要A", ["s1", "s2"]), sig("c", "摘要B", ["s3"])]
        clusters = cluster_signals(signals, similarity_threshold=0.25)
        ledger = coverage_ledger(clusters)
        self.assertTrue(all(sid in ledger for sid in ["s1", "s2", "s3"]))


if __name__ == "__main__":
    unittest.main()
