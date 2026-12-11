# -*- coding: utf-8 -*-
"""对账器单测：账实一致的四种情形 + trash/审计 + 池子语义。"""
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
from lib import layout  # noqa: E402
from lib import reconciler as rec  # noqa: E402
from lib.db import FakeEvoDB  # noqa: E402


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


class ReconcilerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.db = FakeEvoDB()
        self.cfg = {"thresholds": {"min_samples": 1}}

    def tearDown(self):
        self.tmp.cleanup()

    def test_healthy_sample_passes_and_counts(self):
        sid, sha, _ = make_sample(self.root, "smp-ok")
        self.db.upsert_sample(sid, "samples/" + sid, sha, "accepted", "seg-1", "feature/x", 2, True)
        st = rec.reconcile(self.root, self.db, self.cfg)
        self.assertEqual(st["clean"], 1)
        self.assertEqual(st["discarded"], 0)
        self.assertTrue(st["pool_ready"])

    def test_missing_manifest_discarded_to_trash(self):
        sid, sha, _ = make_sample(self.root, "smp-bad")
        self.db.upsert_sample(sid, "samples/" + sid, sha, "accepted", "seg-1", None, 2, True)
        os.remove(os.path.join(self.root, "samples", sid, "manifest.json"))
        st = rec.reconcile(self.root, self.db, self.cfg)
        self.assertEqual(st["discarded"], 1)
        self.assertEqual(self.db.sample_status(sid), "discarded")
        self.assertTrue(self.db.discards)
        self.assertIn("trash", os.listdir(self.root))
        self.assertFalse(st["pool_ready"])  # 废弃后池子归零，重新累计

    def test_tampered_file_hash_mismatch_discarded(self):
        sid, sha, _ = make_sample(self.root, "smp-tamper")
        self.db.upsert_sample(sid, "samples/" + sid, sha, "accepted", "seg-1", None, 2, True)
        with open(os.path.join(self.root, "samples", sid, "reply", "evidence.json"), "w") as f:
            f.write('{"status":"tampered"}')
        st = rec.reconcile(self.root, self.db, self.cfg)
        self.assertEqual(st["discarded"], 1)
        self.assertEqual(self.db.sample_status(sid), "discarded")

    def test_orphan_dir_moved_to_trash(self):
        make_sample(self.root, "smp-orphan", consent=False)
        st = rec.reconcile(self.root, self.db, self.cfg)
        self.assertEqual(st["orphans"], 1)
        self.assertTrue(self.db.discards and self.db.discards[0]["kind"] == "orphan_dir")

    def test_missing_consent_discarded(self):
        sid, sha, _ = make_sample(self.root, "smp-noconsent", consent=False)
        self.db.upsert_sample(sid, "samples/" + sid, sha, "accepted", "seg-1", None, 2, True)
        st = rec.reconcile(self.root, self.db, self.cfg)
        self.assertEqual(st["discarded"], 1)

    def test_mapped_dir_missing_discarded(self):
        sid, sha, _ = make_sample(self.root, "smp-gone")
        self.db.upsert_sample(sid, "samples/" + sid, sha, "accepted", "seg-1", None, 2, True)
        import shutil
        shutil.rmtree(os.path.join(self.root, "samples", sid))
        st = rec.reconcile(self.root, self.db, self.cfg)
        self.assertEqual(st["discarded"], 1)
        self.assertEqual(self.db.sample_status(sid), "discarded")

    def test_unregistered_extra_file_discards(self):
        sid, sha, _ = make_sample(self.root, "smp-extra", extra_file=True)
        self.db.upsert_sample(sid, "samples/" + sid, sha, "accepted", "seg-1", None, 2, True)
        st = rec.reconcile(self.root, self.db, self.cfg)
        self.assertEqual(st["discarded"], 1)  # 清单外文件同样废弃（保守）


if __name__ == "__main__":
    unittest.main()
