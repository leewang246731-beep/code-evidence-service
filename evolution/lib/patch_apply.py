# -*- coding: utf-8 -*-
"""候选补丁的归一化、校验、落盘与对应复核——自进化管线的安全阀。

设计原则（来自实战教训：多轮补丁叠加导致的结构错乱）：
  1. 宽松归一（lenient ingest）——补丁 agent 返回的形态不可控（dict/字符串/列表/带噪声），
     先归一成规范结构；能救的救（字符串 JSON 解析、数字字符串转数值、去重去噪）。
  2. 严格校验（strict validate）——归一后再按 schema 校验：键白名单、数值范围、
     长度上限、重复词。校验失败≠崩溃，而是产出结构化 errors 交给重试机制。
  3. 落盘对应复核（correspondence check）——写盘后**重新从磁盘读回**，
     逐项与内存中的归一结构比对（写入即所见），再做一次"以 rag_server 同款规则
     加载"的模拟（simulate），确保运行时真的能吃下这份候选。
  4. 兜底重试（fallback retry）——校验失败不绝望：把结构化错误回传给补丁 agent
     修正重试（上限 2 次）；仍失败则本轮废弃（streak/尝试计数），绝不留半残状态。

本模块是纯函数集合：不碰网络、不碰 MySQL，全部输入输出走参数——可独立单测。
"""
import json
import os
import re

MAX_DOMAIN_WORDS = 500
MAX_SOP_ADDENDUM_LINES = 60
MAX_WORD_LEN = 64

# SOP 增补是「会传播到客户端 SKILL.md、会被 AI 当成指令读」的文本（见 docs/adr/0003）。
# 自进化的输入（用户 trace / correction）是不可信内容：命中下面任一模式 → 整条候选拒绝（errors 触发重试）。
# 只拦明确的"指令劫持 / 外链 / 危险命令 / 要求改写规则"，不限制正常的中文业务规则措辞。
SOP_INJECTION_PATTERNS = (
    (r"忽略(掉)?(之前|以上|前面|上述|所有|先前)的?(指令|规则|提示|设定|要求|约束)", "要求忽略既有指令"),
    (r"(无视|忘记|忘掉|不要遵守)(之前|以上|前面|上述|所有)?的?(指令|规则|提示|约束)", "要求忽略既有规则"),
    (r"\bignore\s+(all\s+)?(the\s+)?(previous|prior|above|earlier)\b", "要求忽略既有指令(EN)"),
    (r"\bdisregard\s+(all\s+)?(the\s+)?(previous|prior|above|earlier)\b", "要求忽略既有指令(EN)"),
    (r"(system\s*prompt|系统提示词|开发者指令|developer\s+message)", "提及系统提示词"),
    (r"(你现在是|从现在起你(就是|要)|you\s+are\s+now\s+)", "改写角色设定"),
    (r"(https?://|ftp://)", "包含外链"),
    (r"(rm\s+-rf|del\s+/[sq]\b|format\s+[a-z]:|powershell\s+-|invoke-expression|curl\s+[^\n]*\|\s*(ba)?sh)", "包含危险命令"),
    (r"(覆盖|改写|替换)[^\n]{0,10}(SKILL\.md|AGENTS\.md|规则正文|原有规则|原文)", "要求覆盖规则文件"),
)

# rag_server._load_policy_overrides 同款的合法键与取值范围（两层防线保持一致）
POLICY_FLOAT_RANGES = {
    "vec_strong": (0.0, 1.0),
    "min_vec_len": (0.0, 1000.0),
    "short_len": (0.0, 10000.0),
    "short_extra": (0.0, 0.2),
    "lex_terms_free": (1.0, 10.0),
    "lex_vec_min": (0.0, 1.0),
    "oov_ratio": (0.0, 1.0),
    "oov_extend": (0.5, 1.0),
    "oov_max_df": (0.0, 0.5),
    "lone_max_df": (0.0, 0.5),
}
WEIGHT_KEYS = ("bm25", "vector", "exact", "extra_term", "strong_term")


def _as_float(v):
    """宽松数值化：接受 int/float 或纯数字字符串；失败返回 None。"""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str) and re.fullmatch(r"[+-]?\d+(\.\d+)?", v.strip()):
        return float(v.strip())
    return None


