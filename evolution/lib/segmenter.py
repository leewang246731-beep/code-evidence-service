# -*- coding: utf-8 -*-
"""任务段切分 + 不满意信号判定（保守默认：判不动就不算）。

输入是按时间排序的会话事件流（来自 AI 客户端导出的 trace）：
  events = [{"ts": "...", "role": "user"|"assistant"|"tool",
             "text": "...", "endpoints": ["/evidence"], "branch": "feature/x",
             "artifacts": ["report.docx"]}, ...]

切分信号（优先级从高到低，命中即断段）：
  1. 项目/分支切换   —— branch 字段变化（最强）
  2. 显式完结        —— 用户说出「搞定了/可以了/下一个问题」等完结语
  3. 时间间隔        —— 相邻事件间隔超过 idle_gap_minutes
  4. 话题跳转        —— 相邻两轮用户消息的实体词 Jaccard 相似度低于阈值
                        （实体词 = 去通用词后的 2+ 字中文词与 3+ 字符 ASCII 词，
                         通用词表来自 RAG 的 GENERIC_TERMS 同源规则，本地简化实现）

不满意信号分级（只有 S1/S2 计入"不满意"）：
  S1 显式否定 —— 否定性措辞直接指向服务/AI 给出的结论
  S2 纠正性追问 —— 追问里自带服务本该给出的关键信息（用户自己把答案补上了）
  S3 换法重试 —— 放弃对话改用其他工具（仅观察，不计入）
  S4 正常深挖 —— 连续深入但无否定/无自答（不算不满意）
保守原则：判不动（语气模糊、规则不命中）一律不计入。
"""
import re
from datetime import datetime

GENERIC = {
    "处理", "信息", "内容", "方式", "相关", "部分", "需要", "支持", "进行", "使用", "提供", "实现", "功能",
    "逻辑", "数据", "配置", "问题", "结果", "情况", "操作", "东西", "事情", "方法", "过程", "目的", "类型",
    "系统", "说明", "介绍", "流程", "公司", "方面", "地方", "需求", "业务", "服务", "项目", "模块",
    "平台", "描述", "总结", "备注", "注意", "事项", "原因", "影响", "定义", "概念", "结构", "文档",
    "文件", "接口", "用户", "代码", "版本", "列表", "详情", "测试",
    "test", "tests", "code", "data", "info", "name", "type", "value", "list", "self",
}

S1_PATTERNS = [
    r"不对", r"不是这个", r"查错了", r"你(查|找|理解)错了", r"这不是我要的", r"答非所问",
    r"完全不对", r"方向错了", r"不是(这个|那个)意思", r"说的不对", r"这是错的",
    r"not\s+what\s+i\s+(asked|meant)", r"wrong\s+(answer|function|file)", r"that'?s incorrect",
]
S2_MARKERS = [
    r"我说的是", r"应该是", r"正确的(是|答案)", r"其实是", r"你漏了", r"你要看", r"重点在",
    r"其实是\s*[\w\.]+\.(py|js|ts|vue)", r"在\s*[\w/\.]+:\d+", r"应该是\s*\w+",
    r"i\s+meant", r"actually\s+it'?s", r"the\s+correct\s+(one|file|function)",
]
COMPLETION_PATTERNS = [r"搞定了", r"可以了", r"解决了", r"没问题了", r"下一个问题", r"结束了吧",
                       r"issue\s+(is\s+)?(fixed|resolved)", r"(looks\s+)?good", r"done"]


def _now(ts):
    if isinstance(ts, datetime):
        return ts
    return datetime.fromisoformat(str(ts).replace("Z", "+00:00").replace(" ", "T"))


def _entities(text):
    """实体词：去通用词后的 2+ 字中文词与 3+ 字符 ASCII 词。"""
    out = set()
    for w in re.findall(r"[\w\u4e00-\u9fff]+", text or ""):
        if re.fullmatch(r"[A-Za-z0-9_]+", w):
            if len(w) >= 3 and w.lower() not in GENERIC:
                out.add(w.lower())
        else:
            for seg in re.findall(r"[\u4e00-\u9fff]{2,}", w):
                for i in range(len(seg) - 1):
                    g = seg[i:i + 2]
                    if g not in GENERIC:
                        out.add(g)
                if seg not in GENERIC:
                    out.add(seg)
    return out


