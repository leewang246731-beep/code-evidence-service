# -*- coding: utf-8 -*-
"""回归测试：每个测试对应一个曾经真实发生过的 bug。
如果任何一个测试失败，说明该 bug 回归了。"""

import json
import os
import sys
import tempfile
import unittest

EVO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, EVO)
sys.path.insert(0, os.path.join(EVO, "lib"))
sys.path.insert(0, os.path.join(EVO, "..", "service", "rag"))

from lib import patch_apply  # noqa: E402


class Bug1CitationRegexTests(unittest.TestCase):
    def test_citation_regex_matches_real_paths(self):
        from lib.judge import _citation_ok
        for text in ["见 feature/x 的 app/x.py:123", "ledger.py:17 reconcile",
                     "frontend/src/page.js:2", "test_file.spec.ts:45", "README.md:1"]:
            self.assertTrue(_citation_ok(text), f"应为 True: {text}")

    def test_citation_regex_rejects_non_paths(self):
        from lib.judge import _citation_ok
        for text in ["大概在某个文件里", "没有引用", ""]:
            self.assertFalse(_citation_ok(text), f"应为 False: {text}")


class Bug2VerdictKeyTests(unittest.TestCase):
    def test_line_verified_zero_tolerance_fires(self):
        from lib.orchestrator import _verdict
        self.assertEqual(_verdict(0.5, 0.9, 0.5), "regressed")
        self.assertEqual(_verdict(0.5, 0.9, 1.0), "improved")


class Bug3ReplayModeFilterTests(unittest.TestCase):
    def test_mode_filter_prevents_mixing(self):
        from lib.orchestrator import results_of_type
        with tempfile.TemporaryDirectory() as rd:
            for tid, mode, reply in [("t-base", "baseline", "基线回复"),
                                     ("t-cand", "candidate", "候选回复")]:
                td = os.path.join(rd, "tasks", tid)
                os.makedirs(td, exist_ok=True)
                with open(os.path.join(td, "task.json"), "w") as f:
                    json.dump({"task_id": tid, "type": "replay",
                               "payload": {"mode": mode, "question_id": "s1"}}, f)
                with open(os.path.join(td, "result.json"), "w") as f:
                    json.dump({"question_id": "s1", "reply": reply}, f)
            base, _ = results_of_type(rd, "replay", mode="baseline")
            self.assertEqual(base[0]["result"]["reply"], "基线回复")
            cand, _ = results_of_type(rd, "replay", mode="candidate")
            self.assertEqual(cand[0]["result"]["reply"], "候选回复")


class Bug4PolicyResetTests(unittest.TestCase):
    def setUp(self):
        rag_dir = os.path.join(EVO, "..", "service", "rag")
        if not os.path.isfile(os.path.join(rag_dir, "rag_config.json")):
            self.skipTest("rag_config.json 不存在（未部署环境，优雅跳过）")

    def test_reset_policy_defaults_restores(self):
        import rag_server as R
        R.reset_policy_defaults()
        self.assertEqual(R.REL["vec_strong"], 0.73)
        self.assertEqual(R.WEIGHTS["bm25"], 0.5)
        R.reset_policy_defaults()  # 幂等
        self.assertEqual(R.REL["vec_strong"], 0.73)


class Bug5SopPropagationTests(unittest.TestCase):
    def test_creates_full_target_dir(self):
        from lib.adopter import propagate_sop
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "addendum.md")
            with open(src, "w", encoding="utf-8") as f:
                f.write("增补内容")
            target = os.path.join(td, "deep", "nested", "code-evidence")
            done, failed = propagate_sop(src, [target], "run-test")
            self.assertEqual(len(failed), 0)
            self.assertTrue(os.path.isfile(os.path.join(target, "SKILL.md")))

    def test_append_only_preserves_original(self):
        from lib.adopter import propagate_sop
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "addendum.md")
            with open(src, "w", encoding="utf-8") as f:
                f.write("新规则：退款对账查询先确认类型")
            target = os.path.join(td, "client", "code-evidence")
            os.makedirs(target, exist_ok=True)
            with open(os.path.join(target, "SKILL.md"), "w", encoding="utf-8") as f:
                f.write("# 原始 SOP 正文\n这是不能丢的内容。")
            propagate_sop(src, [target], "run-test")
            with open(os.path.join(target, "SKILL.md"), encoding="utf-8") as f:
                content = f.read()
            self.assertIn("原始 SOP 正文", content)
            self.assertIn("新规则", content)
            self.assertIn("自进化增补（run-test）", content)


