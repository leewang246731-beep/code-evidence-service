# -*- coding: utf-8 -*-
"""新增组件测试：判官 API 直连（mock HTTP）+ 热切换 + 巡检 + 运维台端点 + 图表聚合。"""
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
EVO = os.path.dirname(HERE)
sys.path.insert(0, EVO)
sys.path.insert(0, os.path.join(EVO, "lib"))

from lib.judge import JudgeAPI, _citation_ok, load_judge_cfg, update_judge_cfg  # noqa: E402
from lib import patrol  # noqa: E402
from lib.db import FakeEvoDB  # noqa: E402
from lib.reconciler import reconcile  # noqa: E402
from lib import layout  # noqa: E402
import test_helpers  # noqa: E402


class MockLLM:
    """本地 OpenAI 兼容 /chat/completions 假端点：返回固定 JSON 判分。"""

    def __init__(self, score=0.85):
        self.score = score
        self.calls = 0
        self.fail_first = False
        self.Handler.outer = self
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self.Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    class Handler(BaseHTTPRequestHandler):
        outer = None

        def do_POST(self):
            n = int(self.headers.get("content-length", 0))
            self.rfile.read(n)
            self.outer.calls += 1
            if self.outer.fail_first and self.outer.calls == 1:
                self.send_response(500)
                self.end_headers()
                return
            content = json.dumps({"score": self.outer.score, "rationale": "候选回复定位更准"})
            payload = json.dumps({"choices": [{"message": {"content": content}}]})
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.end_headers()
            self.wfile.write(payload.encode("utf-8"))

        def log_message(self, *a):
            pass

    def stop(self):
        self.server.shutdown()


class JudgeAPITests(unittest.TestCase):
    def test_citation_ok_regex(self):
        self.assertTrue(_citation_ok("见 feature/x 的 app/x.py:123"))
        self.assertFalse(_citation_ok("大概在某个文件里"))

    def test_judge_api_scores_both_sides(self):
        llm = MockLLM(score=0.85)
        try:
            j = JudgeAPI({"api_url": "http://127.0.0.1:%d/v1" % llm.port,
                          "api_model": "mock", "api_key": "k", "timeout_seconds": 10})
            out = j.judge_question(["中文语料命中质量", "追问消解度"],
                                   "基线回答", "候选回答", "对账规则在哪")
            self.assertIn("baseline_dims", out)
            self.assertEqual(out["baseline_dims"]["中文语料命中质量"]["score"], 0.85)
            self.assertEqual(out["candidate_dims"]["追问消解度"]["score"], 0.85)
            self.assertGreaterEqual(llm.calls, 4)  # 2 侧 × 2 维度
        finally:
            llm.stop()

    def test_retry_after_server_error(self):
        llm = MockLLM(score=0.7)
        llm.fail_first = True
        try:
            j = JudgeAPI({"api_url": "http://127.0.0.1:%d/v1" % llm.port,
                          "api_model": "mock", "timeout_seconds": 10})
            out = j.judge_question(["中文语料命中质量"], "a", "b", "q")
            self.assertEqual(out["candidate_dims"]["中文语料命中质量"]["score"], 0.7)
            self.assertGreaterEqual(llm.calls, 2)  # 第一次 500 → 重试成功
        finally:
            llm.stop()


class PatrolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.db = FakeEvoDB()
        self.cfg = {"thresholds": {"min_samples": 5}}

    def tearDown(self):
        self.tmp.cleanup()

    def test_patrol_once_reports_empty_pool(self):
        st = patrol.patrol_once(self.root, self.db, self.cfg)
        self.assertTrue(st["ok"])
        self.assertEqual(st["pool_count"], 0)
        self.assertFalse(st["pool_ready"])

    def test_patrol_after_reconcile_counts_healthy(self):
        sid, sha, _ = test_helpers.make_sample(self.root, "smp-ok")
        self.db.upsert_sample(sid, "samples/" + sid, sha, "accepted", "seg-1", "feature/x", 2, True)
        reconcile(self.root, self.db, self.cfg)
        st = patrol.patrol_once(self.root, self.db, self.cfg)
        self.assertEqual(st["pool_count"], 1)


