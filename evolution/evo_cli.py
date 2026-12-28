#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""自进化系统 CLI。

用法（在仓库根目录运行）：
  python evolution/evo_cli.py collect --session <trace.json> [--yes] [--segments seg-1,seg-3]
      把客户端导出的会话轨迹跑一次采集：切分任务段 → 三闸门 → 同意的段登记为样本
  python evolution/evo_cli.py status
      素材池 / 最近 run / 基线指针一览
  python evolution/evo_cli.py reconcile
      强制账实对账（不符即废弃移入 trash）
  python evolution/evo_cli.py new-run
      发起一次自进化（素材池 ≥ min_samples 才允许；先强制对账）
  python evolution/evo_cli.py step --run-id <run_id>
      推进一个可推进的转移（产出任务包 / 消费已回填结果 / 门禁 / 转正）
  python evolution/evo_cli.py result --run-id <run_id> --task-id <task_id> --file <result.json>
      客户端 AI 执行完任务包后回填结果
  python evolution/evo_cli.py pending --run-id <run_id>
      列出等待执行的任务包（给客户端 AI 看）
  python evolution/evo_cli.py report --run-id <run_id>
      打印 run 的轮次/门禁/逐题结果
  python evolution/evo_cli.py rollback --baseline-dir <policy目录>
      人工回滚到指定基线策略

