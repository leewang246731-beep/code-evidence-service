# -*- coding: utf-8 -*-
"""防泄漏检查（机制移植自维护者 Skill 自进化平台 leak_checker，WP-09·T4）。

防"把训练样本答案背下来"：
- 以完整任务段为单位切分 train/test，绝不把同一任务段拆到两侧；
- 确定性任务身份归一（空白/大小写/括号注记/版本后缀）——
  「对账_v2」「对账（2026）」「对账」归一后视为同一任务；
- 固定随机种子（可复现划分）；
- 固定考题集（test）限读：只有基线/候选评测器与门禁计算器可读，
  根因/证据/补丁生成不得读取考题样本的任何回复内容。
"""
import random
import re

DEFAULT_SPLIT_SEED = 42
DEFAULT_TEST_RATIO = 0.25

_PAREN_RE = re.compile(r"[（(][^（()）]*[)）]")
_VERSION_SUFFIX_RE = re.compile(r"[-_ ]?(?:v\d+(?:\.\d+){0,2}|版本\d+|\d+\.\d+)$")


def normalize_task_key(key: str) -> str:
    """任务身份归一：去空白/大小写/括号注记/版本后缀。"""
    text = " ".join(str(key or "").strip().lower().split())
    text = _PAREN_RE.sub("", text)
    text = _VERSION_SUFFIX_RE.sub("", text)
    return text.strip()


def split_samples(samples, *, test_ratio=DEFAULT_TEST_RATIO, seed=DEFAULT_SPLIT_SEED):
    """按任务段粒度划分 train/test。每个样本整条落一侧，绝不拆分。
    返回 {"train": [sample...], "test": [sample...], "leaked": [...]}。
    同一任务段 ID（归一后）出现在两侧 = 泄漏，调用方拒绝本次进化。"""
    keys = {}
    for q in samples:
        sid = q["sample_id"] if isinstance(q, dict) else q
        seg = (q.get("task_segment_id") if isinstance(q, dict) else None) or sid
        keys.setdefault(normalize_task_key(seg), []).append(q)
    shuffled = sorted(keys.keys())
    rng = random.Random(seed)
    rng.shuffle(shuffled)
    n_test = max(1, round(len(shuffled) * test_ratio)) if len(shuffled) > 1 else 1
    test_keys = set(shuffled[:n_test])
    out = {"train": [], "test": [], "leaked": []}
    for key, group in keys.items():
        side = "test" if key in test_keys else "train"
        out[side].extend(group)
    return out


def check_leak(train_items, test_items, *, key_fn=None):
    """泄漏检查：两侧的任务段身份（归一后）有交集 = 泄漏。
    返回 LeakCheckResult 样式的 dict {"ok", "leaked", "train", "test"}。"""
    kf = key_fn or (lambda x: x)
    train_keys = {normalize_task_key(kf(x)) for x in (train_items or []) if kf(x)}
    test_keys = {normalize_task_key(kf(x)) for x in (test_items or []) if kf(x)}
    leaked = sorted(train_keys & test_keys)
    return {"ok": not leaked, "leaked": leaked, "train": sorted(train_keys), "test": sorted(test_keys)}