class JudgeHotSwitchTests(unittest.TestCase):
    """判官模型热切换：update_judge_cfg 原子改配置 + load 反映 + .bak 留存。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = self.tmp.name
        os.makedirs(os.path.join(self.repo, "evolution"), exist_ok=True)
        with open(os.path.join(self.repo, "evolution", "evolution_config.json"), "w", encoding="utf-8") as f:
            json.dump({"enabled": True, "judge": {"mode": "client", "api_model": "old-model",
                                                  "api_url": "http://old/v1", "api_key": ""}}, f)

    def tearDown(self):
        self.tmp.cleanup()

    def test_hot_switch_model(self):
        out = update_judge_cfg(repo_root=self.repo, api_model="qwen2.5:7b")
        self.assertEqual(out["api_model"], "qwen2.5:7b")
        loaded = load_judge_cfg(self.repo)
        self.assertEqual(loaded["api_model"], "qwen2.5:7b")
        self.assertEqual(loaded["mode"], "client")

    def test_hot_switch_mode_and_url(self):
        out = update_judge_cfg(repo_root=self.repo, mode="api", api_url="http://127.0.0.1:11434/v1")
        self.assertEqual(out["mode"], "api")
        loaded = load_judge_cfg(self.repo)
        self.assertEqual(loaded["api_url"], "http://127.0.0.1:11434/v1")

    def test_invalid_mode_rejected(self):
        with self.assertRaises(ValueError):
            update_judge_cfg(repo_root=self.repo, mode="nonsense")
        self.assertEqual(load_judge_cfg(self.repo)["mode"], "client")

    def test_backup_created(self):
        update_judge_cfg(repo_root=self.repo, api_model="new-model")
        self.assertTrue(os.path.isfile(os.path.join(self.repo, "evolution", "evolution_config.json.bak")))


class ConsoleTests(unittest.TestCase):
    """运维台端点冒烟：overview / 图表聚合 / 判官配置 GET+热切换 POST / 首页 / 回环防护。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.repo = self.tmp.name
        self.db = FakeEvoDB()
        os.makedirs(os.path.join(self.repo, "evolution"), exist_ok=True)
        with open(os.path.join(self.repo, "evolution", "evolution_config.json"), "w", encoding="utf-8") as f:
            json.dump({"enabled": True, "judge": {"mode": "client", "api_model": "old"},
                       "base_url": "http://127.0.0.1:19999",
                       "storage_root": self.root, "daemon_home": os.path.join(self.root, "daemon"),
                       "mysql": {}, "thresholds": {"min_samples": 1}, "skill_targets": []}, f)
        sid, sha, _ = test_helpers.make_sample(self.root, "smp-c1")
        self.db.upsert_sample(sid, "samples/" + sid, sha, "accepted", "seg-1", "feature/x", 2, True)
        self.cfg = {"enabled": True, "base_url": "http://127.0.0.1:19999",
                    "storage_root": self.root, "daemon_home": os.path.join(self.root, "daemon"),
                    "mysql": {}, "thresholds": {"min_samples": 1}, "skill_targets": []}
        os.makedirs(self.cfg["daemon_home"], exist_ok=True)
        from console import make_handler
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.cfg, self.db, self.root, repo_root=self.repo))
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()

    def _get(self, path):
        with urllib.request.urlopen("http://127.0.0.1:%d%s" % (self.port, path), timeout=5) as r:
            return r.status, json.loads(r.read().decode("utf-8"))

    def _post(self, path, body, headers=None):
        h = {"content-type": "application/json"}
        if headers:
            h.update(headers)
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (self.port, path),
                                     data=json.dumps(body).encode("utf-8"),
                                     headers=h, method="POST")
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.loads(r.read().decode("utf-8"))

    def test_overview_includes_judge(self):
        code, data = self._get("/api/overview")
        self.assertEqual(code, 200)
        self.assertEqual(data["pool"]["count"], 1)
        self.assertTrue(data["pool"]["ready"])
        self.assertEqual(data["judge"]["api_model"], "old")

    def test_stats_aggregates(self):
        code, data = self._get("/api/stats")
        self.assertEqual(code, 200)
        self.assertIn("qcases", data)
        self.assertIn("rc_categories", data)

    def test_index_page_html(self):
        with urllib.request.urlopen("http://127.0.0.1:%d/" % self.port, timeout=5) as r:
            html = r.read().decode("utf-8")
        self.assertIn("自进化运维台", html)
        self.assertIn("判官模型", html)

    def test_hot_switch_via_console_post(self):
        out = self._post("/api/judge-config", {"api_model": "qwen2.5:7b",
                                               "api_url": "http://127.0.0.1:11434/v1"})
        self.assertTrue(out["ok"])
        self.assertEqual(out["api_model"], "qwen2.5:7b")
        loaded = load_judge_cfg(self.repo)
        self.assertEqual(loaded["api_model"], "qwen2.5:7b")

    def test_reject_browser_origin_on_post(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._post("/api/new-run", {}, headers={"Origin": "http://evil.example"})
        self.assertEqual(ctx.exception.code, 403)


if __name__ == "__main__":
    unittest.main()
