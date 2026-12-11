# -*- coding: utf-8 -*-
"""门禁 v2（六值结论矩阵）单测：borderline 容忍带、INCONCLUSIVE、
满意题修复增量、holdout test_delta、有效运行比例。"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
EVO = os.path.dirname(HERE)
sys.path.insert(0, EVO)
sys.path.insert(0, os.path.join(EVO, "lib"))

from lib.gate import evaluate_gate_v2  # noqa: E402

TH = {"min_improve": 0.01, "max_regression_rate": 0.10,
      "min_evaluated_ratio": 0.8, "borderline_delta": 0.02}


def case(sid, verdict, base=None, cand=None, dissatisfied=False):
    return {"sample_id": sid, "verdict": verdict, "baseline_score": base,
            "candidate_score": cand, "dissatisfied": dissatisfied}


class GateV2Tests(unittest.TestCase):
    def test_clear_improvement_passes(self):
        cases = [case("a", "improved", 0.5, 0.85), case("b", "improved", 0.5, 0.9)]
        g = evaluate_gate_v2(cases, TH)
        self.assertEqual(g["verdict"], "PASS")

    def test_borderline_delta_not_counted_as_improved(self):
        # Δ=0.015 < borderline 0.02 → unchanged，不进 improved 计数 → FAIL_NO_GAIN
        cases = [case("a", "unchanged", 0.5, 0.515), case("b", "unchanged", 0.5, 0.515)]
        g = evaluate_gate_v2(cases, TH)
        self.assertEqual(g["verdict"], "FAIL_NO_GAIN")

    def test_inconclusive_when_ratio_insufficient(self):
        cases = [case("a", "improved", 0.5, 0.9)] + [case("x%d" % i, "not_evaluated") for i in range(4)]
        g = evaluate_gate_v2(cases, TH)
        self.assertEqual(g["verdict"], "INCONCLUSIVE")

    def test_issue_repair_delta_required(self):
        # 满意题修复增量 0.005 < min_improve 0.01 → FAIL_NO_GAIN
        cases = [case("a", "improved", 0.5, 0.505, dissatisfied=True),
                 case("b", "improved", 0.3, 0.9)]
        g = evaluate_gate_v2(cases, TH)
        self.assertEqual(g["verdict"], "FAIL_NO_GAIN")
        self.assertIn("满意题修复增量", g["reason"])

    def test_holdout_test_delta_negative_blocks(self):
        # regression_rate 先触发（矩阵优先级）；holdout Δ<0 单独验证在第二个场景
        cases = [case("a", "improved", 0.5, 0.9, dissatisfied=True),
                 case("t1", "regressed", 0.8, 0.3)]
        g = evaluate_gate_v2(cases, TH, test_sample_ids={"t1"})
        self.assertEqual(g["verdict"], "FAIL_REGRESSION")
        # 无退化但 holdout Δ<0 → test_delta 单独阻断
        cases2 = [case("a", "improved", 0.5, 0.9, dissatisfied=True),
                  case("t1", "unchanged", 0.8, 0.79)]  # Δ=-0.01 borderline 内
        g2 = evaluate_gate_v2(cases2, TH, test_sample_ids={"t1"})
        self.assertEqual(g2["verdict"], "FAIL_NO_GAIN")
        self.assertIn("holdout", g2["reason"])

    def test_regression_within_borderline_ok(self):
        # 基线 0.5 → 候选 0.49：Δ=-0.01 在 borderline 0.02 内 → unchanged 不算退化
        cases = [case("a", "improved", 0.4, 0.9), case("b", "unchanged", 0.5, 0.49)]
        g = evaluate_gate_v2(cases, TH)
        self.assertEqual(g["verdict"], "PASS")

    def test_real_regression_blocks(self):
        cases = [case("a", "improved", 0.5, 0.9),
                 case("b", "regressed", 0.8, 0.3)]  # Δ=-0.5 > borderline
        g = evaluate_gate_v2(cases, TH)
        self.assertEqual(g["verdict"], "FAIL_REGRESSION")

    def test_dissatisfied_pre_gate_not_in_v2(self):
        # 预筛（满意题子集）在 _finish_judge 的段 1 已做；gate v2 本身不做预筛
        # 此测试确保 dissatisfied 标记不影响 v2 的中性判定
        cases = [case("a", "improved", 0.5, 0.9, dissatisfied=False)]
        g = evaluate_gate_v2(cases, TH)
        self.assertEqual(g["verdict"], "PASS")

    def test_invalid_heavy_inconclusive_via_valid_ratio(self):
        cases = [case("a", "improved", 0.5, 0.9)] + [case("x", "invalid") for _ in range(20)]
        g = evaluate_gate_v2(cases, TH)
        # valid_ratio = 1/21 < 0.95 → FAIL_UPSTREAM
        self.assertEqual(g["verdict"], "FAIL_UPSTREAM")


if __name__ == "__main__":
    unittest.main()
