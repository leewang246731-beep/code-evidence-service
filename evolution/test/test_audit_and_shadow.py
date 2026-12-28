# -*- coding: utf-8 -*-
"""P1 补齐项测试（docs/adr/0004）：
1) evo_run 审计字段：schema / migration / EvoDB.update_run / EvoDB.get_run（含旧库回退）；
2) SOP 影子模式（sop_shadow 默认 true）：adopt 只落影子目录不碰客户端 SKILL.md；promote_sop 传播；
3) sop_shadow=false 时保持旧行为（直接传播）；prev_pointer_sha256 串联。
"""
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
EVO = os.path.dirname(HERE)
sys.path.insert(0, EVO)
sys.path.insert(0, os.path.join(EVO, "lib"))

from lib import adopter  # noqa: E402
from lib import db as db_mod  # noqa: E402


class SchemaAndDbTests(unittest.TestCase):
    def test_schema_and_migration_have_audit_columns(self):
        schema = open(os.path.join(EVO, "schema.sql"), encoding="utf-8").read()
        mig_path = os.path.join(EVO, "migrations", "2026-12-28-evo_run-audit.sql")
        self.assertTrue(os.path.isfile(mig_path), "缺少迁移 SQL")
        mig = open(mig_path, encoding="utf-8").read()
        for col in ("baseline_sha256", "candidate_sha256", "sop_sha256", "gate_verdict",
                    "judge_mode", "judge_model", "adopted_version", "adopted_by", "adopted_at"):
            self.assertIn(col, schema)
            self.assertIn(col, mig)

    def _db(self, responder):
        db = db_mod.EvoDB.__new__(db_mod.EvoDB)  # 跳过 __init__（不连 MySQL）
        db.calls = []

        def q(sql, args=None, fetch=False):
            db.calls.append((sql, args))
            return responder(sql, args, fetch)

        db.query = q
        return db

    def test_update_run_allows_audit_fields_and_skips_unknown(self):
        db = self._db(lambda sql, args, fetch: 1)
        db.update_run("run-1", status="completed", candidate_sha256="a" * 64, baseline_sha256="b" * 64,
                      gate_verdict="PASS", judge_mode="api", judge_model="qwen", adopted_version=2,
                      adopted_by="auto", adopted_at="2026-12-28 00:00:00", bogus="x")
        sql, args = db.calls[0]
        for col in ("status=", "candidate_sha256=", "baseline_sha256=", "gate_verdict=",
                    "judge_mode=", "judge_model=", "adopted_version=", "adopted_by=", "adopted_at="):
            self.assertIn(col, sql)
        self.assertNotIn("bogus", sql)
        self.assertEqual(len(args), 10)  # 9 fields + run_id
        self.assertEqual(args[-1], "run-1")

    def test_get_run_returns_audit_fields(self):
        row = ("run-1", "runs/run-1", "s" * 64, "completed", 1, 5, "budget",
               "b" * 64, "c" * 64, "d" * 64, "PASS", "api", "qwen", 2, "auto", "2026-12-28 00:00:00")
        db = self._db(lambda sql, args, fetch: [row])
        got = db.get_run("run-1")
        self.assertEqual(got["candidate_sha256"], "c" * 64)
        self.assertEqual(got["judge_model"], "qwen")
        self.assertEqual(got["adopted_by"], "auto")

    def test_get_run_falls_back_when_audit_columns_missing(self):
        row = ("run-1", "runs/run-1", "s" * 64, "running", 0, 5, None)

        def responder(sql, args, fetch):
            if "candidate_sha256" in sql:
                raise RuntimeError("Unknown column 'candidate_sha256'")
            return [row]

        db = self._db(responder)
        got = db.get_run("run-1")
        self.assertEqual(got["status"], "running")
        self.assertIsNone(got["candidate_sha256"])