def _jaccard(a, b):
    if not a or not b:
        return 1.0  # 无法比较（空实体）不判跳转
    return len(a & b) / len(a | b)


def _hits(text, patterns):
    t = (text or "")
    return [p for p in patterns if re.search(p, t, re.IGNORECASE)]


def split_task_segments(events, cfg):
    """把事件流切成任务段列表。返回 [{events:[...], segment_id, started_at, ended_at}]。"""
    idle_gap = float((cfg or {}).get("idle_gap_minutes", 30))
    jaccard_switch = float((cfg or {}).get("entity_jaccard_switch", 0.12))
    segments = []
    cur = []
    cur_branch = None
    last_user_entities = None
    prev_ts = None
    for ev in events:
        br = ev.get("branch") or None
        ts = _now(ev["ts"]) if ev.get("ts") else None
        is_user = ev.get("role") == "user"
        switch = False
        reason = None
        if cur:
            if br and cur_branch and br != cur_branch:
                switch, reason = True, "branch-switch"
            if is_user and not switch and last_user_entities:
                ent = _entities(ev.get("text"))
                if ent and _jaccard(last_user_entities, ent) < jaccard_switch:
                    switch, reason = True, "topic-switch"
            if ts and prev_ts and (ts - prev_ts).total_seconds() > idle_gap * 60:
                switch, reason = True, "idle-gap"
        if ev.get("role") == "user" and _hits(ev.get("text"), COMPLETION_PATTERNS):
            cur.append(ev)
            if ts:
                prev_ts = ts
            cur_branch = br or cur_branch
            segments.append({"events": cur, "segment_id": None,
                             "started_at": str(cur[0].get("ts", "")), "ended_at": str(ev.get("ts", "")),
                             "close_reason": "explicit-completion"})
            cur = []
            cur_branch = None
            last_user_entities = None
            continue
        if switch:
            if len(cur) >= 1:
                segments.append({"events": cur, "segment_id": None,
                                 "started_at": str(cur[0].get("ts", "")),
                                 "ended_at": str((cur[-1].get("ts") or "")), "close_reason": reason})
            cur = []
            last_user_entities = None
        cur.append(ev)
        cur_branch = br or cur_branch
        if is_user:
            last_user_entities = _entities(ev.get("text")) or last_user_entities
        if ts:
            prev_ts = ts
    if cur:
        segments.append({"events": cur, "segment_id": None, "started_at": str(cur[0].get("ts", "")),
                         "ended_at": str(cur[-1].get("ts", "")), "close_reason": "session-end"})
    for seg in segments:
        import hashlib
        seg["segment_id"] = "seg-" + hashlib.sha256(
            (str(seg["started_at"]) + "|" + str(seg["ended_at"]) + "|" + str(len(seg["events"]))).encode()
        ).hexdigest()[:12]
    return segments


def dissatisfaction_level(events):
    """返回 (level, signals)。level: 0=无 1=S2纠正性追问 2=S1显式否定。只看用户消息。"""
    level = 0
    signals = []
    for ev in events:
        if ev.get("role") != "user":
            continue
        s1 = _hits(ev.get("text"), S1_PATTERNS)
        s2 = _hits(ev.get("text"), S2_MARKERS)
        if s1:
            level = 2
            signals.append("S1:" + ev.get("text", "")[:60])
        elif s2:
            level = max(level, 1)
            signals.append("S2:" + ev.get("text", "")[:60])
    return level, signals


def used_service(events):
    return any(ev.get("endpoints") for ev in events)


def is_big_task(segment, cfg):
    min_interactions = int((cfg or {}).get("big_task_min_interactions", 3))
    users = sum(1 for e in segment["events"] if e.get("role") == "user")
    artifacts = [a for e in segment["events"] for a in (e.get("artifacts") or [])]
    return users >= min_interactions or bool(artifacts)


def should_ask(segment, cfg):
    """三闸门全过才询问。返回 (ask, reasons_dict)。"""
    used = used_service(segment["events"])
    level, signals = dissatisfaction_level(segment["events"])
    big = is_big_task(segment, cfg)
    reasons = {"used_service": used, "dissatisfaction": level, "signals": signals, "big_task": big}
    return (used and level >= 1 and big), reasons


def collect_question(segment):
    """取样本的问题面：段内第一条用户消息。"""
    for ev in segment["events"]:
        if ev.get("role") == "user":
            return ev.get("text", "")
    return ""
