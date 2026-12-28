# -*- coding: utf-8 -*-
"""合成冒烟：假客户端自动应答任务包，驱动完整状态机——
路径 1：根因→补丁→考场→判官→门禁通过→转正（基线指针前移、策略文件落盘）
路径 2：判官给低分 → 连续拒绝 → no_improvement_streak 停止（策略文件保持基线不变）"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, os.path.join(os.path.dirname(HERE)))

from lib import collector  # noqa: E402
from lib import layout  # noqa: E402
from lib import orchestrator as orch  # noqa: E402
from lib.adopter import restart_rag  # noqa: E402
from lib.db import FakeEvoDB  # noqa: E402


def make_events(n=3, dissatisfaction=True):
    topics = ["支付对账", "发票核销", "退款对账"]
    files = ["app/domain/ledger.py", "app/api/invoice.py", "app/domain/refund.py"]
    fixes = ["reconcile", "verify_invoice", "refund_reconcile"]
    events = []
    for i in range(n):
        base = i * 10
        events.append({"ts": "2026-12-11T09:%02d:00" % base, "role": "user",
                       "text": (topics[i] + "规则在哪" if dissatisfaction else "查一下去重逻辑"),
                       "branch": "feature/x", "endpoints": ["/evidence"], "artifacts": ["报告.docx"]})
        events.append({"ts": "2026-12-11T09:%02d:30" % base, "role": "assistant",
                       "text": topics[i] + " 在 " + files[i], "branch": "feature/x"})
        if dissatisfaction:
            events.append({"ts": "2026-12-11T09:%02d:50" % base, "role": "user",
                           "text": "不对，我说的是 " + topics[i] + "，应该是 " + fixes[i],
                           "branch": "feature/x", "endpoints": ["/evidence"]})
        events.append({"ts": "2026-12-11T09:%02d:59" % base, "role": "assistant",
                       "text": fixes[i] + " @ " + files[i] + ":21", "branch": "feature/x"})
    events.append({"ts": "2026-12-11T09:59:00", "role": "user", "text": "搞定了", "branch": "feature/x"})
    return events


class SmokeBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.db = FakeEvoDB()
        self.patch_fail_once = False
        self.patch_failed_once_done = False
        self.cfg = {
            "enabled": True,
            "base_url": "http://127.0.0.1:19999",
            "rag_base_url": "http://127.0.0.1:19998",
            "rag_health_url": "http://127.0.0.1:19998/rag/health",
            "storage_root": self.root,
            "daemon_home": os.path.join(self.root, "daemon"),
            "pyenv_python": "python",
            "mysql": {},
            "policy_files": ["rag_policy.json", "domain_words.txt"],
            "skill_targets": [os.path.join(self.root, "client-skills", "code-evidence")],
            "thresholds": {"min_samples": 3, "eval_window": 3, "top_clusters_per_round": 5,
                           "max_rounds": 3, "no_improvement_streak_limit": 2,
                           "min_evaluated_ratio": 0.8, "max_regression_rate": 0.0,
                           "min_improved_count": 1},
            "segmenter": {}, "restart_mode": "none",
        }
        # 伪 daemon：基线策略文件
        os.makedirs(os.path.join(self.cfg["daemon_home"], "rag"), exist_ok=True)
        with open(os.path.join(self.cfg["daemon_home"], "rag", "rag_policy.json"), "w") as f:
            json.dump({"weights": {"bm25": 0.5}}, f)
        with open(os.path.join(self.cfg["daemon_home"], "rag", "domain_words.txt"), "w") as f:
            f.write("基线占位\n")
        # 重启不做真实进程操作（冒烟只验证编排与文件机制）
        self._restart_patch = mock.patch.object(
            __import__("lib.adopter", fromlist=["restart_rag"]), "restart_rag",
            lambda cfg, timeout=90: (True, "smoke: skipped"))
        self._restart_patch.start()
        self.collect(n=3)

    def tearDown(self):
        self._restart_patch.stop()
        self.tmp.cleanup()

    def collect(self, n):
        events = make_events(n, dissatisfaction=True)
        out = collector.collect_from_trace(events, self.root, self.db, self.cfg, consent=True)
        self.assertGreaterEqual(len(out["collected"]), 3)
        return out

    def drive(self, run_id, judge_base=0.6, judge_cand=0.85, max_steps=90):
        """假客户端：循环 step + 自动应答任务包，直到 run 结束或步数上限。"""
        steps = 0
        while steps < max_steps:
            res = orch.step(self.db, self.cfg, self.root, run_id)
            steps += 1
            if res["action"] in ("done", "failed", "error"):
                return res
            for t in orch.pending_tasks(layout.run_dir(self.root, run_id)):
                result = self.answer(t, judge_base, judge_cand)
                if result is not None:
                    orch._save_reply_files = None  # 占位：结果统一走 task result.json
                    self.write_result(run_id, t["task_id"], result)
        return {"action": "max-steps"}

    def write_result(self, run_id, task_id, result):
        p = os.path.join(layout.run_dir(self.root, run_id), "tasks", task_id, "result.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)

    def answer(self, task, judge_base, judge_cand):
        t = task["type"]
        p = task["payload"]
        if t == "rootcause":
            return {"clusters": [{"cluster_id": "cl-refund", "category": "retrieval:oov_missing",
                                  "summary": "退款对账词典缺词，中文检索空结果",
                                  "sample_ids": [s["sample_id"] for s in p["samples"]]}]}
        if t == "evidence":
            return {"findings": [{"source": "dogfood", "detail": "退款对账词在语料中出现，基线检索为空",
                                  "support": "manifest trace"}],
                    "evidence_summary": "OOV 缺词证据成立"}
        if t == "self_review":
            reject = judge_cand < judge_base
            return {"verdict": "reject" if reject else "pass", "findings": [],
                    "summary": "三轴复核：" + ("拒绝" if reject else "通过")}
        if t == "patch":
            attempt = p.get("attempt", 0)
            if self.patch_fail_once and attempt == 0 and not getattr(self, "patch_failed_once_done", False):
                self.patch_failed_once_done = True
                return {"files": {"domain_words.txt": "坏;词|rm\n坏;词|rm",
                                  "rag_policy.json": "垃圾内容非字典",
                                  "sop_addendum": "x" * 200},
                        "rationale": "模拟第一代补丁结构错乱"}
            return {"files": {"rag_policy.json": {"weights": {"bm25": 0.55}},
                              "domain_words.txt": "退款对账\n退款账本"},
                    "sop_addendum": "### 自进化增补\n- 退款对账专用规则。",
                    "rationale": "补齐 OOV 词并降低 BM25 权重偏移"}
        if t == "replay":
            side = p.get("mode", "baseline")
            tag = "候选" if side == "candidate" else "基线"
            return {"question_id": p["question_id"], "reply": tag + "回答：退款对账在 refund_reconcile",
                    "service_calls": [{"endpoint": "/evidence", "raw": {"status": "ok"}}],
                    "hard": {"line_verified_total": 4, "line_verified_ok": 4,
                             "citations": [["feature/x", "app/domain/ledger.py", 21]]}}
        if t == "judge":
            sid = p["sample_id"]
            return {"sample_id": sid,
                    "baseline_dims": {"中文语料命中质量": {"score": judge_base, "rationale": "基线"},
                                      "调用链完整性": {"score": judge_base, "rationale": "基线"},
                                      "追问消解度": {"score": judge_base, "rationale": "基线"}},
                    "candidate_dims": {"中文语料命中质量": {"score": judge_cand, "rationale": "候选"},
                                       "调用链完整性": {"score": judge_cand, "rationale": "候选"},
                                       "追问消解度": {"score": judge_cand, "rationale": "候选"}},
                    "hard_metrics": {"candidate": {"line_verified_ratio": 1.0}}}
        return None


class AdoptPathTests(SmokeBase):
    def test_full_loop_adopts_and_advances_baseline(self):
        r = orch.new_run(self.db, self.cfg, self.root)
        self.assertTrue(r["ok"], r)
        run_id = r["run_id"]
        out = self.drive(run_id, judge_base=0.6, judge_cand=0.85)
        self.assertEqual(out["action"], "done", out)
        run = self.db.get_run(run_id)
        self.assertEqual(run["status"], "completed")
        self.assertEqual(run["stop_reason"], "budget_rounds_exhausted")
        # 每轮都采纳 → 基线指针逐轮前移（v1→v2→v3）
        b = self.db.latest_baseline()
        self.assertGreaterEqual(b["version"], 2)
        # 策略文件真的换成了候选
        with open(os.path.join(self.cfg["daemon_home"], "rag", "rag_policy.json")) as f:
            self.assertIn("0.55", f.read())
        with open(os.path.join(self.cfg["daemon_home"], "rag", "domain_words.txt")) as f:
            self.assertIn("退款对账", f.read())
        # 备份目录存在（可回退）
        self.assertTrue(os.path.isdir(os.path.join(self.root, "runs", run_id, "policy-baseline")))
        # SOP 默认影子模式（sop_shadow=true）：增补落 runs/<run_id>/sop-shadow/，不自动写客户端 SKILL.md
        sk = os.path.join(self.cfg["skill_targets"][0], "SKILL.md")
        self.assertFalse(os.path.isfile(sk), "影子模式不应自动改客户端 SKILL.md")
        shadow = os.path.join(self.root, "runs", run_id, "sop-shadow", "SKILL-ADDENDUM.md")
        self.assertTrue(os.path.isfile(shadow), shadow)
        # 人审后 promote-sop → 传播到 skill target（带 run 版本标记）
        from lib.adopter import promote_sop
        pr = promote_sop(self.cfg, self.root, run_id)
        self.assertTrue(pr["ok"], pr)
        self.assertTrue(os.path.isfile(sk))
        with open(sk, encoding="utf-8") as f:
            self.assertIn("自进化增补", f.read())


class PatchRetryTests(SmokeBase):
    """补丁静态校验失败 → 兜底重试 → 修正后照常走完全程（结构错乱防线实测）。"""

    def setUp(self):
        super().setUp()
        self.patch_fail_once = True

    def test_retry_then_adopt(self):
        r = orch.new_run(self.db, self.cfg, self.root)
        self.assertTrue(r["ok"], r)
        run_id = r["run_id"]
        out = self.drive(run_id, judge_base=0.6, judge_cand=0.85, max_steps=120)
        self.assertEqual(out["action"], "done", out)
        run = self.db.get_run(run_id)
        self.assertEqual(run["status"], "completed")
        b = self.db.latest_baseline()
        self.assertGreaterEqual(b["version"], 1)
        with open(os.path.join(self.cfg["daemon_home"], "rag", "domain_words.txt"), encoding="utf-8") as f:
            self.assertIn("退款对账", f.read())


class RejectPathTests(SmokeBase):
    def test_streak_stop_and_baseline_untouched(self):
        r = orch.new_run(self.db, self.cfg, self.root)
        run_id = r["run_id"]
        before = open(os.path.join(self.cfg["daemon_home"], "rag", "rag_policy.json")).read()
        out = self.drive(run_id, judge_base=0.7, judge_cand=0.4, max_steps=60)
        self.assertEqual(out["action"], "done")
        run = self.db.get_run(run_id)
        self.assertEqual(run["status"], "completed")
        self.assertEqual(run["stop_reason"], "no_improvement_streak")
        self.assertIsNone(self.db.latest_baseline())  # 从未转正
        after = open(os.path.join(self.cfg["daemon_home"], "rag", "rag_policy.json")).read()
        self.assertEqual(before, after)  # 主服务策略未被候选污染


if __name__ == "__main__":
    unittest.main()