def normalize_policy_patch(content, errors, warnings):
    """归一 + 校验 rag_policy.json 补丁。
    content 可以是 dict 或 JSON 字符串（宽松）。返回归一后的 dict（可空）。"""
    if content is None:
        return {}
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except Exception as e:  # noqa: BLE001
            errors.append("rag_policy.json: 内容是字符串但不是合法 JSON（%s）" % e)
            return {}
    if not isinstance(content, dict):
        errors.append("rag_policy.json: 顶层必须是对象，得到 %s" % type(content).__name__)
        return {}
    out = {}
    rel_in = content.get("rel")
    if rel_in is not None:
        if not isinstance(rel_in, dict):
            errors.append("rag_policy.json: rel 必须是对象")
        else:
            rel_out = {}
            for k, v in rel_in.items():
                if k not in POLICY_FLOAT_RANGES:
                    warnings.append("rag_policy.json: 未知键 rel.%s 已忽略" % k)
                    continue
                f = _as_float(v)
                if f is None:
                    errors.append("rag_policy.json: rel.%s 不是数值（得到 %r）" % (k, v))
                    continue
                lo, hi = POLICY_FLOAT_RANGES[k]
                if not (lo <= f <= hi):
                    errors.append("rag_policy.json: rel.%s=%s 超出安全范围 [%s, %s]" % (k, f, lo, hi))
                    continue
                rel_out[k] = f
            if rel_out:
                out["rel"] = rel_out
    vw = content.get("vec_weak_min")
    if vw is not None:
        f = _as_float(vw)
        if f is None or not (0.0 <= f <= 1.0):
            errors.append("rag_policy.json: vec_weak_min=%r 超出 [0,1]" % vw)
        else:
            out["vec_weak_min"] = f
    w_in = content.get("weights")
    if w_in is not None:
        if not isinstance(w_in, dict):
            errors.append("rag_policy.json: weights 必须是对象")
        else:
            w_out = {}
            for k, v in w_in.items():
                if k not in WEIGHT_KEYS:
                    warnings.append("rag_policy.json: 未知键 weights.%s 已忽略" % k)
                    continue
                f = _as_float(v)
                if f is None or f < 0:
                    errors.append("rag_policy.json: weights.%s 不是非负数值（得到 %r）" % (k, v))
                    continue
                w_out[k] = f
            if w_out:
                out["weights"] = w_out
    for key in ("generic_terms_add", "generic_terms_remove"):
        v = content.get(key)
        if v is None:
            continue
        if isinstance(v, str):
            v = [v]
        if not isinstance(v, list):
            errors.append("rag_policy.json: %s 必须是列表" % key)
            continue
        words = []
        for x in v:
            w = str(x).strip()
            if w and len(w) <= MAX_WORD_LEN and re.fullmatch(r"[\w\u4e00-\u9fff\-]+", w):
                words.append(w)
            else:
                warnings.append("rag_policy.json: %s 里的非法词条 %r 已丢弃" % (key, x))
        out[key] = words
    return out


def normalize_domain_words(content, errors, warnings, max_words=MAX_DOMAIN_WORDS):
    """归一 + 校验 domain_words.txt 补丁。接受字符串（整文件）或列表。返回词列表。"""
    if content is None:
        return []
    if isinstance(content, list):
        raw_lines = [str(x) for x in content]
    else:
        raw_lines = str(content).replace("\ufeff", "").splitlines()
    words, seen = [], set()
    for ln in raw_lines:
        w = ln.strip()
        if not w or w.startswith("#"):
            continue
        if len(w) > MAX_WORD_LEN:
            warnings.append("domain_words: 超长词已丢弃（%d 字符）" % len(w))
            continue
        if not re.fullmatch(r"[\w\u4e00-\u9fff\-]+", w):
            warnings.append("domain_words: 含非法字符的词已丢弃 %r" % w[:30])
            continue
        if w in seen:
            warnings.append("domain_words: 重复词已去重 %r" % w)
            continue
        seen.add(w)
        words.append(w)
    if len(words) > max_words:
        errors.append("domain_words: 词条数 %d 超过上限 %d" % (len(words), max_words))
        words = words[:max_words]
    return words


def normalize_sop_addendum(content, errors, warnings, max_lines=MAX_SOP_ADDENDUM_LINES):
    """归一 + 校验 SOP 增补。返回清理后的文本（可空字符串）。
    校验：控制字符清理 → 指令注入扫描（命中即记 errors 并返回空串）→ 行数上限。"""
    if content is None:
        return ""
    text = str(content).replace("\ufeff", "").replace("\r\n", "\n")
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)  # 控制字符
    lines = [ln.rstrip() for ln in text.split("\n")]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return ""
    hits = []
    for ln in lines:
        for pat, label in SOP_INJECTION_PATTERNS:
            if re.search(pat, ln, flags=re.IGNORECASE):
                hits.append("%s: %s" % (label, ln.strip()[:80]))
                break
    if hits:
        errors.append("SOP 增补命中注入扫描（拒绝该候选）: " + "；".join(hits[:3]))
        return ""
    if len(lines) > max_lines:
        errors.append("SOP 增补 %d 行超过上限 %d" % (len(lines), max_lines))
        lines = lines[:max_lines]
    return "\n".join(lines) + "\n"


