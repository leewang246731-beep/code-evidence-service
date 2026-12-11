# -*- coding: utf-8 -*-
"""保守门禁的单测：regression 零容忍；指标不可得=不通过；净改进要求。"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
from lib import gate  # noqa: E402

TH = {"min_evaluated_ratio": 0.8, "max_regression_rate": 0.0, "min_improved_count": 1}


def case(sid, verdict, base=None, cand=None):
    return {"sample_id": sid, "verdict": verdict, "baseline_score": base, "candidate_score": cand}


class GateTests(unittest.TestCase):
    def test_all_improved_passes(self):
        cases = [case("a", "improved", 0.5, 0.8), case("b", "improved", 0.5, 0.9)]
        g = gate.evaluate(cases, TH)
        self.assertTrue(g["passed"])

    def test_any_regression_blocks(self):
        cases = [case("a", "improved", 0.5, 0.9), case("b", "regressed", 0.6, 0.3)]
        g = gate.evaluate(cases, TH)
        self.assertFalse(g["passed"])
        self.assertIn("regression_rate", g["reason"])

    def test_not_evaluated_counts_against_ratio(self):
        cases = ([case("a", "improved", 0.5, 0.9)] +
                 [case("x%d" % i, "not_evaluated") for i in range(4)])
        g = gate.evaluate(cases, TH)
        self.assertFalse(g["passed"])  # 完成率 0.2 < 0.8
        self.assertIn("完成率", g["reason"])

    def test_all_not_evaluated_rejects(self):
        cases = [case("x", "not_evaluated") for _ in range(5)]
        g = gate.evaluate(cases, TH)
        self.assertFalse(g["passed"])

    def test_unchanged_only_rejects(self):
        cases = [case("a", "unchanged", 0.5, 0.5), case("b", "unchanged", 0.5, 0.5)]
        g = gate.evaluate(cases, TH)
        self.assertFalse(g["passed"])

    def test_hard_metric_regression_blocks(self):
        # verdict=regressed 由行号可信零容忍产生（orchestrator._verdict），门禁同样拦
        cases = [case("a", "regressed", 0.9, 0.2)]
        g = gate.evaluate(cases, TH)
        self.assertFalse(g["passed"])


if __name__ == "__main__":
    unittest.main()
