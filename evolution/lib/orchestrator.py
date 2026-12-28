# -*- coding: utf-8 -*-
"""自进化 loop 调度器：任务包协议 + 阶段状态机。

设计：调度器自己是确定性的，**不含任何 LLM 调用**——需要智能的部分（根因、证据、
补丁、考场重答、判官打分、三轴自评审）都封装成任务包交给客户端 AI（工具默认模型）
执行，结果回填后推进。判官另有 api 直连模式（服务端直连用户配置的 OpenAI 兼容接口）。

阶段机（每个 run）：
  material_check → rootcause → evidence → patch → replay_baseline → apply_candidate
  → replay_candidate → restore_baseline → judge → gate
  → 通过: self_review（三轴自评审 + code-review 式验证，零人工）
         → 全过: adopt + 重启生效 ｜ 任一拒绝: 候选废弃 → 下一轮 / 停止
  → 拒绝: 尝试计数 → 下一轮 / 停止

补丁管线（实战教训：多轮补丁叠加导致结构错乱）：
  补丁结果 → patch_apply 宽松归一 → 严格校验 → 失败则带错误回传补丁 agent 重试
  （上限 PATCH_MAX_ATTEMPTS）→ 仍失败则本轮废弃（绝不留半残状态）
  → 成功则落盘 + 对应复核（磁盘读回比对）+ simulate_load（运行时加载模拟）

主服务安全边界：进化过程只对主服务做 GET 查询 + 策略文件替换 + 9998 重启；
永不触碰写接口（/sync /reindex /rag/ingest /profile）、索引目录、git 分支。
"""
import hashlib
import json
import os
import time

from . import layout
from . import gate as gate_mod
from . import reconciler as rec_mod
from . import adopter as adopter_mod
from .judge import _citation_ok
from . import patch_apply
from . import leak_check as leak_mod
from . import clustering as clustering_mod

PHASES = ["material_check", "rootcause", "evidence", "patch", "replay_baseline",
          "apply_candidate", "replay_candidate", "restore_baseline", "judge", "gate",
          "self_review", "self_review_wait", "adopt"]
STATIC_CHECK_LIMITS = {"sop_addendum_max_lines": patch_apply.MAX_SOP_ADDENDUM_LINES}
RC_MAX_ATTEMPTS = 2
PATCH_MAX_ATTEMPTS = 2  # 补丁静态校验失败的兜底重试上限（超过则本轮废弃）


def _sig(category, summary):
    """簇签名：跨轮识别同一根因簇（同一补丁不被反复尝试）。"""
    return hashlib.sha1((category + "|" + summary).encode("utf-8")).hexdigest()[:12]


def _read_policy(cfg, name):
    p = os.path.join(cfg.get("daemon_home", ""), "rag", name)
    if os.path.isfile(p):
        with open(p, encoding="utf-8") as f:
            return f.read()
    return None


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


