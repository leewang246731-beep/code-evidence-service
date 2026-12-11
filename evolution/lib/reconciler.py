# -*- coding: utf-8 -*-
"""对账器：账本(MySQL evo_sample) 与 仓库(samples/ 目录) 双向核对。
保守规则只有一种处置——不符即废弃（移入 trash + 审计），绝不修复凑数：
  1. 账有、实缺 / manifest 损坏 / 哈希不符  → 样本废弃（不计入 20 题池）
  2. 实有、账无（孤儿目录）                → 移入 trash（不认领）
  3. 账标 accepted 但 consent=false        → 废弃（无同意不入池）
对账时机：发起自进化前强制 + 定时巡检 + 服务重启后。
"""
import os
import shutil

from . import layout


def _move_to_trash(storage_root, db, kind, ref_id, dir_path, reason):
    trash = layout.trash_dir(storage_root)
    os.makedirs(trash, exist_ok=True)
    dest = layout.new_id("trash", ref_id or "", dir_path)
    try:
        shutil.move(dir_path, os.path.join(trash, dest))
    except Exception as e:  # noqa: BLE001 —— 移动失败也要登记，绝不让坏样本留在池里
        reason = reason + "（trash 移动失败: %s）" % e
    if db:
        db.add_discard(kind, ref_id, os.path.relpath(dir_path, storage_root).replace(os.sep, "/"), reason)
    print("[evo][reconcile] 废弃 %s %s — %s" % (kind, ref_id or "", reason), flush=True)


def reconcile(storage_root, db, cfg):
    """跑一次全量对账。返回统计 {"checked","discarded","orphans","clean"}。
    db 不可用（None）时：只报告孤儿目录，不动账本侧样本（保守——没有账本就没法判定归属）。"""
    st = {"checked": 0, "discarded": 0, "orphans": 0, "clean": 0}
    samples_root = os.path.join(storage_root, "samples")
    os.makedirs(samples_root, exist_ok=True)
    on_disk = {d for d in os.listdir(samples_root)
               if os.path.isdir(os.path.join(samples_root, d)) and not d.startswith(".")}
    mappings = db.all_sample_mappings() if db else {}

    # 1) 账 → 实
    for sample_id, dir_rel in mappings.items():
        st["checked"] += 1
        dir_path = os.path.join(storage_root, dir_rel.replace("/", os.sep))
        if sample_id not in on_disk:
            st["discarded"] += 1
            if db:
                db.set_sample_discarded(sample_id, dir_rel)
            continue
        ok, manifest, problems = layout.verify_manifest(dir_path)
        if not ok:
            st["discarded"] += 1
            if db:
                db.set_sample_discarded(sample_id, dir_rel)
            _move_to_trash(storage_root, db, "sample", sample_id, dir_path,
                           "；".join(problems[:4]))
            on_disk.discard(sample_id)
            continue
        if manifest and not manifest.get("consent") and db:
            db.set_sample_discarded(sample_id, dir_rel)
            _move_to_trash(storage_root, db, "sample", sample_id, dir_path, "无用户同意标记")
            on_disk.discard(sample_id)
            st["discarded"] += 1
            continue
        st["clean"] += 1

    # 2) 实 → 账（孤儿）
    for sample_id in sorted(on_disk):
        if sample_id not in mappings:
            st["orphans"] += 1
            _move_to_trash(storage_root, db, "orphan_dir", sample_id,
                           os.path.join(samples_root, sample_id), "目录存在但账本无映射（不认领）")

    # 3) 池子够不够
    pool = db.accepted_count() if db else 0
    need = int((cfg.get("thresholds") or {}).get("min_samples", 20))
    st["pool_ready"] = pool >= need
    st["pool_count"] = pool
    return st
