# -*- coding: utf-8 -*-
"""保守门禁 v2（机制移植自维护者 Skill 自进化平台 gate.py，WP-12·FEU-H）。

六值结论矩阵（不确定 ≠ 失败 ≠ 通过，防假成功）：
  FAIL_STATIC_CHECK  候选静态检查未过
  INCONCLUSIVE       波动过大 / 完成率不足 / 满意题未全部重答 —— 不给通过也不判失败
  FAIL_REGRESSION    退化率超上限（borderline 容忍带内的微小差异不算退化）
  FAIL_NO_GAIN       满意题修复增量 < min_improve 或 净 Δ ≤ 0
  PASS               全部通过

关键语义（对齐源平台）：
- borderline_delta 容忍带：|Δ| ≤ borderline 的题算 unchanged，不进升降计数
  ——把"测量噪声"和"真实差异"区分开；
- issue_repair_delta：引发进化的不满题（dissatisfied）修复增量必须 ≥ min_improve；
- test_delta：固定考题子集（防泄漏划分出的 holdout）的 Δ 不得为负；
- regression_rate：基线达标而候选明显低于基线（超过 borderline）的题占比。
"""
from .leak_check import DEFAULT_TEST_RATIO

MIN_IMPROVE = 0.01
MAX_REGRESSION_RATE = 0.10
MIN_EVALUATED_RATIO = 0.8
BORDERLINE_DELTA = 0.02
MIN_VALID_RATIO = 0.95


def evaluate_gate_v2(cases, th, test_sample_ids=None):
    """cases: [{sample_id, verdict, baseline_score, candidate_score, dissatisfied}]。
    verdict 已由 _finish_judge 给出（含硬指标行号零容忍）。返回六值结论。"""
    th = th or {}
    min_improve = float(th.get("min_improve", MIN_IMPROVE))
    max_reg = float(th.get("max_regression_rate", MAX_REGRESSION_RATE))
    min_ratio = float(th.get("min_evaluated_ratio", MIN_EVALUATED_RATIO))
    borderline = float(th.get("borderline_delta", BORDERLINE_DELTA))

    evaluated = [c for c in cases if c["verdict"] != "not_evaluated"]
    valid = [c for c in evaluated if c["verdict"] != "invalid"]
    valid_ratio = len(valid) / len(cases) if cases else 0.0

    deltas = []
    for c in valid:
        if c["baseline_score"] is not None and c["candidate_score"] is not None:
            deltas.append((c, c["candidate_score"] - c["baseline_score"]))

    degraded = [(c, d) for c, d in deltas if d < -borderline]
    improved = [(c, d) for c, d in deltas if d > borderline]
    regressed = [c for c, d in deltas if d < -borderline]
    reg_rate = len(degraded) / len(deltas) if deltas else None

    overall_cand = (sum(c["candidate_score"] for c in valid) / len(valid)) if valid else None
    overall_base = (sum(c["baseline_score"] for c in valid) / len(valid)) if valid else None
    overall_delta = (overall_cand - overall_base) if (overall_cand is not None and overall_base is not None) else None

    # 满意题修复增量（引发进化的题必须改善 ≥ min_improve）
    dis_cases = [c for c in valid if c.get("dissatisfied")]
    dis_deltas = [d for c, d in deltas if c.get("dissatisfied")]
    issue_repair_delta = (sum(dis_deltas) / len(dis_deltas)) if dis_deltas else None

    # 固定考题子集（holdout test）Δ
    test_ids = set(test_sample_ids or [])
    test_pairs = [(c, c["candidate_score"] - c["baseline_score"]) for c, d in deltas
                  if c["sample_id"] in test_ids
                  and c["baseline_score"] is not None and c["candidate_score"] is not None]
    test_delta = (sum(d for _, d in test_pairs) / len(test_pairs)) if test_pairs else None

    stats = {"total": len(cases), "evaluated": len(evaluated), "valid": len(valid),
             "valid_ratio": round(valid_ratio, 4), "improved": len(improved),
             "regressed": len(regressed), "unchanged": len(deltas) - len(improved) - len(regressed),
             "regression_rate": round(reg_rate, 4) if reg_rate is not None else None,
             "overall_delta": round(overall_delta, 4) if overall_delta is not None else None,
             "issue_repair_delta": round(issue_repair_delta, 4) if issue_repair_delta is not None else None,
             "test_delta": round(test_delta, 4) if test_delta is not None else None,
             "borderline": borderline}

    failed, verdict = [], "PASS"

    def _fail(v, msg):
        nonlocal verdict
        verdict = v
        failed.append(msg)

    if stats["total"] == 0:
        _fail("FAIL_NO_GAIN", "没有可评测的题目（考题池为空）")
    elif len(evaluated) / max(1, stats["total"]) < min_ratio:
        _fail("INCONCLUSIVE", "完成率 %.2f < %.2f（未评完不给通过也不给失败）" % (len(evaluated) / max(1, stats["total"]), min_ratio))
    elif stats["valid_ratio"] < MIN_VALID_RATIO:
        _fail("FAIL_UPSTREAM", "有效运行比例 %.2f < %.2f（invalid 题过多）" % (stats["valid_ratio"], MIN_VALID_RATIO))
    elif reg_rate is None:
        _fail("INCONCLUSIVE", "退化率不可得（无有效对照题）——保守不通过")
    elif stats["improved"] == 0:
        _fail("FAIL_NO_GAIN", "没有任何题实质提升（全部 unchanged 或退步）")
    elif reg_rate > max_reg:
        _fail("FAIL_REGRESSION", "退化率 %.4f > 上限 %.2f" % (reg_rate, max_reg))
    elif issue_repair_delta is not None and issue_repair_delta < min_improve and dis_cases:
        _fail("FAIL_NO_GAIN", "满意题修复增量 %.4f < min_improve %.2f（没治好最初引发进化的题）"
              % (issue_repair_delta, min_improve))
    elif test_delta is not None and test_delta < 0:
        _fail("FAIL_NO_GAIN", "固定考题子集 Δ %.4f < 0（holdout 退化）" % test_delta)
    elif overall_delta is not None and overall_delta < min_improve:
        _fail("FAIL_NO_GAIN", "整体 Δ %.4f < min_improve %.2f" % (overall_delta, min_improve))

    return {"passed": verdict == "PASS", "verdict": verdict, "reason": "；".join(failed) or "全部指标通过",
            "stats": stats, "failed_checks": failed}
