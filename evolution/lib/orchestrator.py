# -*- coding: utf-8 -*-
"""自进化 loop 调度器：任务包协议 + 阶段状态机。

设计：调度器自己是确定性的，**不含任何 LLM 调用**——所有需要智能的部分
（根因挖掘、补丁生成、考场重答、判官打分）都封装成「任务包」交给客户端 AI
（工具默认模型的子智能体）执行，结果回填后调度器推进到下一阶段。

阶段机（每个 run）：
  material_check → rootcause → patch → replay_baseline → apply_candidate
  → replay_candidate → restore_baseline → judge → gate
  → 通过: adopt → 下一轮（或完成） ｜ 拒绝: 尝试计数 → 下一轮 / 停止

任务包落盘：runs/<run_id>/tasks/<task_id>/task.json + instructions.md
结果回填：  runs/<run_id>/tasks/<task_id>/result.json
`step()` 幂等可重入：每次调用推进"当前可推进的一步"；未回填的任务包让它等待。
跨轮防重做：根因簇以 content 签名记账尝试次数，同一簇两次未通过即 exhausted。
"""
import hashlib
import json
import os

from . import layout
from . import gate as gate_mod
from . import reconciler as rec_mod
from . import adopter as adopter_mod
from .judge import _citation_ok

PHASES = ["material_check", "rootcause", "patch", "replay_baseline", "apply_candidate",
          "replay_candidate", "restore_baseline", "judge", "gate"]
STATIC_CHECK_LIMITS = {"sop_addendum_max_lines": 60}
RC_MAX_ATTEMPTS = 2


def _sig(category, summary):
    """簇签名：跨轮识别同一根因簇（防同一补丁被反复尝试）。"""
    return hashlib.sha1((category + "|" + summary).encode("utf-8")).hexdigest()[:12]


# ---------- 状态与任务包 ----------
def _state_path(run_dir):
    return os.path.join(run_dir, "state.json")


def load_state(run_dir):
    with open(_state_path(run_dir), encoding="utf-8") as f:
        return json.load(f)