def results_of_type(run_dir, ttype, attempt=None, mode=None):
    """收集某类型任务的结果。
    attempt 非空时额外要求 payload.attempt 匹配（补丁重试的多代任务只取当前代）；
    mode 非空时额外要求 payload.mode 匹配（replay 分基线/候选两侧，绝不混收）。
    返回 (results|None 表示有未回填, ids)。"""
    out, ids = [], []
    tdir = _tasks_dir(run_dir)
    if not os.path.isdir(tdir):
        return None, out
    for tid in sorted(os.listdir(tdir)):
        p = os.path.join(tdir, tid, "task.json")
        if not os.path.isfile(p):
            continue
        with open(p, encoding="utf-8") as f:
            t = json.load(f)
        if t["type"] != ttype:
            continue
        if attempt is not None and t.get("payload", {}).get("attempt") != attempt:
            continue
        if mode is not None and t.get("payload", {}).get("mode") != mode:
            continue
        ids.append(tid)
        rp = os.path.join(tdir, tid, "result.json")
        if not os.path.isfile(rp):
            return None, ids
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
    "rootcause": """# 根因挖掘与清洗任务
1. 逐条阅读 payload.samples 列出的样本目录，重点对比「用户追问/纠正」与「服务当时的回复」。
2. 提炼根因：服务为什么没能一次性帮上忙（词典缺词 / SOP 缺规则 / 相关度阈值过严 / 引用格式缺失 / 空结果处理不当…）。
3. 清洗（防极端、防过拟合）：丢掉「用户自己表述错误」「过于个案无通用性」「与其他根因重复」的条目；
   根因表述必须是可泛化的规则级问题，不是单题复述。
4. 聚类：按成因归簇，同簇共用一个 category 与 cluster_id。
result.json：{"clusters":[{"cluster_id":"cl-…","category":"retrieval:oov_missing","summary":"…","sample_ids":["smp-…"]}]}
保守要求：宁缺毋滥；不确定的根因不要输出。""",
    "evidence": """# 证据收集任务（每个簇一个）
针对 payload.cluster 与 payload.sample_ids 的样本目录取证：
1. 用证据服务自身取证（dogfood）：GET {base_url}/evidence?branch=<分支>&q=<簇相关的业务词>
   —— 看当前基线服务对这类问题的真实表现（是否空结果、行号是否核对、docs 是否命中）。
2. 核对样本里服务当时的原始返回（reply/ 目录 JSON）。
3. 写明证据与根因的因果链（哪个策略缺口导致哪次失败）。
result.json：{"findings": [{"source": "dogfood|replay|manifest", "detail": "…", "support": "…"}],
              "evidence_summary": "…"}""",
    "patch": """# 候选策略补丁任务
针对 payload.cluster、payload.evidence（证据 agent 的取证）与当前策略文件，产出**候选服务状态**：
- 只许改策略层：rag_policy.json（rel/vec_weak_min/weights/generic_terms_add|remove）、
  domain_words.txt（一行一词）、SOP 增补（sop_addendum 将追加进技能 SKILL.md）。不许改引擎代码。
- 通用性要求：补丁针对"这一类问题"而非"这一道题"；阈值调整幅度建议 ≤0.05；
  新词典词必须在证据里出现。证据不支持的项目不要写进补丁。
{feedback_block}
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
payload.dims 全部是软维度（硬指标由调度器确定性计算，不在此列）。
保守：证据缺失/无法比较 → 低分并说明。
result.json：{"sample_id": "…",
              "baseline_dims": {"<维度>": {"score": 0.0, "rationale": "…"}, …},
              "candidate_dims": {…同构…}}""",
    "self_review": """# 候选自评审（多子智能体分轴，零人工）
你是候选服务状态的审查员之一。铁律：**宁可拒绝，不可放行**——任何 P0 级疑虑 = reject。
必须先用证据服务自身取证（dogfood）：GET {base_url}/evidence?branch=main&q=<相关词>
核对该候选是否与既有规则冲突、是否有证据支撑、是否在背题。再对照 payload.mandate 完成你的轴审查。
result.json：{"verdict": "pass"|"reject", "findings": [{"severity": "P0|P1|P2", "note": "…"}],
              "summary": "一句话结论"}
判定规则：出现任何 P0 → reject；仅 P2 → pass 并附建议。""",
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
    for q in questions:
        mp = os.path.join(storage_root, q["dir_rel"].replace("/", os.sep), "manifest.json")
        try:
            with open(mp, encoding="utf-8") as f:
                m = json.load(f)
            q["question"] = m.get("question", "")
            q["dissatisfied"] = (m.get("dissatisfaction") or {}).get("level", 0) >= 1
        except Exception:  # noqa: BLE001
            q["question"], q["dissatisfied"] = "", False
    # 防泄漏（机制移植：WP-09·T4）——按任务段切 train/test，考题只从 test 子集出；
    # 根因挖掘只读 train 子集。泄漏（同段跨两侧）→ 拒绝发起（保守）。
    split = leak_mod.split_samples(questions, seed=int(th.get("split_seed", 42)))
    questions = split["test"]
    for q in questions:
        q["holdout_test"] = True
    for q in split["train"]:
        q["holdout_test"] = False
    if not questions:
        return {"ok": False, "reason": "test 子集为空（样本过少或任务段归一后全并入 train）"}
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
        "judge": load_judge_cfg_snapshot(cfg),
        "thresholds": th, "base_url": cfg.get("base_url"),
    }
    _, snap_sha = layout.build_run_snapshot(rd, snap_meta)
    db.insert_run(run_id, os.path.relpath(rd, storage_root).replace(os.sep, "/"), snap_sha,
                  int(th.get("max_rounds", 5)))
    save_state(rd, {"run_id": run_id, "phase": "material_check", "round_no": 0, "streak": 0,
                    "adopted": 0,
                    "judge_snapshot": snap_meta.get("judge"),
                    "questions": [{"sample_id": q["sample_id"], "question": q.get("question", ""),
                                   "dissatisfied": q["dissatisfied"]} for q in questions],
                    "questions_map": {q["sample_id"]: q.get("question", "") for q in questions},
                    "rc_attempts": {}, "cluster_sig_rc": {}, "packets_total": 0, "replies": {},
                    "replay_baseline_tasks": [], "replay_candidate_tasks": [],
                    "judge_tasks": [], "self_review_tasks": [], "patch_attempt": 0})
    db.update_run(run_id, status="running")
    return {"ok": True, "run_id": run_id, "reconcile": rec, "questions": len(questions)}