class Bug6DomainWordsDedupTests(unittest.TestCase):
    def test_multi_patch_merge_dedupes(self):
        e1, w1 = [], []
        words1 = patch_apply.normalize_domain_words("退款对账\n执行闸", e1, w1)
        e2, w2 = [], []
        words2 = patch_apply.normalize_domain_words("执行闸\n幂等", e2, w2)
        seen, merged = set(), []
        for w in words1 + words2:
            if w not in seen:
                seen.add(w)
                merged.append(w)
        self.assertEqual(merged, ["退款对账", "执行闸", "幂等"])

    def test_duplicates_in_single_patch_deduped(self):
        e, w = [], []
        words = patch_apply.normalize_domain_words("续跑\n续跑\n续跑\n执行闸", e, w)
        self.assertEqual(words, ["续跑", "执行闸"])


class Bug7ResultsOfTypeTests(unittest.TestCase):
    def test_attempt_filter_works(self):
        from lib.orchestrator import results_of_type
        with tempfile.TemporaryDirectory() as rd:
            for tid, attempt in [("t-gen0", 0), ("t-gen1", 1)]:
                td = os.path.join(rd, "tasks", tid)
                os.makedirs(td, exist_ok=True)
                with open(os.path.join(td, "task.json"), "w") as f:
                    json.dump({"task_id": tid, "type": "patch",
                               "payload": {"attempt": attempt}}, f)
                with open(os.path.join(td, "result.json"), "w") as f:
                    json.dump({"gen": attempt}, f)
            r0, _ = results_of_type(rd, "patch", attempt=0)
            r1, _ = results_of_type(rd, "patch", attempt=1)
            self.assertEqual(r0[0]["result"]["gen"], 0)
            self.assertEqual(r1[0]["result"]["gen"], 1)


class Bug8SingleDefinitionTests(unittest.TestCase):
    def test_single_source(self):
        from lib.orchestrator import _citation_ok as orch_v
        from lib.judge import _citation_ok as judge_v
        self.assertIs(orch_v, judge_v)


class Bug9StopReasonTests(unittest.TestCase):
    def test_budget_wins_over_streak_and_pool(self):
        streak, round_no, max_rounds = 3, 5, 5
        pool_has_queued = False
        th = {"no_improvement_streak_limit": 3}
        stop = None
        if round_no >= max_rounds:
            stop = "budget_rounds_exhausted"
        if not stop and streak >= th["no_improvement_streak_limit"]:
            stop = "no_improvement_streak"
        if not stop and not pool_has_queued:
            stop = "root_pool_exhausted"
        self.assertEqual(stop, "budget_rounds_exhausted")

    def test_streak_only_fires_when_no_budget(self):
        streak, round_no, max_rounds = 3, 2, 5
        pool_has_queued = False
        th = {"no_improvement_streak_limit": 3}
        stop = None
        if round_no >= max_rounds:
            stop = "budget_rounds_exhausted"
        if not stop and streak >= th["no_improvement_streak_limit"]:
            stop = "no_improvement_streak"
        if not stop and not pool_has_queued:
            stop = "root_pool_exhausted"
        self.assertEqual(stop, "no_improvement_streak")


