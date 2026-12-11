# -*- coding: utf-8 -*-
"""自进化模块配置加载。enabled=false 或配置缺失时，一切进化命令拒绝执行。"""
import json
import os
import re

_HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(os.path.dirname(_HERE))
VAR = re.compile(r"\$\{([A-Z0-9_]+)\}")


def load_config(repo_root=None):
    root = repo_root or REPO_ROOT
    p = os.path.join(root, "evolution", "evolution_config.json")
    if not os.path.isfile(p):
        raise SystemExit("[evo] 缺少 evolution/evolution_config.json —— 复制 evolution_config.example.json "
                         "并填写后重试（enabled=true 才会真正执行）")
    with open(p, encoding="utf-8-sig") as f:
        cfg = json.load(f)

    def expand(v):
        if isinstance(v, str):
            return VAR.sub(lambda m: os.environ.get(m.group(1), ""), v)
        if isinstance(v, dict):
            return {k: expand(x) for k, x in v.items()}
        if isinstance(v, list):
            return [expand(x) for x in v]
        return v

    cfg = expand(cfg)
    if not cfg.get("enabled"):
        raise SystemExit("[evo] evolution.enabled=false —— 自进化已关闭（主服务不受影响）。"
                         "启用：evolution_config.json -> enabled=true")
    cfg.setdefault("thresholds", {})
    cfg.setdefault("segmenter", {})
    cfg.setdefault("policy_files", ["rag_policy.json"])
    cfg.setdefault("skill_targets", [])
    return cfg