class SopShadowTests(unittest.TestCase):
    def _mk_env(self, td):
        daemon_home = os.path.join(td, "daemon")
        rag = os.path.join(daemon_home, "rag")
        os.makedirs(rag, exist_ok=True)
        with open(os.path.join(rag, "rag_policy.json"), "w", encoding="utf-8") as f:
            f.write("{}")
        with open(os.path.join(rag, "domain_words.txt"), "w", encoding="utf-8") as f:
            f.write("词一\n")
        cand = os.path.join(td, "cand")
        os.makedirs(cand, exist_ok=True)
        with open(os.path.join(cand, "rag_policy.json"), "w", encoding="utf-8") as f:
            f.write('{"rel": {"vec_strong": 0.71}}')
        with open(os.path.join(cand, "domain_words.txt"), "w", encoding="utf-8") as f:
            f.write("词二\n")
        sop = os.path.join(td, "sop.md")
        with open(sop, "w", encoding="utf-8") as f:
            f.write("- 规则：查不到时先看 rag.status")
        target = os.path.join(td, "client", "code-evidence")
        os.makedirs(target, exist_ok=True)
        with open(os.path.join(target, "SKILL.md"), "w", encoding="utf-8") as f:
            f.write("# 原始 SOP\n正文不可丢。\n")
        storage = os.path.join(td, "storage")
        os.makedirs(storage, exist_ok=True)
        return daemon_home, cand, sop, target, storage

    def _run_adopt(self, cfg, cand, run_id, db, storage, sop):
        orig = adopter.restart_rag
        adopter.restart_rag = lambda c, timeout=90: (True, "stub")  # 不真的重启服务
        try:
            return adopter.adopt(cfg, cand, run_id, db, storage, sop_addendum_path=sop,
                                 backup_dir=os.path.join(storage, "runs", run_id, "policy-baseline"))
        finally:
            adopter.restart_rag = orig

    def test_default_shadow_does_not_touch_client_skill(self):
        with tempfile.TemporaryDirectory() as td:
            daemon_home, cand, sop, target, storage = self._mk_env(td)
            cfg = {"daemon_home": daemon_home, "skill_targets": [target],
                   "rag_base_url": "http://127.0.0.1:59999",
                   "rag_health_url": "http://127.0.0.1:59999/rag/health"}
            db = db_mod.FakeEvoDB()
            before = open(os.path.join(target, "SKILL.md"), encoding="utf-8").read()
            r = self._run_adopt(cfg, cand, "run-shadow-1", db, storage, sop)
            self.assertTrue(r["ok"], r)
            self.assertEqual(r["sop_propagated"], [])
            self.assertEqual(len(r.get("sop_shadowed", [])), 1)
            self.assertTrue(os.path.isfile(r["sop_shadowed"][0]))
            self.assertIn("sop_promote_cmd", r)
            self.assertIn("prev_pointer_sha256", r)
            self.assertEqual(open(os.path.join(target, "SKILL.md"), encoding="utf-8").read(), before)
            # 人审后 promote → 传播到 SKILL.md
            p = adopter.promote_sop(cfg, storage, "run-shadow-1")
            self.assertTrue(p["ok"], p)
            self.assertEqual(p["failed"], [])
            after = open(os.path.join(target, "SKILL.md"), encoding="utf-8").read()
            self.assertIn("自进化增补（run-shadow-1）", after)
            self.assertIn("rag.status", after)
            # rollback 还原
            rb = adopter.rollback_sop([target], "run-shadow-1")
            self.assertEqual(rb["removed"], [target])
            self.assertEqual(open(os.path.join(target, "SKILL.md"), encoding="utf-8").read(), before)

    def test_shadow_off_keeps_old_propagate_behaviour(self):
        with tempfile.TemporaryDirectory() as td:
            daemon_home, cand, sop, target, storage = self._mk_env(td)
            cfg = {"daemon_home": daemon_home, "skill_targets": [target], "sop_shadow": False,
                   "rag_base_url": "http://127.0.0.1:59999",
                   "rag_health_url": "http://127.0.0.1:59999/rag/health"}
            db = db_mod.FakeEvoDB()
            r1 = self._run_adopt(cfg, cand, "run-old-1", db, storage, sop)
            self.assertTrue(r1["ok"], r1)
            self.assertTrue(r1["sop_propagated"])
            self.assertNotIn("sop_shadowed", r1)
            text = open(os.path.join(target, "SKILL.md"), encoding="utf-8").read()
            self.assertIn("自进化增补（run-old-1）", text)
            # 第二次转正：prev_pointer_sha256 应等于第一次的 pointer
            r2 = self._run_adopt(cfg, cand, "run-old-2", db, storage, sop)
            self.assertEqual(r2["prev_pointer_sha256"], r1["pointer_sha256"])

    def test_promote_without_shadow_file_fails_cleanly(self):
        with tempfile.TemporaryDirectory() as td:
            res = adopter.promote_sop({"skill_targets": []}, td, "run-none")
            self.assertFalse(res["ok"])
            self.assertIn("没有影子 SOP 增补", res["reason"])

    def test_stage_sop_shadow_missing_source_returns_none(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertIsNone(adopter.stage_sop_shadow(os.path.join(td, "nope.md"), td, "run-x"))


if __name__ == "__main__":
    unittest.main()