def save_state(run_dir, state):
    with open(_state_path(run_dir), "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def _tasks_dir(run_dir):
    return os.path.join(run_dir, "tasks")


def emit_task(run_dir, run_id, ttype, payload, instructions):
    tid = layout.new_id("task", run_id, ttype, payload)
    td = os.path.join(_tasks_dir(run_dir), tid)
    os.makedirs(td, exist_ok=True)
    with open(os.path.join(td, "task.json"), "w", encoding="utf-8") as f:
        json.dump({"task_id": tid, "run_id": run_id, "type": ttype, "status": "pending",
                   "payload": payload}, f, ensure_ascii=False, indent=2)
    with open(os.path.join(td, "instructions.md"), "w", encoding="utf-8") as f:
        f.write(instructions)
    return {"task_id": tid, "type": ttype}


def task_result(run_dir, task_id):
    p = os.path.join(_tasks_dir(run_dir), task_id, "result.json")
    if not os.path.isfile(p):
        return None
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def pending_tasks(run_dir):
    out = []
    tdir = _tasks_dir(run_dir)
    if not os.path.isdir(tdir):
        return out
    for tid in sorted(os.listdir(tdir)):
        p = os.path.join(tdir, tid, "task.json")
        if os.path.isfile(p) and not os.path.isfile(os.path.join(tdir, tid, "result.json")):
            with open(p, encoding="utf-8") as f:
                out.append(json.load(f))
    return out


def results_of_type(run_dir, ttype):
    out = []
    tdir = _tasks_dir(run_dir)
    if not os.path.isdir(tdir):
        return None, out
    ids = []
    for tid in sorted(os.listdir(tdir)):
        p = os.path.join(tdir, tid, "task.json")
        if not os.path.isfile(p):
            continue
        with open(p, encoding="utf-8") as f:
            t = json.load(f)
        if t["type"] != ttype:
            continue
        ids.append(tid)
        rp = os.path.join(tdir, tid, "result.json")
        if not os.path.isfile(rp):
            return None, ids  # 有未回填的同类任务 → 整类等待
        with open(rp, encoding="utf-8") as f:
            out.append({"task_id": tid, "task": t, "result": json.load(f)})
    return out, ids


def _reply_path(run_dir, sample_id, side):
    return os.path.join(run_dir, "replies", sample_id, side + ".json")


def _load_reply(run_dir, sample_id, side):
    p = _reply_path(run_dir, sample_id, side)
    if not os.path.isfile(p):
        return None
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def _save_reply(run_dir, sample_id, side, data):
    p = _reply_path(run_dir, sample_id, side)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


# ---------- 指令模板 ----------
INSTRUCTIONS = {
    "rootcause": """# 根因挖掘与聚类任务
1. 逐条阅读 payload.samples 列出的样本目录（本地路径），重点对比「用户追问/纠正」与「服务当时的回复」。
2. 提炼根因：服务为什么没能一次性帮上忙（词典缺词 / SOP 缺规则 / 相关度阈值过严 / 引用格式缺失 / 空结果处理不当…）。
3. 清洗：丢掉「用户自己表述错误」「过于个案无通用性」「与其他根因重复」的条目。
4. 聚类：按成因归簇，同簇共用一个 category 与 cluster_id。
result.json：{"clusters":[{"cluster_id":"cl-…","category":"retrieval:oov_missing","summary":"…","sample_ids":["smp-…"]}]}
保守要求：宁缺毋滥；不确定的根因不要输出。""",
    "patch": """# 候选策略补丁任务
针对 payload.cluster（一个簇）与其证据，产出**候选服务状态**（只许改策略层，不许改引擎代码）：
- 可改文件：rag_policy.json（rel/vec_weak_min/weights/generic_terms_add|remove）、
  domain_words.txt（一行一词）、SOP 增补（sop_addendum 将追加进技能 SKILL.md）
- 通用性要求：补丁针对"这一类问题"而不是"这一道题"；阈值调整幅度建议 ≤0.05；新词典词必须出现在样本证据里。
result.json：{"files": {"rag_policy.json": {"rel": {…}, "weights": {…}, …},
                         "domain_words.txt": "词1\\n词2"},
               "sop_addendum": "### 自进化增补\\n- …", "rationale": "…"}""",
    "replay": """# 重塑考场（裸答，严禁参考任何历史上下文）
payload.question 是一道历史考题。请**当作第一次听到**：
1. 使用当前证据服务（payload.base_url）回答：先 /evidence（branch 见 payload），引用必须带 分支+路径:行号。
2. 严禁读取/复述 payload 之外的历史会话内容与旧结论。
3. result.json：{"question_id": "…", "reply": "给用户的完整回答",
                 "service_calls": [{"endpoint": "/evidence", "raw": {…原始 JSON…}}],
                 "hard": {"line_verified_total": 0, "line_verified_ok": 0,
                          "citations": [["分支","相对路径",行号], …]}}""",
    "judge": """# 判官打分（LLM-as-Judge，逐维度独立评分）
对比 payload.baseline_reply 与 payload.candidate_reply（同题同分支），每个维度对两侧各打 0..1 分 + 一句 rationale。
payload.dims 里 hard=true 的维度不要自行评分——直接采用 payload.hard_metrics 提供的数值。
保守：证据缺失/无法比较 → 低分并说明。
result.json：{"sample_id": "…",
              "baseline_dims": {"<维度>": {"score": 0.0, "rationale": "…"}, …},
              "candidate_dims": {…同构…}}""",
}


# ---------- 发起 ----------
def new_run(db, cfg, storage_root):
    th = cfg.get("thresholds", {})
    need = int(th.get("min_samples", 20))
    window = int(th.get("eval_window", 20))
    rec = rec_mod.reconcile(storage_root, db, cfg)
    if not rec["pool_ready"]:
        return {"ok": False, "reason": "素材池不足（accepted=%d < %d）；对账：%s" % (rec["pool_count"], need, rec)}
    questions = db.accepted_samples_latest(window)
    if len(questions) < need:
        return {"ok": False, "reason": "对账后可评测样本 %d < %d" % (len(questions), need)}
    # 题面文本来自各样本 manifest（对账已校验其完整性）
    for q in questions:
        mp = os.path.join(storage_root, q["dir_rel"].replace("/", os.sep), "manifest.json")
        try:
            with open(mp, encoding="utf-8") as f:
                q["question"] = json.load(f).get("question", "")
        except Exception:
            q["question"] = ""
    run_id = layout.new_id("run", "evo", tuple(q["sample_id"] for q in questions))
    rd = layout.run_dir(storage_root, run_id)
    os.makedirs(rd, exist_ok=True)
    snap_meta = {
        "run_id": run_id,
        "questions": [{"sample_id": q["sample_id"], "dir_rel": q["dir_rel"],
                       "manifest_sha256": q["manifest_sha256"]} for q in questions],
        "policy_fingerprint": {name: layout.sha256_file(os.path.join(cfg["daemon_home"], "rag", name))
                               for name in cfg.get("policy_files", [])
                               if os.path.isfile(os.path.join(cfg["daemon_home"], "rag", name))},
        "thresholds": th, "base_url": cfg.get("base_url"),
    }
    _, snap_sha = layout.build_run_snapshot(rd, snap_meta)
    db.insert_run(run_id, os.path.relpath(rd, storage_root).replace(os.sep, "/"), snap_sha,
                  int(th.get("max_rounds", 5)))
    save_state(rd, {"run_id": run_id, "phase": "material_check", "round_no": 0, "streak": 0,
                    "adopted": 0,
                    "questions": [{"sample_id": q["sample_id"], "question": q.get("question", "")}
                                  for q in questions],
                    "questions_map": {q["sample_id"]: q.get("question", "") for q in questions},
                    "rc_attempts": {}, "cluster_sig_rc": {}, "packets_total": 0, "replies": {},
                    "replay_baseline_tasks": [], "replay_candidate_tasks": [], "judge_tasks": []})
    db.update_run(run_id, status="running")
    return {"ok": True, "run_id": run_id, "reconcile": rec, "questions": len(questions)}


# ---------- 单步推进 ----------
def step(db, cfg, storage_root, run_id):
    rd = layout.run_dir(storage_root, run_id)
    st = load_state(rd)
    run = db.get_run(run_id)
    if not run:
        return {"action": "error", "detail": "run 不在账本中"}
    if run["status"] in ("completed", "failed", "cancelled"):
        return {"action": "done", "detail": "run 已结束（%s）" % run["status"]}
    th = cfg.get("thresholds", {})
    phase = st["phase"]

    if phase == "material_check":
        rec = rec_mod.reconcile(storage_root, db, cfg)
        if not rec["pool_ready"]:
            return {"action": "blocked", "detail": "对账后素材池不足: %s" % rec}
        pk = emit_task(rd, run_id, "rootcause",
                       {"samples": [{"sample_id": q["sample_id"], "dir_rel": q["dir_rel"]}
                                    for q in db.accepted_samples_latest(int(th.get("eval_window", 20)))]},
                       INSTRUCTIONS["rootcause"])
        st["phase"] = "rootcause"
        st["packets_total"] += 1
        save_state(rd, st)
        return {"action": "emitted", "task_id": pk["task_id"], "phase": "rootcause"}

    if phase == "rootcause":
        results, _ = results_of_type(rd, "rootcause")
        if results is None:
            return {"action": "waiting", "detail": "等待根因任务回填"}
        clusters = []
        for r in results:
            clusters.extend(r["result"].get("clusters") or [])
        attempts = st.setdefault("rc_attempts", {})
        sig_rc = st.setdefault("cluster_sig_rc", {})
        registered = 0
        for cl in clusters:
            sig = _sig(cl.get("category", ""), cl.get("summary", ""))
            rc_id = sig_rc.get(sig) or layout.new_id("rc", run_id, sig)
            sig_rc[sig] = rc_id
            prior = attempts.get(sig, 0)
            status = "discarded" if prior >= RC_MAX_ATTEMPTS else "queued"
            db.upsert_rootcause(rc_id, run_id, cl["cluster_id"], cl.get("category", "uncategorized"),
                                cl.get("summary", ""), 100 + prior, status, cl.get("sample_ids"))
            registered += 1
        top = db.queued_rootcauses(run_id, int(th.get("top_clusters_per_round", 5)))
        if not top:
            db.update_run(run_id, status="completed", stop_reason="root_pool_exhausted")
            return {"action": "done", "detail": "根因池为空（无可行动根因或全部尝试用尽）——run 完成"}
        for rc in top:
            emit_task(rd, run_id, "patch",
                      {"cluster": {k: rc[k] for k in ("rc_id", "cluster_id", "category", "summary")},
                       "policy_files": {name: _read_policy(cfg, name) for name in cfg.get("policy_files", [])}},
                      INSTRUCTIONS["patch"])
            st["packets_total"] += 1
        st["phase"] = "patch"
        save_state(rd, st)
        return {"action": "emitted", "patch_tasks": len(top), "phase": "patch"}

    if phase == "patch":
        results, _ = results_of_type(rd, "patch")
        if results is None:
            return {"action": "waiting", "detail": "等待补丁任务回填"}
        cand_dir = os.path.join(rd, "policy-candidate")
        os.makedirs(cand_dir, exist_ok=True)
        problems, patch_meta, patch_rc_ids = [], [], []
        sop_text = None
        for r in results:
            payload = r["task"]["payload"]
            rc_id = (payload.get("cluster") or {}).get("rc_id")
            if rc_id:
                patch_rc_ids.append(rc_id)
            files = (r["result"] or {}).get("files") or {}
            for name, content in files.items():
                if name == "rag_policy.json":
                    try:
                        body = json.loads(json.dumps(content))
                        if not isinstance(body, dict):
                            raise ValueError("顶层必须是对象")
                        with open(os.path.join(cand_dir, name), "w", encoding="utf-8") as f:
                            json.dump(body, f, ensure_ascii=False, indent=2)
                    except Exception as e:  # noqa: BLE001
                        problems.append("rag_policy.json 非法: %s" % e)
                elif name == "domain_words.txt":
                    lines = [ln.strip() for ln in str(content).splitlines()
                             if ln.strip() and not ln.strip().startswith("#")]
                    if len(lines) != len(set(lines)):
                        problems.append("domain_words.txt 存在重复词")
                    with open(os.path.join(cand_dir, name), "w", encoding="utf-8") as f:
                        f.write("\n".join(lines) + "\n")
                else:
                    problems.append("补丁试图修改未授权文件: %s" % name)
            addendum = (r["result"] or {}).get("sop_addendum")
            if addendum:
                if len(addendum.splitlines()) > STATIC_CHECK_LIMITS["sop_addendum_max_lines"]:
                    problems.append("SOP 增补超过 %d 行" % STATIC_CHECK_LIMITS["sop_addendum_max_lines"])
                sop_text = (sop_text or "") + "\n\n" + addendum
            patch_meta.append({"task_id": r["task_id"], "rc_id": rc_id,
                               "rationale": (r["result"] or {}).get("rationale", "")})
        if problems:
            return {"action": "static-check-failed", "detail": problems}
        if sop_text:
            with open(os.path.join(cand_dir, "SKILL.md"), "a", encoding="utf-8") as f:
                f.write("\n\n" + sop_text + "\n")
        with open(os.path.join(cand_dir, "candidate-meta.json"), "w", encoding="utf-8") as f:
            json.dump({"patches": patch_meta, "round_no": st["round_no"] + 1}, f, ensure_ascii=False, indent=2)
        st["patch_rc_ids"] = patch_rc_ids
        st["patch_meta"] = patch_meta
        st["phase"] = "replay_baseline"
        save_state(rd, st)
        return {"action": "candidate-ready", "candidate_dir": cand_dir, "phase": "replay_baseline"}

    if phase == "replay_baseline":
        _emit_replays(rd, st, cfg, candidate=False)
        st["phase"] = "replay_baseline_wait"
        save_state(rd, st)
        return {"action": "emitted", "replays": len(st["replay_baseline_tasks"]), "phase": st["phase"]}

    if phase == "replay_baseline_wait":
        results, _ = results_of_type(rd, "replay")
        if results is None:
            return {"action": "waiting", "detail": "等待基线侧考场重答（%d 题）" % len(st.get("replay_baseline_tasks", []))}
        _store_replays(rd, results, side="baseline")
        st["phase"] = "apply_candidate"
        save_state(rd, st)
        return {"action": "advance", "phase": "apply_candidate"}

    if phase == "apply_candidate":
        cand_dir = os.path.join(rd, "policy-candidate")
        # 本轮基线 = 此刻正在服务的策略。先备份，再换候选——
        # 拒绝时 restore 用它；转正后它就是 audit 里的旧基线。
        adopter_mod.backup_policy_files(cfg["daemon_home"], os.path.join(rd, "policy-baseline"))
        adopter_mod.apply_candidate(cfg["daemon_home"], cand_dir)
        ok, detail = adopter_mod.restart_rag(cfg)
        if not ok:
            adopter_mod.restore_policy(cfg["daemon_home"], os.path.join(rd, "policy-baseline"))
            adopter_mod.restart_rag(cfg)
            db.update_run(run_id, status="failed", stop_reason="candidate_restart_failed")
            return {"action": "failed", "detail": "候选重启验收失败（已自动回滚基线策略）: " + detail}
        st["phase"] = "replay_candidate"
        save_state(rd, st)
        return {"action": "advance", "phase": "replay_candidate"}

    if phase == "replay_candidate":
        _emit_replays(rd, st, cfg, candidate=True)
        st["phase"] = "replay_candidate_wait"
        save_state(rd, st)
        return {"action": "emitted", "replays": len(st["replay_candidate_tasks"]), "phase": st["phase"]}

    if phase == "replay_candidate_wait":
        results, _ = results_of_type(rd, "replay")
        if results is None:
            return {"action": "waiting", "detail": "等待候选侧考场重答（%d 题）" % len(st.get("replay_candidate_tasks", []))}
        _store_replays(rd, results, side="candidate")
        adopter_mod.restore_policy(cfg["daemon_home"], os.path.join(rd, "policy-baseline"))
        adopter_mod.restart_rag(cfg)  # 评卷期间服务回到基线态
        st["phase"] = "judge"
        save_state(rd, st)
        return {"action": "advance", "phase": "judge"}

    if phase == "judge":
        # 判官双模式：client = 任务包交给客户端 AI（工具默认模型）；api = 服务端直连
        # 用户配置的 OpenAI 兼容接口。两种模式产出同构结果，共用同一条 _finish_judge。
        if (cfg.get("judge") or {}).get("mode") == "api":
            from .judge import JudgeAPI, _citation_ok
            japi = JudgeAPI(cfg.get("judge") or {})
            results = []
            for q in st.get("questions") or []:
                sid = q["sample_id"]
                jp = _judge_payload(rd, st, sid)
                scored = japi.judge_question([d for d, m in jp["dims"].items() if not m["hard"]],
                                             jp["baseline_reply"], jp["candidate_reply"],
                                             jp["question"])
                results.append({"result": {"sample_id": sid,
                                           "baseline_dims": scored["baseline_dims"],
                                           "candidate_dims": scored["candidate_dims"],
                                           "hard_metrics": jp["hard_metrics"]}})
            st["judge_source"] = "api"
            save_state(rd, st)
            return _finish_judge(db, cfg, rd, st, results, run_id, th, source="api")
        st["judge_tasks"] = [t["task_id"] for t in _emit_judges(rd, st)]
        st["phase"] = "judge_wait"
        save_state(rd, st)
        return {"action": "emitted", "judges": len(st["judge_tasks"]), "phase": "judge_wait"}

    if phase == "judge_wait":
        results, _ = results_of_type(rd, "judge")
        if results is None:
            return {"action": "waiting", "detail": "等待判官打分（%d 题）" % len(st.get("judge_tasks", []))}
        return _finish_judge(db, cfg, rd, st, results, run_id, th, source="client")

    if phase == "gate":
        g = st.get("last_gate") or {"passed": False, "reason": "无门禁结果"}
        cases = st.get("last_cases") or []
        adopted = False
        if g.get("passed"):
            cand_dir = os.path.join(rd, "policy-candidate")
            sop_src = cand_dir if os.path.isfile(os.path.join(cand_dir, "SKILL.md")) else None
            r = adopter_mod.adopt(cfg, cand_dir, run_id, db, storage_root, sop_src=sop_src,
                                  backup_dir=os.path.join(rd, "policy-baseline"))
            if not r["ok"]:
                db.update_run(run_id, status="failed", stop_reason="adopt_failed:" + r["reason"][:120])
                return {"action": "failed", "detail": r["reason"]}
            st["adopted"] += 1
            st["streak"] = 0
            adopted = True
        else:
            st["streak"] += 1
            for rc_id in st.get("patch_rc_ids") or []:
                attempts = st.setdefault("rc_attempts", {})
                attempts[rc_id] = attempts.get(rc_id, 0) + 1
                if attempts[rc_id] >= RC_MAX_ATTEMPTS:
                    db.set_rootcause_status(rc_id, "exhausted")
        st["round_no"] += 1
        db.update_run(run_id, rounds_used=st["round_no"])
        stop = None
        if st["round_no"] >= int(run["max_rounds"]):
            stop = "budget_rounds_exhausted"
        if not stop and st["streak"] >= int(th.get("no_improvement_streak_limit", 3)):
            stop = "no_improvement_streak"   # 先到先得，不互相覆盖
        if not stop and not db.queued_rootcauses(run_id, 1):
            stop = "root_pool_exhausted"
        if stop:
            db.update_run(run_id, status="completed", stop_reason=stop)
            return {"action": "done", "detail": "run 完成（%s）；累计转正 %d 次" % (stop, st["adopted"])}
        st["phase"] = "rootcause"  # 剩余 queued 根因进入下一轮 TOP5
        save_state(rd, st)
        return {"action": "next-round", "round": st["round_no"] + 1, "adopted_last": adopted, "gate": g}

    return {"action": "error", "detail": "未知阶段: %s" % phase}


# ---------- helpers ----------
def _sig(category, summary):
    return hashlib.sha1((category + "|" + summary).encode("utf-8")).hexdigest()[:12]


def _read_policy(cfg, name):
    p = os.path.join(cfg.get("daemon_home", ""), "rag", name)
    if os.path.isfile(p):
        with open(p, encoding="utf-8") as f:
            return f.read()
    return None


def _emit_replays(run_dir, st, cfg, candidate=False):
    mode = "candidate" if candidate else "baseline"
    key = "replay_" + mode + "_tasks"
    st[key] = []
    for q in st.get("questions") or []:
        sid = q["sample_id"]
        pk = emit_task(run_dir, st["run_id"], "replay",
                       {"question_id": sid, "question": q.get("question", ""),
                        "base_url": cfg.get("base_url"), "branch": None, "mode": mode},
                       INSTRUCTIONS["replay"])
        st[key].append(pk["task_id"])
    return st[key]


def _store_replays(run_dir, results, side):
    for r in results:
        sid = (r["result"] or {}).get("question_id") or r["task"]["payload"].get("question_id")
        if not sid:
            continue
        _save_reply(run_dir, sid, side, r["result"])


def _emit_judges(run_dir, st):
    out = []
    for q in st.get("questions") or []:
        sid = q["sample_id"] if isinstance(q, dict) else q
        base = _load_reply(run_dir, sid, "baseline")
        cand = _load_reply(run_dir, sid, "candidate")
        pk = emit_task(run_dir, st["run_id"], "judge",
                       {"sample_id": sid,
                        "baseline_reply": (base or {}).get("reply"),
                        "candidate_reply": (cand or {}).get("reply"),
                        "dims": {d: {"hard": m["hard"]} for d, m in JUDGE_DIMS.items() if not m["hard"]},
                        "hard_metrics": _judge_payload(run_dir, st, sid)},
                       INSTRUCTIONS["judge"])
        out.append(pk)
    return out


def _side_score(dims):
    dims = dims or {}
    vals = [d["score"] for d in dims.values()
            if isinstance(d, dict) and isinstance(d.get("score"), (int, float))]
    return round(sum(vals) / len(vals), 4) if vals else None


JUDGE_SOFT_DIMS = ["中文语料命中质量", "调用链完整性", "追问消解度"]
JUDGE_DIMS = {"证据定位准确性": {"hard": True}, "引用规范": {"hard": True},
               "中文语料命中质量": {"hard": False}, "调用链完整性": {"hard": False},
               "追问消解度": {"hard": False}}


def _hard_metrics_for(reply_data):
    """确定性硬指标：行号核对率（客户端上报）+ 引用规范（回复文本正则）。"""
    d = reply_data or {}
    hard = d.get("hard") or {}
    total = hard.get("line_verified_total") or 0
    okc = hard.get("line_verified_ok") or 0
    lvr = (okc / total) if total else 0.0
    return {"证据定位准确性": round(lvr, 4),
            "引用规范": 1.0 if _citation_ok(d.get("reply")) else 0.0}


def _judge_payload(rd, st, sid):
    base = _load_reply(rd, sid, "baseline") or {}
    cand = _load_reply(rd, sid, "candidate") or {}
    return {"question": (st.get("questions_map") or {}).get(sid, ""),
            "baseline_reply": base.get("reply"), "candidate_reply": cand.get("reply"),
            "dims": {d: {"hard": m["hard"]} for d, m in JUDGE_DIMS.items()},
            "baseline_dims": _hard_metrics_for(base), "candidate_dims": _hard_metrics_for(cand)}


def _finish_judge(db, cfg, rd, st, results, run_id, th, source="client"):
    """判官结果（client 任务包 或 api 直连）→ 合并确定性硬指标 → 逐题判定 → 保守门禁。
    硬指标（证据定位准确性=行号核对率、引用规范=正则）不信任判官，由调度器直接计算。"""
    cases = []
    for r in results:
        res = r["result"] or {}
        sid = res.get("sample_id")
        base_dims = dict(res.get("baseline_dims") or {})
        cand_dims = dict(res.get("candidate_dims") or {})
        base_hard = _hard_metrics_for(_load_reply(rd, sid, "baseline"))
        cand_hard = _hard_metrics_for(_load_reply(rd, sid, "candidate"))
        for k, v in base_hard.items():
            base_dims[k] = {"score": v, "rationale": "hard metric（确定性）"}
        for k, v in cand_hard.items():
            cand_dims[k] = {"score": v, "rationale": "hard metric（确定性）"}
        base = _side_score(base_dims)
        cand = _side_score(cand_dims)
        verdict = _verdict(base, cand, {"candidate_line_verified_ratio": cand_hard["证据定位准确性"]})
        db.upsert_case(run_id, st["round_no"] + 1, sid, verdict, base, cand,
                       cand_dims, "replies/%s/baseline.json" % sid, "replies/%s/candidate.json" % sid)
        cases.append({"sample_id": sid, "verdict": verdict, "baseline_score": base,
                      "candidate_score": cand})
    g = gate_mod.evaluate(cases, th)
    st["last_gate"] = g
    st["last_cases"] = cases
    st["judge_source"] = source
    db.update_run(run_id, rounds_used=st["round_no"] + 1)
    st["phase"] = "gate"
    save_state(rd, st)
    return {"action": "gate", "gate": g}



def _verdict(base, cand, hard_metrics):
    if base is None or cand is None:
        return "not_evaluated"
    lvr = (hard_metrics or {}).get("candidate.line_verified_ratio",
                                   (hard_metrics or {}).get("candidate", {}).get("line_verified_ratio"))
    if isinstance(lvr, (int, float)) and lvr < 0.99:
        return "regressed"  # 行号可信零容忍：候选引用未经核对视为退步
    if cand > base:
        return "improved"
    if cand < base:
        return "regressed"
    return "unchanged"