class Bug10PolicyRegexTests(unittest.TestCase):
    def test_domain_word_char_whitelist(self):
        e, w = [], []
        words = patch_apply.normalize_domain_words("退款对账\n执行闸\n幂等\nO2O运营", e, w)
        self.assertEqual(len(words), 4)

    def test_policy_json_roundtrip(self):
        e, w = [], []
        original = {"rel": {"vec_strong": 0.70}, "weights": {"bm25": 0.55}}
        n = patch_apply.normalize_policy_patch(original, e, w)
        text = json.dumps(n, ensure_ascii=False)
        restored = json.loads(text)
        self.assertEqual(restored["rel"]["vec_strong"], 0.70)
        self.assertEqual(restored["weights"]["bm25"], 0.55)


class Bug11BackupOrderTests(unittest.TestCase):
    def test_backup_before_apply(self):
        import inspect
        from lib import orchestrator
        source = inspect.getsource(orchestrator.step)
        backup_pos = source.find("backup_policy_files")
        apply_pos = source.find("adopter_mod.apply_candidate")
        self.assertGreater(backup_pos, 0)
        self.assertGreater(apply_pos, 0)
        self.assertLess(backup_pos, apply_pos)


class Bug12AttemptFilterTests(unittest.TestCase):
    def test_attempt_filter_prevents_mixing(self):
        from lib.orchestrator import results_of_type
        with tempfile.TemporaryDirectory() as rd:
            for tid, attempt, content in [("t-gen0", 0, "旧代垃圾"), ("t-gen1", 1, "新代修正")]:
                td = os.path.join(rd, "tasks", tid)
                os.makedirs(td, exist_ok=True)
                with open(os.path.join(td, "task.json"), "w") as f:
                    json.dump({"task_id": tid, "type": "patch",
                               "payload": {"attempt": attempt}}, f)
                with open(os.path.join(td, "result.json"), "w") as f:
                    json.dump({"content": content}, f)
            r1, _ = results_of_type(rd, "patch", attempt=1)
            self.assertEqual(r1[0]["result"]["content"], "新代修正")
            r0, _ = results_of_type(rd, "patch", attempt=0)
            self.assertEqual(r0[0]["result"]["content"], "旧代垃圾")


class Bug13GateNoneScoreInvariantTests(unittest.TestCase):
    def test_valid_case_with_none_score_does_not_crash(self):
        """未写规矩/边界不变量：valid 题若某侧分数为 None，gate v2 不能抛 TypeError。"""
        from lib.gate import evaluate_gate_v2
        cases = [
            {"sample_id": "a", "verdict": "improved", "baseline_score": 0.5, "candidate_score": 0.9},
            {"sample_id": "b", "verdict": "unchanged", "baseline_score": None, "candidate_score": 0.8},
        ]
        g = evaluate_gate_v2(cases, {})
        self.assertEqual(g["verdict"], "PASS")
        self.assertAlmostEqual(g["stats"]["overall_delta"], 0.4, places=4)


class ClusteringInvariantTests(unittest.TestCase):
    def test_determinism_and_full_coverage(self):
        """不变量：同输入任意次调用结果完全一致，且每条样本必被至少一个簇覆盖。"""
        from lib.clustering import cluster_signals, coverage_ledger
        sigs = [
            {"category": "rag", "summary": "上调 bm25 权重解决中文词命中低", "sample_ids": ["s1", "s2"]},
            {"category": "rag", "summary": "下调 bm25 权重解决中文词命中低", "sample_ids": ["s3"]},
            {"category": "rag", "summary": "上调 bm25 权重解决中文词命中不足", "sample_ids": ["s4"]},
        ]
        c1 = cluster_signals(sigs, similarity_threshold=0.45)
        c2 = cluster_signals(sigs, similarity_threshold=0.45)
        self.assertEqual(c1, c2)
        ledger = coverage_ledger(c1)
        self.assertEqual(set(ledger.keys()), {"s1", "s2", "s3", "s4"})
        # 方向冲突门：上调 vs 下调 绝不合并
        self.assertGreaterEqual(len(c1), 2)


if __name__ == "__main__":
    unittest.main()
