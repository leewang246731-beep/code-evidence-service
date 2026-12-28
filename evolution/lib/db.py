# -*- coding: utf-8 -*-
"""MySQL 账本（evo_* 五表 + evo_rootcause）。只存映射与状态，永不存大内容。
MySQL 不可用时：采集与进化一律拒绝执行（保守——宁可不入池，不要账实分离）。
测试用 FakeEvoDB 实现同一接口。"""
import json

SCHEMA = "schema.sql"


class EvoDB:
    # evo_run 审计字段（与 schema.sql / migrations/2026-12-28-evo_run-audit.sql 保持一致）
    RUN_AUDIT_FIELDS = (
        "baseline_sha256", "candidate_sha256", "sop_sha256", "gate_verdict",
        "judge_mode", "judge_model", "adopted_version", "adopted_by", "adopted_at",
    )

    def __init__(self, mysql_cfg):
        import pymysql  # 延迟导入：仅在真正使用 MySQL 时需要
        self.conn = pymysql.connect(
            host=mysql_cfg.get("host", "127.0.0.1"),
            port=int(mysql_cfg.get("port", 3306)),
            user=mysql_cfg.get("user"),
            password=mysql_cfg.get("password"),
            database=mysql_cfg.get("database", "gitnexus_rag"),
            charset="utf8mb4",
            autocommit=True,
        )

    @classmethod
    def connect_or_die(cls, mysql_cfg):
        try:
            return cls(mysql_cfg)
        except Exception as e:  # noqa: BLE001
            raise SystemExit("[evo] MySQL 连接失败：%s\n"
                             "自进化采用保守对账（账实不符即废弃），没有账本就不开工。"
                             "请确认 MySQL 已启动且账号在 evolution_config.json 中配置正确。" % e)

    def ensure_schema(self, schema_sql_path):
        with open(schema_sql_path, encoding="utf-8") as f:
            for stmt in f.read().split(";"):
                stmt = stmt.strip()
                if stmt and not stmt.startswith("--"):
                    self.query(stmt)

    def query(self, sql, args=None, fetch=False):
        with self.conn.cursor() as cur:
            cur.execute(sql, args or ())
            return cur.fetchall() if fetch else cur.rowcount

    # ---- evo_sample ----
    def upsert_sample(self, sample_id, dir_rel, manifest_sha256, status, segment_id, branch, level, consent):
        self.query(
            "INSERT INTO evo_sample (sample_id,dir_rel,manifest_sha256,status,task_segment_id,branch,"
            "dissatisfaction_level,consent) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
            "ON DUPLICATE KEY UPDATE dir_rel=VALUES(dir_rel),manifest_sha256=VALUES(manifest_sha256),"
            "status=VALUES(status),dissatisfaction_level=VALUES(dissatisfaction_level),consent=VALUES(consent)",
            (sample_id, dir_rel, manifest_sha256, status, segment_id, branch, level, 1 if consent else 0))

    def sample_status(self, sample_id):
        rows = self.query("SELECT status FROM evo_sample WHERE sample_id=%s", (sample_id,), fetch=True)
        return rows[0][0] if rows else None

    def accepted_samples_latest(self, limit):
        rows = self.query(
            "SELECT sample_id, dir_rel, manifest_sha256 FROM evo_sample "
            "WHERE status='accepted' ORDER BY created_at DESC, sample_id DESC LIMIT %s",
            (limit,), fetch=True)
        return [{"sample_id": r[0], "dir_rel": r[1], "manifest_sha256": r[2]} for r in rows]

    def accepted_count(self):
        return self.query("SELECT COUNT(*) FROM evo_sample WHERE status='accepted'", fetch=True)[0][0]

    def set_sample_discarded(self, sample_id, dir_rel):
        self.query("UPDATE evo_sample SET status='discarded' WHERE sample_id=%s", (sample_id,))
        self.add_discard("sample", sample_id, dir_rel, "对账失败（账实不符，废弃重新累计）")

    def add_discard(self, kind, ref_id, path_rel, reason):
        self.query("INSERT INTO evo_discard (kind,ref_id,path_rel,reason) VALUES (%s,%s,%s,%s)",
                   (kind, ref_id, path_rel, reason[:500]))

    def all_sample_mappings(self):
        rows = self.query("SELECT sample_id, dir_rel FROM evo_sample WHERE status IN ('pending','accepted')",
                          fetch=True)
        return {r[0]: r[1] for r in rows}

    # ---- evo_run ----
    def insert_run(self, run_id, dir_rel, snapshot_sha256, max_rounds):
        self.query("INSERT INTO evo_run (run_id,dir_rel,snapshot_sha256,status,max_rounds) "
                   "VALUES (%s,%s,%s,'created',%s)", (run_id, dir_rel, snapshot_sha256, max_rounds))

    def update_run(self, run_id, **fields):
        allowed = ["status", "rounds_used", "stop_reason"] + list(self.RUN_AUDIT_FIELDS)
        keys = [k for k in fields if k in allowed]
        if not keys:
            return
        sets = ", ".join("%s=%%s" % k for k in keys)
        self.query("UPDATE evo_run SET %s WHERE run_id=%%s" % sets,
                   tuple(fields[k] for k in keys) + (run_id,))

    def get_run(self, run_id):
        base = ["run_id", "dir_rel", "snapshot_sha256", "status", "rounds_used", "max_rounds", "stop_reason"]
        cols = base + list(self.RUN_AUDIT_FIELDS)
        try:
            rows = self.query("SELECT %s FROM evo_run WHERE run_id=%%s" % ",".join(cols), (run_id,), fetch=True)
        except Exception:  # noqa: BLE001 —— 旧库未执行迁移（缺审计列）时退回旧列
            cols = base
            rows = self.query("SELECT %s FROM evo_run WHERE run_id=%%s" % ",".join(cols), (run_id,), fetch=True)
        if not rows:
            return None
        d = dict(zip(cols, rows[0]))
        for k in self.RUN_AUDIT_FIELDS:
            d.setdefault(k, None)
        if hasattr(d.get("adopted_at"), "isoformat"):
            d["adopted_at"] = d["adopted_at"].isoformat(sep=" ", timespec="seconds")
        return d

    # ---- evo_run_case ----
    def upsert_case(self, run_id, round_no, sample_id, verdict, base_s, cand_s, dims, b_rel, c_rel):
        self.query(
            "INSERT INTO evo_run_case (run_id,round_no,sample_id,verdict,baseline_score,candidate_score,"
            "dims_json,baseline_reply_rel,candidate_reply_rel) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (run_id, round_no, sample_id, verdict, base_s, cand_s,
             json.dumps(dims, ensure_ascii=False) if dims else None, b_rel, c_rel))

    def cases_for_round(self, run_id, round_no):
        rows = self.query("SELECT sample_id,verdict,baseline_score,candidate_score,dims_json "
                          "FROM evo_run_case WHERE run_id=%s AND round_no=%s", (run_id, round_no), fetch=True)
        return [{"sample_id": r[0], "verdict": r[1], "baseline_score": r[2], "candidate_score": r[3],
                 "dims": json.loads(r[4]) if r[4] else None} for r in rows]

    # ---- evo_baseline ----
    def insert_baseline(self, version, policy_dir_rel, pointer_sha256, run_id, note):
        self.query("INSERT INTO evo_baseline (version,policy_dir_rel,pointer_sha256,run_id,note) "
                   "VALUES (%s,%s,%s,%s,%s)", (version, policy_dir_rel, pointer_sha256, run_id, note))

    def latest_baseline(self):
        rows = self.query("SELECT version,policy_dir_rel,pointer_sha256 FROM evo_baseline "
                          "ORDER BY version DESC LIMIT 1", fetch=True)
        if not rows:
            return None
        return {"version": rows[0][0], "policy_dir_rel": rows[0][1], "pointer_sha256": rows[0][2]}

    # ---- evo_rootcause ----
    def upsert_rootcause(self, rc_id, run_id, cluster_id, category, summary, priority, status, refs):
        self.query(
            "INSERT INTO evo_rootcause (rc_id,run_id,cluster_id,category,summary,priority,status,sample_refs_json) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE summary=VALUES(summary),"
            "priority=VALUES(priority),status=VALUES(status),sample_refs_json=VALUES(sample_refs_json)",
            (rc_id, run_id, cluster_id, category, summary, priority, status,
             json.dumps(refs, ensure_ascii=False) if refs else None))

    def queued_rootcauses(self, run_id, limit):
        rows = self.query("SELECT rc_id,cluster_id,category,summary,priority,sample_refs_json FROM evo_rootcause "
                          "WHERE run_id=%s AND status='queued' ORDER BY priority ASC LIMIT %s",
                          (run_id, limit), fetch=True)
        return [{"rc_id": r[0], "cluster_id": r[1], "category": r[2], "summary": r[3],
                 "priority": r[4], "sample_refs": json.loads(r[5]) if r[5] else []} for r in rows]

    def set_rootcause_status(self, rc_id, status):
        self.query("UPDATE evo_rootcause SET status=%s WHERE rc_id=%s", (status, rc_id))