def load_judge_cfg_snapshot(cfg):
    """把判官配置快照进 run（审计：这次进化用的是哪个判官模型）。"""
    try:
        from .judge import load_judge_cfg
        return load_judge_cfg()
    except Exception:  # noqa: BLE001
        return {"mode": cfg.get("judge", {}).get("mode", "client")}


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
        emit_task(rd, run_id, "rootcause",
                  {"samples": [{"sample_id": q["sample_id"], "dir_rel": q["dir_rel"]}
                               for q in db.accepted_samples_latest(int(th.get("eval_window", 20)))]},
                  INSTRUCTIONS["rootcause"])
        st["phase"] = "rootcause"
        st["packets_total"] += 1
        save_state(rd, st)
        return {"action": "emitted", "phase": "rootcause"}

    if phase == "rootcause":
        results, _ = results_of_type(rd, "rootcause")
        if results is None:
            return {"action": "waiting", "detail": "等待根因任务回填"}
        # 根因信号收集（根因 agent 的产出作为信号，交由聚类 v2 归簇）
        signals = []
        for r in results:
            signals.extend(r["result"].get("clusters") or [])
        attempts = st.setdefault("rc_attempts", {})
        sig_rc = st.setdefault("cluster_sig_rc", {})
        clusters = clustering_mod.cluster_signals(signals, similarity_threshold=0.45)
        for cl in clusters:
            sig = _sig(cl["category"], cl["summary"])
            rc_id = sig_rc.get(sig) or layout.new_id("rc", run_id, sig)
            sig_rc[sig] = rc_id
            prior = attempts.get(rc_id, 0)
            status = "discarded" if prior >= RC_MAX_ATTEMPTS else "queued"
            db.upsert_rootcause(rc_id, run_id, cl["cluster_id"], cl["category"],
                                cl["summary"], 100 + prior, status, cl["sample_ids"])
        st.setdefault("cluster_ledger", {})
        st["cluster_ledger"].update({
            sid: cl["cluster_id"] for cl in clusters for sid in cl["sample_ids"]})
        top = db.queued_rootcauses(run_id, int(th.get("top_clusters_per_round", 5)))
        if not top:
            db.update_run(run_id, status="completed", stop_reason="root_pool_exhausted")
            return {"action": "done", "detail": "根因池为空（无可行动根因或全部尝试用尽）——run 完成"}
        st["top_clusters"] = top
        st["last_clusters"] = [{"category": rc["category"], "summary": rc["summary"]}
                               for rc in top]
        for rc in top:
            emit_task(rd, run_id, "evidence",
                      {"cluster": {k: rc[k] for k in ("rc_id", "cluster_id", "category", "summary")},
                       "sample_ids": rc.get("sample_refs") or [],
                       "base_url": cfg.get("base_url")},
                      INSTRUCTIONS["evidence"].replace("{base_url}", cfg.get("base_url") or ""))
        st["phase"] = "evidence"
        save_state(rd, st)
        return {"action": "emitted", "evidence_tasks": len(top), "phase": "evidence"}

    if phase == "evidence":
        results, _ = results_of_type(rd, "evidence")
        if results is None:
            return {"action": "waiting", "detail": "等待证据收集任务回填（TOP5 簇）"}
        evidence_by_rc = {}
        for r in results:
            rc_id = (r["task"]["payload"].get("cluster") or {}).get("rc_id")
            if rc_id:
                evidence_by_rc[rc_id] = r["result"]
        edir = os.path.join(rd, "evidence")
        os.makedirs(edir, exist_ok=True)
        with open(os.path.join(edir, "round-%d.json" % (st["round_no"] + 1)), "w", encoding="utf-8") as f:
            json.dump(evidence_by_rc, f, ensure_ascii=False, indent=2)
        for rc in st.get("top_clusters") or []:
            rc_id = rc["rc_id"]
            ev = evidence_by_rc.get(rc_id) or {"findings": [], "evidence_summary": "（证据缺失）"}
            emit_task(rd, run_id, "patch",
                      {"cluster": {k: rc[k] for k in ("rc_id", "cluster_id", "category", "summary")},
                       "evidence": ev,
                       "attempt": st.get("patch_attempt", 0),
                       "policy_files": {name: _read_policy(cfg, name) for name in cfg.get("policy_files", [])}},
                      INSTRUCTIONS["patch"].replace("{feedback_block}", ""))
        st["phase"] = "patch"
        save_state(rd, st)
        return {"action": "emitted", "patch_tasks": len(st.get("top_clusters") or []), "phase": "patch"}

    if phase == "patch":
        return _patch_phase(db, cfg, rd, st, run_id, th, run)

    if phase == "replay_baseline":
        st["replay_baseline_tasks"] = _emit_replays(rd, st, cfg, candidate=False)
        st["phase"] = "replay_baseline_wait"
        save_state(rd, st)
        return {"action": "emitted", "replays": len(st["replay_baseline_tasks"]), "phase": st["phase"]}

    if phase == "replay_baseline_wait":
        results, _ = results_of_type(rd, "replay", mode="baseline")
        if results is None:
            return {"action": "waiting", "detail": "等待基线侧考场重答（%d 题）"
                    % len(st.get("replay_baseline_tasks", []))}
        for r in results:
            sid = (r["result"] or {}).get("question_id") or r["task"]["payload"].get("question_id")
            _save_reply(rd, sid, "baseline", r["result"])
        st["phase"] = "apply_candidate"
        save_state(rd, st)
        return {"action": "advance", "phase": "apply_candidate"}

    if phase == "apply_candidate":
        cand_dir = os.path.join(rd, "policy-candidate")
        # 本轮基线 = 此刻正在服务的策略。先备份，再换候选——拒绝时 restore 用它；
        # 转正后它就是审计里的旧基线。备份在 apply 之前，杜绝"把候选态存成基线"。
        adopter_mod.backup_policy_files(cfg["daemon_home"], os.path.join(rd, "policy-baseline"))
        adopter_mod.apply_candidate(cfg["daemon_home"], cand_dir)
        ok, detail = adopter_mod.restart_rag(cfg)
        if not ok:
            adopter_mod.restore_policy(cfg["daemon_home"], os.path.join(rd, "policy-baseline"))
            adopter_mod.restart_rag(cfg)
            if not adopter_mod._health_ok(cfg.get("rag_health_url", "")):
                db.update_run(run_id, status="failed", stop_reason="candidate_restart_failed")
                return {"action": "failed", "detail": "候选重启验收失败且回滚后服务未恢复: " + detail}
            return {"action": "failed", "detail": "候选重启验收失败（已自动回滚基线策略）: " + detail}
        st["phase"] = "replay_candidate"
        save_state(rd, st)
        return {"action": "advance", "phase": "replay_candidate"}

    if phase == "replay_candidate":
        st["replay_candidate_tasks"] = _emit_replays(rd, st, cfg, candidate=True)
        st["phase"] = "replay_candidate_wait"
        save_state(rd, st)
        return {"action": "emitted", "replays": len(st["replay_candidate_tasks"]), "phase": st["phase"]}

    if phase == "replay_candidate_wait":
        results, _ = results_of_type(rd, "replay", mode="candidate")
        if results is None:
            return {"action": "waiting", "detail": "等待候选侧考场重答（%d 题）"
                    % len(st.get("replay_candidate_tasks", []))}
        for r in results:
            sid = (r["result"] or {}).get("question_id") or r["task"]["payload"].get("question_id")
            _save_reply(rd, sid, "candidate", r["result"])
        adopter_mod.restore_policy(cfg["daemon_home"], os.path.join(rd, "policy-baseline"))
        adopter_mod.restart_rag(cfg)  # 评卷期间服务回到基线态
        st["phase"] = "judge"
        save_state(rd, st)
        return {"action": "advance", "phase": "judge"}

    if phase == "judge":
        if (cfg.get("judge") or {}).get("mode") == "api":
            from .judge import JudgeAPI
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
                                           "candidate_dims": scored["candidate_dims"]}})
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
        if g.get("passed"):
            # 测评门禁通过 ≠ 自动转正：候选还要过「多子智能体自评审」（零人工）
            st["self_review_tasks"] = [t["task_id"] for t in _emit_self_reviews(rd, st, cfg)]
            st["phase"] = "self_review"
            save_state(rd, st)
            return {"action": "emitted", "reviews": len(st["self_review_tasks"]), "phase": "self_review"}
        return _round_rejected(db, cfg, rd, st, run, th, run_id)

    if phase == "self_review":
        results, _ = results_of_type(rd, "self_review")
        if results is None:
            return {"action": "waiting", "detail": "等待自评审（%d 轴）"
                    % len(st.get("self_review_tasks", []))}
        verdicts = [(r["result"] or {}).get("verdict", "reject") for r in results]
        st["self_review_verdicts"] = verdicts
        if not all(v == "pass" for v in verdicts):
            return _round_rejected(db, cfg, rd, st, run, th, run_id,
                                   extra_reason="自评审拒绝: " +
                                   "; ".join((r["result"] or {}).get("summary", "")
                                             for r in results if (r["result"] or {}).get("verdict") == "reject"))
        # 三轴全过 → 转正（重启生效由 adopter 备份/替换/验收/回滚兜底）
        cand_dir = os.path.join(rd, "policy-candidate")
        sop_addendum_path = os.path.join(cand_dir, "SOP-ADDENDUM.md")
        r = adopter_mod.adopt(cfg, cand_dir, run_id, db, storage_root,
                              sop_addendum_path=sop_addendum_path,
                              backup_dir=os.path.join(rd, "policy-baseline"))
        if not r["ok"]:
            db.update_run(run_id, status="failed", stop_reason="adopt_failed:" + r["reason"][:120])
            return {"action": "failed", "detail": r["reason"]}
        st["adopted"] += 1
        st["streak"] = 0
        st["round_no"] += 1
        # 审计字段（evo_run）：转正时的基线/候选指纹、门禁结论、判官快照、转正结果
        jinfo = st.get("judge_snapshot") or cfg.get("judge") or {}
        jmode = str(jinfo.get("mode", "client"))
        jmodel = str(jinfo.get("api_model") or "") if jmode == "api" else "client"
        sop_sha = (layout.sha256_file(sop_addendum_path)
                   if sop_addendum_path and os.path.isfile(sop_addendum_path) else None)
        db.update_run(
            run_id,
            rounds_used=st["round_no"],
            baseline_sha256=r.get("prev_pointer_sha256"),
            candidate_sha256=r.get("pointer_sha256"),
            sop_sha256=sop_sha,
            gate_verdict=(st.get("last_gate") or {}).get("verdict"),
            judge_mode=jmode,
            judge_model=jmodel,
            adopted_version=r.get("version"),
            adopted_by="auto",
            adopted_at=time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()),
        )
        stop = _stop_reason(db, st, run, th)
        if stop:
            db.update_run(run_id, status="completed", stop_reason=stop)
            return {"action": "done", "detail": "转正后停止（%s）；累计转正 %d 次" % (stop, st["adopted"])}
        st["phase"] = "rootcause"
        save_state(rd, st)
        return {"action": "next-round", "round": st["round_no"] + 1, "adopted": True}

    return {"action": "error", "detail": "未知阶段: %s" % phase}


