# -*- coding: utf-8 -*-
"""自动巡检进程：定时账实对账 + 素材池监控 + 状态上报。
客户端无关——它只对账本(MySQL evo_*)与目录(storage_root)说话，从不碰任何 AI 客户端。

用法：
  python evolution/evo_cli.py patrol --loop        # 常驻（默认间隔取 config）
  python evolution/evo_cli.py patrol --once        # 单次（给任务计划程序/cron 用）
Windows 自启：任务计划程序运行 patrol --loop；Linux：systemd/cron。"""
import time

from . import reconciler as rec


def patrol_once(storage_root, db, cfg):
    """单次巡检：对账 + 池子状态。返回统计 dict；任何异常都不抛出（巡检绝不伤主服务）。"""
    try:
        st = rec.reconcile(storage_root, db, cfg)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)}
    th = cfg.get("thresholds", {})
    need = int(th.get("min_samples", 20))
    st["ok"] = True
    st["note"] = ("素材池已就绪（%d/%d），可发起自进化" % (st["pool_count"], need)
                  if st["pool_ready"] else "素材池 %d/%d" % (st["pool_count"], need))
    return st


def patrol_loop(storage_root, db, cfg, log=lambda msg: print(msg, flush=True)):
    """常驻巡检。间隔 = reconcile_interval_hours（小时），默认 6h；首次立即执行。"""
    hours = float(cfg.get("reconcile_interval_hours", 6))
    interval = max(0.05, hours) * 3600
    log("[patrol] 常驻巡检启动，间隔 %gh —— 只对账与上报，绝不触碰主服务" % hours)
    while True:
        st = patrol_once(storage_root, db, cfg)
        log("[patrol] " + json_str(st))
        time.sleep(interval)


def json_str(st):
    import json
    return json.dumps(st, ensure_ascii=False)