class FakeEvoDB:
    """测试替身：与 EvoDB 相同接口的内存实现。"""

    def __init__(self):
        self.samples = {}
        self.runs = {}
        self.cases = []
        self.baselines = []
        self.rootcauses = {}
        self.discards = []

    def ensure_schema(self, p):
        pass

    def query(self, *a, **k):
        raise NotImplementedError("FakeEvoDB 请使用专用方法")

    def upsert_sample(self, sample_id, dir_rel, manifest_sha256, status, segment_id, branch, level, consent):
        self.samples[sample_id] = {"dir_rel": dir_rel, "manifest_sha256": manifest_sha256,
                                   "status": status, "segment_id": segment_id, "branch": branch,
                                   "level": level, "consent": consent, "created_at": "t"}

    def sample_status(self, sample_id):
        s = self.samples.get(sample_id)
        return s["status"] if s else None

    def accepted_samples_latest(self, limit):
        acc = [(k, v) for k, v in self.samples.items() if v["status"] == "accepted"]
        acc.sort(key=lambda kv: kv[1]["created_at"], reverse=True)
        return [{"sample_id": k, "dir_rel": v["dir_rel"], "manifest_sha256": v["manifest_sha256"]}
                for k, v in acc[:limit]]

    def accepted_count(self):
        return sum(1 for v in self.samples.values() if v["status"] == "accepted")

    def set_sample_discarded(self, sample_id, dir_rel):
        if sample_id in self.samples:
            self.samples[sample_id]["status"] = "discarded"
        self.add_discard("sample", sample_id, dir_rel, "对账失败")

    def add_discard(self, kind, ref_id, path_rel, reason):
        self.discards.append({"kind": kind, "ref_id": ref_id, "path_rel": path_rel, "reason": reason})

    def all_sample_mappings(self):
        return {k: v["dir_rel"] for k, v in self.samples.items() if v["status"] in ("pending", "accepted")}

    def insert_run(self, run_id, dir_rel, snapshot_sha256, max_rounds):
        self.runs[run_id] = {"dir_rel": dir_rel, "snapshot_sha256": snapshot_sha256,
                             "status": "created", "rounds_used": 0, "max_rounds": max_rounds,
                             "stop_reason": None,
                             "baseline_sha256": None, "candidate_sha256": None, "sop_sha256": None,
                             "gate_verdict": None, "judge_mode": None, "judge_model": None,
                             "adopted_version": None, "adopted_by": None, "adopted_at": None}

    def update_run(self, run_id, **fields):
        self.runs[run_id].update(fields)

    def get_run(self, run_id):
        r = self.runs.get(run_id)
        if not r:
            return None
        r = dict(r)
        r["run_id"] = run_id
        return r

    def upsert_case(self, run_id, round_no, sample_id, verdict, base_s, cand_s, dims, b_rel, c_rel):
        self.cases.append({"run_id": run_id, "round_no": round_no, "sample_id": sample_id,
                           "verdict": verdict, "baseline_score": base_s, "candidate_score": cand_s,
                           "dims": dims, "baseline_reply_rel": b_rel, "candidate_reply_rel": c_rel})

    def cases_for_round(self, run_id, round_no):
        return [{k: v for k, v in c.items() if k in ("sample_id", "verdict", "baseline_score",
                "candidate_score", "dims")} for c in self.cases
                if c["run_id"] == run_id and c["round_no"] == round_no]

    def insert_baseline(self, version, policy_dir_rel, pointer_sha256, run_id, note):
        self.baselines.append({"version": version, "policy_dir_rel": policy_dir_rel,
                               "pointer_sha256": pointer_sha256, "run_id": run_id, "note": note})

    def latest_baseline(self):
        if not self.baselines:
            return None
        b = sorted(self.baselines, key=lambda x: -x["version"])[0]
        return {"version": b["version"], "policy_dir_rel": b["policy_dir_rel"],
                "pointer_sha256": b["pointer_sha256"]}

    def upsert_rootcause(self, rc_id, run_id, cluster_id, category, summary, priority, status, refs):
        self.rootcauses[rc_id] = {"run_id": run_id, "cluster_id": cluster_id, "category": category,
                                  "summary": summary, "priority": priority, "status": status,
                                  "sample_refs": refs or []}

    def queued_rootcauses(self, run_id, limit):
        q = [dict(v, rc_id=k) for k, v in self.rootcauses.items()
             if v["run_id"] == run_id and v["status"] == "queued"]
        q.sort(key=lambda x: x["priority"])
        return q[:limit]

    def set_rootcause_status(self, rc_id, status):
        self.rootcauses[rc_id]["status"] = status
