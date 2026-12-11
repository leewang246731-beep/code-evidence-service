# -*- coding: utf-8 -*-
"""测试共享助手：在指定存储根下构建一个账实一致的样本目录。"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
from lib import layout  # noqa: E402


def make_sample(root, sid, consent=True, extra_file=None):
    d = os.path.join(root, "samples", sid)
    for sub in layout.SAMPLE_SUBDIRS:
        os.makedirs(os.path.join(d, sub), exist_ok=True)
    with open(os.path.join(d, "trace", "events.json"), "w", encoding="utf-8") as f:
        f.write('[{"role":"user","text":"测试问题"}]')
    with open(os.path.join(d, "reply", "evidence.json"), "w", encoding="utf-8") as f:
        f.write('{"status":"ok"}')
    with open(os.path.join(d, "correction", "user.txt"), "w", encoding="utf-8") as f:
        f.write("不对，是退款对账")
    meta = {"sample_id": sid, "created_at": "2026-12-11T00:00:00", "task_segment_id": "seg-1",
            "branch": "feature/x", "dissatisfaction": {"level": 2, "signals": ["S1:不对"]},
            "endpoints_used": ["/evidence"], "consent": consent, "question": "测试问题"}
    manifest, sha = layout.build_manifest(d, meta)
    if extra_file:
        with open(os.path.join(d, "trace", "extra.txt"), "w", encoding="utf-8") as f:
            f.write("清单外文件")
    return sid, sha, manifest
