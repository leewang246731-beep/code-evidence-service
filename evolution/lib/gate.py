# -*- coding: utf-8 -*-
"""保守门禁：regression 零容忍；指标不可得 = 不通过；Improvement 至少一题。
判定完全确定性（不依赖 LLM），判官分数已在逐题阶段给出。"""


def evaluate(cases, thresholds):
    """cases: [{sample_id, verdict, baseline_score, candidate_score}]（本回合全部逐题结果）。
    返回 {"passed", "reason", "stats": {...}}。任何 blocking 指标不可得都判不过。"""
    th = thresholds or {}
    min_ratio = float(th.get("min_evaluated_ratio", 0.8))
    max_reg = float(th.get("max_regression_rate", 0.0))
    min_improved = int(th.get("min_improved_count", 1))
    stats = {
        "total": len(cases),
        "evaluated": 0, "improved": 0, "regressed": 0, "unchanged": 0,
        "invalid": 0, "not_evaluated": 0,
    }
    deltas = []
    for c in cases:
        v = c["verdict"]
        if v in ("improved", "regressed", "unchanged"):
            stats["evaluated"] += 1
            stats[v] += 1
            if c["baseline_score"] is not None and c["candidate_score"] is not None:
                deltas.append(c["candidate_score"] - c["baseline_score"])
        elif v == "invalid":
            stats["invalid"] += 1
        else:
            stats["not_evaluated"] += 1
    evaluated = stats["evaluated"]
    ratio = evaluated / stats["total"] if stats["total"] else 0.0
    reg_rate = stats["regressed"] / evaluated if evaluated else None
    avg_delta = sum(deltas) / len(deltas) if deltas else None
    stats["evaluated_ratio"] = round(ratio, 4)
    stats["regression_rate"] = round(reg_rate, 4) if reg_rate is not None else None
    stats["avg_delta"] = round(avg_delta, 4) if avg_delta is not None else None

    checks = []
    # 1) 题量与完成度：指标不可得 = 不通过（与运维台"regression_rate 不可得 required+blocking"同款保守）
    if stats["total"] == 0:
        checks.append((False, "没有可评测的题目（考题池为空）"))
    else:
        checks.append((ratio >= min_ratio,
                       "完成率 %.2f < 要求 %.2f（evaluated=%d/total=%d）" % (ratio, min_ratio, evaluated, stats["total"])))
        # 2) 回归率：required + blocking；不可得同样不通过
        checks.append((reg_rate is not None and reg_rate <= max_reg,
                       "regression_rate=%s（要求 <= %s；不可得视为不通过）"
                       % (stats["regression_rate"], max_reg)))
        # 3) 至少有净改进
        checks.append((stats["improved"] >= min_improved,
                       "improved=%d < 要求 %d" % (stats["improved"], min_improved)))
        checks.append((avg_delta is not None and avg_delta > 0,
                       "平均 Δ=%s（要求 > 0）" % stats["avg_delta"]))
    failed = [msg for okk, msg in checks if not okk]
    return {"passed": not failed, "reason": "；".join(failed) if failed else "全部指标通过",
            "stats": stats}