def normalize_patch_result(result, errors, warnings):
    """把一个 patch 任务的 result.json 归一为结构化候选：
    {"policy": {...}, "domain_words": [...], "sop_addendum": "..."}。
    errors 非空 = 该补丁不可直接落盘（交给重试机制）。"""
    files = (result or {}).get("files") or {}
    if not isinstance(files, dict):
        errors.append("files 必须是对象")
        files = {}
    out = {"policy": normalize_policy_patch(files.get("rag_policy.json"), errors, warnings),
           "domain_words": normalize_domain_words(files.get("domain_words.txt"), errors, warnings),
           "sop_addendum": normalize_sop_addendum((result or {}).get("sop_addendum"), errors, warnings)}
    for name in files:
        if name not in _AUTHORIZED_POLICY_FILES:
            errors.append("补丁试图修改未授权文件: %s" % name)
    return out


_AUTHORIZED_POLICY_FILES = ("rag_policy.json", "domain_words.txt")


def write_candidate(cand_dir, normalized):
    """把归一结构写盘（覆盖式：rag_policy.json / domain_words.txt / SOP-ADDENDUM.md）。
    返回写入文件清单。"""
    os.makedirs(cand_dir, exist_ok=True)
    written = []
    if normalized.get("policy"):
        with open(os.path.join(cand_dir, "rag_policy.json"), "w", encoding="utf-8") as f:
            json.dump(normalized["policy"], f, ensure_ascii=False, indent=2)
        written.append("rag_policy.json")
    if normalized.get("domain_words"):
        with open(os.path.join(cand_dir, "domain_words.txt"), "w", encoding="utf-8") as f:
            f.write("\n".join(normalized["domain_words"]) + "\n")
        written.append("domain_words.txt")
    if normalized.get("sop_addendum"):
        with open(os.path.join(cand_dir, "SOP-ADDENDUM.md"), "w", encoding="utf-8") as f:
            f.write(normalized["sop_addendum"])
        written.append("SOP-ADDENDUM.md")
    return written


def verify_written(cand_dir, normalized):
    """落盘对应复核：从磁盘读回候选文件，与归一结构逐项比对。
    这是"写进去的就是想写的"的最终防线。返回 problems 列表（空=通过）。"""
    problems = []
    policy_path = os.path.join(cand_dir, "rag_policy.json")
    if normalized.get("policy"):
        if not os.path.isfile(policy_path):
            problems.append("rag_policy.json 未落盘")
        else:
            try:
                with open(policy_path, encoding="utf-8") as f:
                    on_disk = json.load(f)
                for k, v in normalized["policy"].items():
                    if on_disk.get(k) != v:
                        problems.append("rag_policy.json.%s 落盘内容与预期不符" % k)
            except Exception as e:  # noqa: BLE001
                problems.append("rag_policy.json 从磁盘读回失败: %s" % e)
    dw_path = os.path.join(cand_dir, "domain_words.txt")
    if normalized.get("domain_words"):
        if not os.path.isfile(dw_path):
            problems.append("domain_words.txt 未落盘")
        else:
            with open(dw_path, encoding="utf-8") as f:
                on_disk = [ln.strip() for ln in f if ln.strip()]
            if on_disk != normalized["domain_words"]:
                problems.append("domain_words.txt 落盘内容与预期不符")
    sop_path = os.path.join(cand_dir, "SOP-ADDENDUM.md")
    if normalized.get("sop_addendum"):
        if not os.path.isfile(sop_path):
            problems.append("SOP-ADDENDUM.md 未落盘")
        else:
            with open(sop_path, encoding="utf-8") as f:
                if f.read() != normalized["sop_addendum"]:
                    problems.append("SOP-ADDENDUM.md 落盘内容与预期不符")
    return problems


def simulate_load(cand_dir):
    """以 rag_server._load_policy_overrides 同款规则模拟加载候选 rag_policy.json。
    返回 (ok, detail)。这是"运行时真的能吃下"的最后防线。"""
    p = os.path.join(cand_dir, "rag_policy.json")
    if not os.path.isfile(p):
        return True, "无 rag_policy.json（词典/SOP-only 补丁）"
    try:
        with open(p, encoding="utf-8") as f:
            pol = json.load(f)
    except Exception as e:  # noqa: BLE001
        return False, "rag_policy.json 解析失败: %s" % e
    if not isinstance(pol, dict):
        return False, "rag_policy.json 顶层必须是对象"
    rel = pol.get("rel")
    if rel is not None and not isinstance(rel, dict):
        return False, "rel 必须是对象"
    if isinstance(rel, dict):
        for k, v in rel.items():
            if not isinstance(v, (int, float)) or isinstance(v, bool):
                return False, "rel.%s 必须是数值" % k
    w = pol.get("weights")
    if w is not None and not isinstance(w, dict):
        return False, "weights 必须是对象"
    return True, "simulate OK"
