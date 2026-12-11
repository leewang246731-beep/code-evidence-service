# -*- coding: utf-8 -*-
"""采集器：任务段 → 结构化样本目录 → 账本登记。
保守规则：MySQL 不可用 / manifest 校验不过 / 缺少用户同意 —— 一律不登记，
样本目录留待重试或移入 trash；绝不把不完整的东西计入 20 题池。"""
import os

from . import layout
from . import segmenter as seg


def collect_from_trace(events, storage_root, db, cfg, consent, consented_segment_ids=None):
    """跑一次采集：切分任务段 → 对每个闭合段做三闸门判定 → 同意的段构建样本并登记。
    返回 {"segments": [...], "collected": [sample_id...], "skipped": [...], "ask": [...]}
    consent: 全局布尔（CLI --yes）；consented_segment_ids: 运维台里用户逐段点同意的段。"""
    seg_cfg = cfg.get("segmenter", {})
    segments = seg.split_task_segments(events, seg_cfg)
    collected, skipped, asks = [], [], []
    for segment in segments:
        ask, reasons = seg.should_ask(segment, cfg)
        sid = segment["segment_id"]
        ok_segment = consent is True or (consented_segment_ids and sid in consented_segment_ids)
        if not ask:
            skipped.append({"segment_id": sid, "reasons": reasons})
            continue
        asks.append({"segment_id": sid, "reasons": reasons, "consented": ok_segment})
        if not ok_segment:
            continue
        sample_id = _materialize(segment, reasons, storage_root, db, cfg, consent)
        if sample_id:
            collected.append(sample_id)
    return {"segments": segments, "collected": collected, "skipped": skipped, "asks": asks}


def _materialize(segment, reasons, storage_root, db, cfg, consent):
    import datetime
    question = seg.collect_question(segment)
    first_user = next((e for e in segment["events"] if e.get("role") == "user"), {})
    sample_id = layout.new_id("smp", question, segment["started_at"], segment["ended_at"])
    sd = layout.sample_dir(storage_root, sample_id)
    os.makedirs(sd, exist_ok=True)
    for sub in layout.SAMPLE_SUBDIRS:
        os.makedirs(os.path.join(sd, sub), exist_ok=True)
    # trace：整段事件流落盘（大文件在目录，不进 MySQL）
    with open(os.path.join(sd, "trace", "events.json"), "w", encoding="utf-8") as f:
        import json
        json.dump(segment["events"], f, ensure_ascii=False, indent=2)
    meta = {
        "sample_id": sample_id,
        "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "task_segment_id": segment["segment_id"],
        "branch": first_user.get("branch"),
        "dissatisfaction": {"level": reasons["dissatisfaction"], "signals": reasons["signals"]},
        "endpoints_used": sorted({ep for e in segment["events"] for ep in (e.get("endpoints") or [])}),
        "consent": bool(consent),
        "question": question,
    }
    try:
        manifest, sha = layout.build_manifest(sd, meta)
    except Exception as e:  # noqa: BLE001 —— 建清单失败 = 不登记（目录留给人工检查）
        print("[evo] manifest 构建失败，样本未登记: %s (%s)" % (sample_id, e), flush=True)
        return None
    if not manifest["files"]:
        print("[evo] 样本 %s 无任何轨迹文件，未登记" % sample_id, flush=True)
        return None
    db.upsert_sample(sample_id, os.path.relpath(sd, storage_root).replace(os.sep, "/"),
                     sha, "accepted", segment["segment_id"], meta["branch"],
                     reasons["dissatisfaction"], consent)
    return sample_id


def import_reply_artifacts(sample_id, storage_root, db, reply_files=None, artifact_files=None):
    """客户端把服务回复/最终产物补进样本目录后调用：刷新 manifest 与账本哈希。"""
    sd = layout.sample_dir(storage_root, sample_id)
    ok, manifest, problems = layout.verify_manifest(sd)
    if not ok:
        return {"ok": False, "problems": problems}
    mp = os.path.join(sd, "manifest.json")
    sha = layout.sha256_file(mp)
    status = db.sample_status(sample_id)
    if status is None:
        return {"ok": False, "problems": ["样本不在账本中（先 collect 登记）"]}
    db.upsert_sample(sample_id, os.path.relpath(sd, storage_root).replace(os.sep, "/"),
                     sha, status, manifest.get("task_segment_id"), manifest.get("branch"),
                     (manifest.get("dissatisfaction") or {}).get("level", 0),
                     bool(manifest.get("consent")))
    return {"ok": True, "manifest_sha256": sha}