def _round_rejected(db, cfg, rd, st, run, th, run_id, extra_reason=""):
    """门禁或自评审拒绝的统一处置：尝试计数 → 下一轮 / 停止。"""
    st["streak"] += 1
    for rc_id in st.get("patch_rc_ids") or []:
        attempts = st.setdefault("rc_attempts", {})
        attempts[rc_id] = attempts.get(rc_id, 0) + 1
        if attempts[rc_id] >= RC_MAX_ATTEMPTS:
            db.set_rootcause_status(rc_id, "exhausted")
    st["round_no"] += 1
    db.update_run(run_id, rounds_used=st["round_no"])
    stop = _stop_reason(db, st, run, th)
    if stop:
        db.update_run(run_id, status="completed", stop_reason=stop)
        return {"action": "done", "detail": "拒绝后停止（%s）%s；累计转正 %d 次"
                % (stop, extra_reason, st["adopted"])}
    st["phase"] = "rootcause"
    save_state(rd, st)
    return {"action": "next-round", "round": st["round_no"] + 1, "rejected": True}


def _stop_reason(db, st, run, th):
    stop = None
    if st["round_no"] >= int((run or {}).get("max_rounds", 5)):
        stop = "budget_rounds_exhausted"
    if not stop and st["streak"] >= int(th.get("no_improvement_streak_limit", 3)):
        stop = "no_improvement_streak"   # 先到先得，不互相覆盖
    if not stop and not db.queued_rootcauses(st["run_id"], 1):
        stop = "root_pool_exhausted"
    return stop


