# -*- coding: utf-8 -*-
"""任务段切分 + 不满意信号判定 + 三闸门 的单测（纯逻辑，无 I/O）。"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))  # evolution/
from lib import segmenter as seg  # noqa: E402


def ev(minute, role, text, branch=None, endpoints=None, artifacts=None):
    ts = "2026-12-11T09:%02d:%02d" % (minute, (minute * 7) % 60)
    return {"ts": ts, "role": role, "text": text, "branch": branch,
            "endpoints": endpoints or [], "artifacts": artifacts or []}


class SegmentSplitTests(unittest.TestCase):
    def test_branch_switch_splits(self):
        events = [
            ev(0, "user", "订单对账在哪实现", branch="feature/a", endpoints=["/evidence"]),
            ev(1, "assistant", "在 ledger.py:17"),
            ev(2, "user", "翻译 skill 的术语表在哪", branch="feature/b", endpoints=["/evidence"]),
        ]
        segs = seg.split_task_segments(events, {})
        self.assertEqual(len(segs), 2)
        self.assertEqual(segs[0]["close_reason"], "branch-switch")

    def test_explicit_completion_closes(self):
        events = [
            ev(0, "user", "查一下去重逻辑", branch="a", endpoints=["/evidence"]),
            ev(1, "assistant", "在 ledger.py"),
            ev(2, "user", "搞定了，谢谢"),
        ]
        segs = seg.split_task_segments(events, {})
        self.assertEqual(len(segs), 1)
        self.assertEqual(segs[0]["close_reason"], "explicit-completion")

    def test_topic_switch_splits(self):
        events = [
            ev(0, "user", "支付回调的验签函数在哪", branch="a", endpoints=["/evidence"]),
            ev(1, "assistant", "verify_sign"),
            ev(2, "user", "报告的免责声明截断规则是什么", branch="a", endpoints=["/evidence"]),
        ]
        segs = seg.split_task_segments(events, {"entity_jaccard_switch": 0.12})
        self.assertEqual(len(segs), 2)

    def test_idle_gap_splits(self):
        events = [
            ev(0, "user", "查一下去重", branch="a", endpoints=["/evidence"]),
            ev(45, "user", "再查一次对账", branch="a", endpoints=["/evidence"]),
        ]
        segs = seg.split_task_segments(events, {"idle_gap_minutes": 30})
        self.assertEqual(len(segs), 2)


class DissatisfactionTests(unittest.TestCase):
    def test_s1_explicit_negation(self):
        events = [
            ev(1, "user", "查一下对账", branch="a", endpoints=["/evidence"]),
            ev(2, "assistant", "在 ledger.py:17"),
            ev(3, "user", "不对，我说的是退款对账", branch="a", endpoints=["/evidence"]),
        ]
        level, signals = seg.dissatisfaction_level(events)
        self.assertEqual(level, 2)
        self.assertTrue(any(s.startswith("S1:") for s in signals))

    def test_s2_corrective_followup(self):
        events = [
            ev(1, "user", "这个报错是哪来的", branch="a", endpoints=["/evidence"]),
            ev(2, "assistant", "可能是 routes.py"),
            ev(3, "user", "应该是 ledger.py 里的 reconcile，你漏了", branch="a", endpoints=["/evidence"]),
        ]
        level, _ = seg.dissatisfaction_level(events)
        self.assertGreaterEqual(level, 1)

    def test_s4_deep_dive_not_counted(self):
        events = [
            ev(1, "user", "对账逻辑在哪", branch="a", endpoints=["/evidence"]),
            ev(2, "assistant", "reconcile"),
            ev(3, "user", "它被谁调用", branch="a", endpoints=["/evidence"]),
            ev(4, "assistant", "mark_paid"),
            ev(5, "user", "那对账失败会怎样", branch="a", endpoints=["/evidence"]),
        ]
        level, _ = seg.dissatisfaction_level(events)
        self.assertEqual(level, 0)

    def test_ambiguous_not_counted(self):
        events = [
            ev(1, "user", "查一下对账", branch="a", endpoints=["/evidence"]),
            ev(2, "assistant", "在 ledger.py"),
            ev(3, "user", "嗯，那我再看看和发票的关系", branch="a", endpoints=["/evidence"]),
        ]
        level, _ = seg.dissatisfaction_level(events)
        self.assertEqual(level, 0)


class GateAskTests(unittest.TestCase):
    def test_three_gates_all_pass_asks(self):
        events = [
            ev(1, "user", "查一下退款对账", branch="a", endpoints=["/evidence"]),
            ev(2, "assistant", "reconcile"),
            ev(3, "user", "不对，是退款侧的对账", branch="a", endpoints=["/evidence"]),
            ev(4, "assistant", "refund_reconcile"),
            ev(5, "user", "好的，搞定了", branch="a", endpoints=["/evidence"]),
        ]
        segs = seg.split_task_segments(events, {})
        self.assertEqual(len(segs), 1)
        ask, reasons = seg.should_ask(segs[0], {})
        self.assertTrue(ask)
        self.assertTrue(reasons["used_service"])
        self.assertGreaterEqual(reasons["dissatisfaction"], 1)
        self.assertTrue(reasons["big_task"])

    def test_small_task_does_not_ask(self):
        events = [
            ev(1, "user", "不对，应该是退款对账", branch="a", endpoints=["/evidence"]),
        ]
        segs = seg.split_task_segments(events, {})
        ask, reasons = seg.should_ask(segs[0], {})
        self.assertFalse(ask)
        self.assertFalse(reasons["big_task"])

    def test_no_service_use_does_not_ask(self):
        events = [
            ev(1, "user", "帮我写个 hello world"),
            ev(2, "assistant", "print('hello')"),
            ev(3, "user", "不对，要 python3 写法"),
            ev(4, "assistant", "print('hello')  # py3"),
            ev(5, "user", "搞定了"),
        ]
        segs = seg.split_task_segments(events, {})
        ask, _ = seg.should_ask(segs[0], {})
        self.assertFalse(ask)


if __name__ == "__main__":
    unittest.main()
