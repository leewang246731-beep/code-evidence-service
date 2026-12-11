# -*- coding: utf-8 -*-
"""根因聚类 v2（机制移植自维护者 Skill 自进化平台 root_cause_clustering.py）。

管线：信号（每条带 support_sample_ids）→ 方向冲突门 → 内容相似度合并
（字符 bigram）→ 稳定身份 → 确定性排序 → 覆盖账本。
语义判断基于确定性文本相似度（零业务语义），LLM 主题归一化作为可选增强
（分组调用，失败回退相似度路径，不阻断）。

B7 教训（源平台 2026-10-27）：不按 improvement_direction 精确分桶——真实
LLM 方向几乎每条不同，会导致过度拆分；改为冲突门 + 结构化相似度。
"""
import hashlib
import re

OPPOSITE_ACTION_PAIRS = (
    ("add", "remove"), ("增加", "删除"), ("补充", "删除"), ("保留", "删除"),
    ("保留", "移除"), ("上调", "下调"), ("提高", "降低"), ("新增", "移除"),
    ("保留", "推翻"), ("收紧", "放宽"), ("提高阈值", "降低阈值"),
)


def _bigram_tokens(text):
    t = re.sub(r"\s+", " ", str(text or "").lower())
    out = set()
    for w in t.split():
        if len(w) >= 2:
            out.add("w:" + w)
    for i in range(len(t) - 1):
        pair = t[i:i + 2]
        if pair.strip():
            out.add(pair)
    return out


def _jaccard(a, b):
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _contains_opposite(summary_a, summary_b, pairs=OPPOSITE_ACTION_PAIRS):
    """方向冲突门：两条根因的动作方向相反 → 不合并（只判定，不生成矛盾关系）。"""
    a, b = str(summary_a or ""), str(summary_b or "")
    for x, y in pairs:
        if (x in a and y in b) or (y in a and x in b):
            return True
    return False


def cluster_signals(signals, *, similarity_threshold=0.45):
    """把根因信号（每条带 category/summary/sample_ids）聚成簇。

    管线：同 category 硬分组 → 方向冲突门 → bigram 相似度合并（贪心，按
    样本支持数降序取代表）→ 稳定簇身份（内容哈希）→ 确定性排序。

    返回 [{"cluster_id","category","summary","sample_ids","signals"}]，
    簇按支持样本数降序。确定性：同输入永远同输出。"""
    groups = {}
    for sig in signals or []:
        groups.setdefault(sig.get("category", "uncategorized"), []).append(sig)

    clusters = []
    for category, group in sorted(groups.items()):
        group = sorted(group, key=lambda x: (-len(x.get("sample_ids") or []), x.get("summary", "")))
        assigned = []
        for sig in group:
            tokens = _bigram_tokens(sig.get("summary"))
            merged_into = None
            for cluster in assigned:
                if _contains_opposite(cluster["summary"], sig.get("summary")):
                    continue  # 方向冲突门：相反动作不合并
                sim = _jaccard(_bigram_tokens(cluster["summary"]), tokens)
                if sim >= similarity_threshold:
                    merged_into = cluster
                    break
            if merged_into is not None:
                merged_into["sample_ids"] = sorted(set(merged_into["sample_ids"]) |
                                                   set(sig.get("sample_ids") or []))
                merged_into["signals"].append(sig)
            else:
                assigned.append({"summary": sig.get("summary", ""),
                                 "category": category,
                                 "sample_ids": sorted(set(sig.get("sample_ids") or [])),
                                 "signals": [sig]})
        for cluster in assigned:
            cid = hashlib.sha1((category + "|" + cluster["summary"]).encode("utf-8")).hexdigest()[:12]
            clusters.append({"cluster_id": "cl-" + cid, "category": category,
                             "summary": cluster["summary"],
                             "sample_ids": cluster["sample_ids"],
                             "signal_count": len(cluster["signals"])})
    clusters.sort(key=lambda c: (-len(c["sample_ids"]), c["cluster_id"]))
    return clusters


def coverage_ledger(clusters):
    """覆盖账本：每条样本被哪些簇覆盖（映射：sample_id → [cluster_id]）。
    用于审计"每条样本的贡献被至少一个簇消费"。"""
    ledger = {}
    for cl in clusters:
        for sid in cl.get("sample_ids") or []:
            ledger.setdefault(sid, []).append(cl["cluster_id"])
    return ledger