# ---------- 补丁阶段（宽松归一 → 严格校验 → 兜底重试 → 落盘复核） ----------
def _patch_phase(db, cfg, rd, st, run_id, th, run):
    attempt = st.get("patch_attempt", 0)
    results, _ = results_of_type(rd, "patch", attempt=attempt)
    if results is None:
        return {"action": "waiting", "detail": "等待补丁任务回填（第 %d 代）" % (attempt + 1)}

    # ---- 宽松归一 + 严格校验 ----
    problems, warnings = [], []
    normalized = []
    for r in results:
        n = patch_apply.normalize_patch_result(r["result"], problems, warnings)
        normalized.append(n)
    if warnings:
        st.setdefault("patch_warnings", []).extend(warnings)

    # ---- 校验失败 → 兜底重试（带错误反馈发新一代补丁任务） ----
    if problems:
        if attempt < PATCH_MAX_ATTEMPTS:
            # 关闭当前代任务（写 superseded 结果，防止 results_of_type 卡死），
            # 带结构化错误反馈重发新一代补丁任务——补丁 agent 可以修正。
            for r in results:
                p = os.path.join(_tasks_dir(rd), r["task_id"], "result.json")
                if not os.path.isfile(p):
                    with open(p, "w", encoding="utf-8") as f:
                        json.dump({"superseded": True, "reason": "静态校验失败，由新一代补丁取代"},
                                  f, ensure_ascii=False)
            st["patch_attempt"] = attempt + 1
            feedback = "\n".join("- " + p for p in problems)
            for rc in st.get("top_clusters") or []:
                rc_id = rc["rc_id"]
                emit_task(rd, run_id, "patch",
                          {"cluster": {k: rc[k] for k in ("rc_id", "cluster_id", "category", "summary")},
                           "evidence": _load_evidence(rd, st["round_no"] + 1).get(rc_id,
                                 {"findings": [], "evidence_summary": "（证据缺失）"}),
                           "attempt": attempt + 1,
                           "feedback": "上一代补丁静态校验失败，必须修正以下问题后重新输出：\n" + feedback,
                           "policy_files": {name: _read_policy(cfg, name) for name in cfg.get("policy_files", [])}},
                          INSTRUCTIONS["patch"].replace("{feedback_block}",
                              "\n**上一代补丁被校验拒绝，修正清单：**\n" + feedback + "\n"))
            save_state(rd, st)
            return {"action": "retry-emitted", "attempt": attempt + 1, "problems": problems}
        # 重试耗尽：本轮废弃（绝不留半残状态），进入下一轮 / 停止
        st["patch_attempt"] = 0
        return _round_rejected(db, cfg, rd, st, run, th, run_id,
                               extra_reason="补丁静态校验重试 %d 代均失败: %s"
                               % (PATCH_MAX_ATTEMPTS + 1, "; ".join(problems[:3])))

    # ---- 全部通过：合并 + 落盘 + 对应复核 + simulate_load ----
    merged = {"policy": {}, "domain_words": [], "sop_addendum": ""}
    seen_words = set()
    addenda = []
    for n in normalized:
        merged["policy"].update(n["policy"])
        for w in n["domain_words"]:
            if w not in seen_words:
                seen_words.add(w)
                merged["domain_words"].append(w)
        if n["sop_addendum"]:
            addenda.append(n["sop_addendum"])
    if addenda:
        merged["sop_addendum"] = "\n\n---\n\n".join(addenda) + "\n"
    cand_dir = os.path.join(rd, "policy-candidate")
    written = patch_apply.write_candidate(cand_dir, merged)
    # 对应复核：磁盘读回逐项比对（写进去的就是想写的）
    verify_problems = patch_apply.verify_written(cand_dir, merged)
    if verify_problems:
        return {"action": "verify-failed", "detail": verify_problems}
    # simulate_load：以 rag_server 同款规则模拟加载（运行时真的能吃下）
    load_ok, load_detail = patch_apply.simulate_load(cand_dir)
    if not load_ok:
        return {"action": "simulate-failed", "detail": load_detail}
    st["patch_attempt"] = 0
    st["phase"] = "replay_baseline"
    save_state(rd, st)
    return {"action": "candidate-ready", "candidate_dir": cand_dir,
            "written": written, "warnings": warnings, "phase": "replay_baseline"}