子智能体接线：任务包 instructions.md 是给客户端 AI 的完整操作说明；
判官/根因/补丁/考场全部由客户端默认模型的子智能体执行（见 docs/EVOLUTION.zh-CN.md）。
"""
import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "lib"))

from lib import config as cfgmod  # noqa: E402
from lib import layout  # noqa: E402
from lib import segmenter as seg  # noqa: E402
from lib.collector import collect_from_trace  # noqa: E402
from lib.reconciler import reconcile  # noqa: E402


def _db(cfg):
    from lib.db import EvoDB
    return EvoDB.connect_or_die(cfg["mysql"])


def _cfg():
    return cfgmod.load_config()


def _load_events(path):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, list) else data.get("events", [])


def cmd_collect(args):
    cfg = _cfg()
    db = _db(cfg)
    events = _load_events(args.session)
    out = collect_from_trace(events, cfg["storage_root"], db, cfg,
                             consent=args.yes,
                             consented_segment_ids=set(args.segments.split(",")) if args.segments else None)
    print(json.dumps({"collected": out["collected"], "skipped": len(out["skipped"]),
                      "asks": out["asks"]}, ensure_ascii=False, indent=2))
    pool = db.accepted_count()
    need = int((cfg.get("thresholds") or {}).get("min_samples", 20))
    print("素材池: %d/%d%s" % (pool, need, "（已可发起自进化）" if pool >= need else ""))


def cmd_status(_):
    cfg = _cfg()
    db = _db(cfg)
    print(json.dumps({"accepted_samples": db.accepted_count(),
                      "latest_baseline": db.latest_baseline(),
                      "note": "素材池 ≥ min_samples 后可用 new-run 发起自进化"}, ensure_ascii=False, indent=2))


def cmd_reconcile(_):
    cfg = _cfg()
    db = _db(cfg)
    print(json.dumps(reconcile(cfg["storage_root"], db, cfg), ensure_ascii=False, indent=2))


def cmd_new_run(_):
    cfg = _cfg()
    db = _db(cfg)
    from lib.orchestrator import new_run
    print(json.dumps(new_run(db, cfg, cfg["storage_root"]), ensure_ascii=False, indent=2))


def cmd_step(args):
    cfg = _cfg()
    db = _db(cfg)
    from lib.orchestrator import step
    print(json.dumps(step(db, cfg, cfg["storage_root"], args.run_id), ensure_ascii=False, indent=2))


def cmd_pending(args):
    cfg = _cfg()
    from lib.orchestrator import pending_tasks, load_state
    rd = layout.run_dir(cfg["storage_root"], args.run_id)
    st = load_state(rd)
    out = []
    for t in pending_tasks(rd):
        t["instructions_path"] = os.path.join(cfg["storage_root"], "runs", args.run_id,
                                             "tasks", t["task_id"], "instructions.md")
        out.append(t)
    print(json.dumps({"phase": st.get("phase"), "pending": out}, ensure_ascii=False, indent=2))


def cmd_result(args):
    cfg = _cfg()
    with open(args.file, encoding="utf-8") as f:
        data = json.load(f)
    dst = os.path.join(cfg["storage_root"], "runs", args.run_id, "tasks", args.task_id, "result.json")
    with open(dst, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print("已回填: " + dst)


def cmd_report(args):
    cfg = _cfg()
    db = _db(cfg)
    run = db.get_run(args.run_id)
    cases = []
    for r in range(1, (run or {}).get("rounds_used", 0) + 1):
        cases.append({"round": r, "cases": db.cases_for_round(args.run_id, r)})
    print(json.dumps({"run": run, "baseline": db.latest_baseline(), "rounds": cases},
                     ensure_ascii=False, indent=2))


def cmd_patrol(args):
    cfg = _cfg()
    from lib.db import EvoDB
    from lib.patrol import patrol_loop, patrol_once
    db = EvoDB.connect_or_die(cfg["mysql"])
    if args.once:
        print(json.dumps(patrol_once(cfg["storage_root"], db, cfg), ensure_ascii=False, indent=2))
        return
    patrol_loop(cfg["storage_root"], db, cfg)


def cmd_judge_model(args):
    from lib.judge import update_judge_cfg
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    out = update_judge_cfg(repo_root=repo_root, api_model=args.model, api_url=args.api_url,
                           api_key=args.api_key, mode=args.mode)
    print(json.dumps({"ok": True, **out,
                      "note": "热切换完成：下一次 step/new-run 即用新判官模型，无需重启"},
                     ensure_ascii=False, indent=2))


def cmd_console(args):
    cfg = _cfg()
    from console import serve
    serve(cfg, args.port)


def cmd_rollback(args):
    cfg = _cfg()
    from lib.adopter import rollback_to
    print(json.dumps(rollback_to(cfg, args.baseline_dir), ensure_ascii=False, indent=2))


def cmd_rollback_sop(args):
    cfg = _cfg()
    from lib.adopter import rollback_sop
    print(json.dumps(rollback_sop(cfg.get("skill_targets", []), args.run_id), ensure_ascii=False, indent=2))


def cmd_promote_sop(args):
    cfg = _cfg()
    from lib.adopter import promote_sop
    print(json.dumps(promote_sop(cfg, cfg["storage_root"], args.run_id), ensure_ascii=False, indent=2))


def main():
    ap = argparse.ArgumentParser("evo_cli")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect"); c.add_argument("--session", required=True)
    c.add_argument("--yes", action="store_true"); c.add_argument("--segments", default="")
    c.set_defaults(fn=cmd_collect)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    sub.add_parser("reconcile").set_defaults(fn=cmd_reconcile)
    sub.add_parser("new-run").set_defaults(fn=cmd_new_run)
    s = sub.add_parser("step"); s.add_argument("--run-id", required=True); s.set_defaults(fn=cmd_step)
    s = sub.add_parser("pending"); s.add_argument("--run-id", required=True); s.set_defaults(fn=cmd_pending)
    s = sub.add_parser("result"); s.add_argument("--run-id", required=True)
    s.add_argument("--task-id", required=True); s.add_argument("--file", required=True)
    s.set_defaults(fn=cmd_result)
    s = sub.add_parser("report"); s.add_argument("--run-id", required=True); s.set_defaults(fn=cmd_report)
    s = sub.add_parser("rollback"); s.add_argument("--baseline-dir", required=True)
    s.set_defaults(fn=cmd_rollback)
    s = sub.add_parser("rollback-sop"); s.add_argument("--run-id", required=True)
    s.set_defaults(fn=cmd_rollback_sop)
    s = sub.add_parser("promote-sop"); s.add_argument("--run-id", required=True)
    s.set_defaults(fn=cmd_promote_sop)
    s = sub.add_parser("patrol"); s.add_argument("--loop", action="store_true")
    s.add_argument("--once", action="store_true"); s.set_defaults(fn=cmd_patrol)
    s = sub.add_parser("console"); s.add_argument("--port", default="15177")
    s.set_defaults(fn=cmd_console)
    s = sub.add_parser("judge-model"); s.add_argument("--model", required=True)
    s.add_argument("--api-url"); s.add_argument("--api-key")
    s.add_argument("--mode", choices=["client", "api"])
    s.set_defaults(fn=cmd_judge_model)
    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