def _load_evidence(rd, round_no):
    p = os.path.join(rd, "evidence", "round-%d.json" % round_no)
    if os.path.isfile(p):
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    return {}


# ---------- 判官（软维度）+ 硬指标合并 ----------
JUDGE_SOFT_DIMS = ["中文语料命中质量", "调用链完整性", "追问消解度"]
JUDGE_DIMS = {"证据定位准确性": {"hard": True}, "引用规范": {"hard": True},
               "中文语料命中质量": {"hard": False}, "调用链完整性": {"hard": False},
               "追问消解度": {"hard": False}}


# _citation_ok 从 lib/judge.py 导入（模块级已导入——单一来源，不再本地定义）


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


def _side_score(dims):
    dims = dims or {}
    vals = [d["score"] for d in dims.values()
            if isinstance(d, dict) and isinstance(d.get("score"), (int, float))]
    return round(sum(vals) / len(vals), 4) if vals else None


def _verdict(base, cand, cand_line_verified_ratio):
    if base is None or cand is None:
        return "not_evaluated"
    if isinstance(cand_line_verified_ratio, (int, float)) and cand_line_verified_ratio < 0.99:
        return "regressed"  # 行号可信零容忍：候选引用未经核对视为退步
    if cand > base:
        return "improved"
    if cand < base:
        return "regressed"
    return "unchanged"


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


def _emit_judges(run_dir, st):
    out = []
    for q in st.get("questions") or []:
        sid = q["sample_id"]
        base = _load_reply(run_dir, sid, "baseline")
        cand = _load_reply(run_dir, sid, "candidate")
        pk = emit_task(run_dir, st["run_id"], "judge",
                       {"sample_id": sid,
                        "baseline_reply": (base or {}).get("reply"),
                        "candidate_reply": (cand or {}).get("reply"),
                        "dims": {d: {"hard": False} for d in JUDGE_SOFT_DIMS}},
                       INSTRUCTIONS["judge"])
        out.append(pk)
    return out


def _emit_self_reviews(run_dir, st, cfg):
    """三轴自评审任务包：评审员用证据服务自身取证（dogfood），多子智能体并行。"""
    rd = layout.run_dir(cfg["storage_root"], st["run_id"])
    cand_dir = os.path.join(rd, "policy-candidate")
    cand_files = {}
    for name in ("rag_policy.json", "domain_words.txt", "SOP-ADDENDUM.md", "candidate-meta.json"):
        p = os.path.join(cand_dir, name)
        if os.path.isfile(p):
            with open(p, encoding="utf-8") as f:
                cand_files[name] = f.read()
    base_files = {}
    bdir = os.path.join(rd, "policy-baseline")
    for name in ("rag_policy.json", "domain_words.txt"):
        p = os.path.join(bdir, name)
        if os.path.isfile(p):
            with open(p, encoding="utf-8") as f:
                base_files[name] = f.read()
    out = []
    for axis, mandate in SELF_REVIEW_AXES:
        pk = emit_task(run_dir, st["run_id"], "self_review",
                       {"axis": axis, "mandate": mandate, "base_url": cfg.get("base_url"),
                        "candidate_files": cand_files, "baseline_files": base_files,
                        "gate_stats": st.get("last_gate", {}).get("stats"),
                        "clusters": st.get("last_clusters", [])},
                       INSTRUCTIONS["self_review"].replace("{base_url}", cfg.get("base_url") or ""))
        out.append(pk)
    return out


SELF_REVIEW_AXES = [
    ("safety-boundary", "安全与边界审查：候选补丁是否越权（改引擎代码/触碰写接口/破坏只读铁律）？"
     "阈值调整是否在安全幅度内？domain_words 新词是否有证据支撑？"),
    ("generalization", "通用性与过拟合审查：补丁是否只对样本题有效（背题）？规则表述是否通用？"
     "是否与既有 SOP/规则冲突？用证据服务检索相关既有规则核对。"),
    ("consistency", "文档与规则一致性审查：SOP 增补与现有条款是否矛盾？rag_policy.json 结构是否合法？"
     "对账/基线语义是否被破坏？"),
]


def _finish_judge(db, cfg, rd, st, results, run_id, th, source="client"):
    """判官结果（client 任务包 或 api 直连）→ 合并确定性硬指标 → 逐题判定 → 两段门禁。
    段 1（重塑考场预筛）：样本池里带不满信号的题（dissatisfied=true），候选平均分必须高于
    基线——正是这些"服务没帮上忙"的题触发了进化，补丁连它们都修不好就整轮废弃。
    段 2（全量 20 题）：regression 零容忍 + 完成率 + 净改进（gate_mod）。"""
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
        verdict = _verdict(base, cand, cand_hard["证据定位准确性"])
        dissatisfied = any(q["sample_id"] == sid and q.get("dissatisfied")
                           for q in st.get("questions") or [])
        db.upsert_case(run_id, st["round_no"] + 1, sid, verdict, base, cand,
                       cand_dims, "replies/%s/baseline.json" % sid, "replies/%s/candidate.json" % sid)
        cases.append({"sample_id": sid, "verdict": verdict, "baseline_score": base,
                      "candidate_score": cand, "dissatisfied": dissatisfied})
    # 段 1：重塑考场预筛——候选必须治好"最初引发进化的那批不满题"
    dis_cases = [c for c in cases if c.get("dissatisfied")]
    pre_fail = None
    if dis_cases:
        deltas = [c["candidate_score"] - c["baseline_score"]
                  for c in dis_cases if c["baseline_score"] is not None and c["candidate_score"] is not None]
        if deltas and sum(deltas) / len(deltas) <= 0:
            pre_fail = ("重塑考场预筛未过：候选在 %d 道「引发不满」的题上平均分未提升" % len(deltas))
    if pre_fail:
        st["last_gate"] = {"passed": False, "reason": pre_fail,
                           "stats": {"pre_gate": "dissatisfied-subset"}}
        st["last_cases"] = cases
        st["judge_source"] = source
        db.update_run(run_id, rounds_used=st["round_no"] + 1)
        st["phase"] = "gate"
        save_state(rd, st)
        return {"action": "gate", "gate": st["last_gate"]}
    # 门禁 v2（六值结论矩阵，移植自源平台 gate.py）：
    # borderline 容忍带/满意题修复增量/holdout test_delta/INCONCLUSIVE
    test_ids = {q["sample_id"] for q in st.get("questions") or [] if q.get("holdout_test")}
    g = gate_mod.evaluate_gate_v2(cases, th, test_sample_ids=test_ids)
    st["last_gate"] = g
    st["last_cases"] = cases
    st["judge_source"] = source
    db.update_run(run_id, rounds_used=st["round_no"] + 1)
    st["phase"] = "gate"
    save_state(rd, st)
    return {"action": "gate", "gate": g}
