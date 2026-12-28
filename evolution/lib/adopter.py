# -*- coding: utf-8 -*-
"""转正执行器：候选 → 新基线。唯一的"写主服务"路径。
流程：备份当前策略 → 原子替换候选 → 重启 9998 → 健康验收 → 失败自动回滚。
SOP 传播为**追加语义**（绝不覆盖客户端现有 SKILL.md 正文）。
9999 守护进程全程不重启（策略层不影响它）。"""
import os
import re
import shutil
import subprocess
import time
import urllib.request

from . import layout

POLICY_FILES = ["rag_policy.json", "domain_words.txt"]


def rag_dir(daemon_home):
    return os.path.join(daemon_home, "rag")


def copy_retry(src, dst, attempts=4, delay=0.25):
    """Windows 上对刚创建目录立即写入偶发 FileNotFoundError（过滤驱动竞态）——带退避重试。"""
    last = None
    for i in range(attempts):
        try:
            shutil.copy2(src, dst)
            return True
        except FileNotFoundError as e:
            last = e
            time.sleep(delay * (i + 1))
    raise last


def _health_ok(url, timeout=5):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def _port_of(url, default):
    m = re.search(r":(\d{1,5})/?$", url or "")
    return m.group(1) if m else str(default)


def _pids_on_port(port):
    r = subprocess.run(["netstat", "-ano"], capture_output=True, text=True)
    out = r.stdout or ""
    return [line.split()[-1] for line in out.splitlines()
            if "LISTENING" in line and (":" + port + " ") in line]


def backup_policy_files(daemon_home, dest_dir):
    """备份当前（基线）策略文件。返回备份清单；空 = 无法确认基线，调用方应拒绝转正。"""
    os.makedirs(dest_dir, exist_ok=True)
    backed = []
    for name in POLICY_FILES:
        src = os.path.join(rag_dir(daemon_home), name)
        if os.path.isfile(src):
            copy_retry(src, os.path.join(dest_dir, name))
            backed.append(name)
    return backed


def apply_candidate(daemon_home, candidate_policy_dir):
    """把候选策略文件复制进 daemon/rag/（此时尚未重启，重启在验收步骤）。"""
    applied = []
    for name in POLICY_FILES:
        src = os.path.join(candidate_policy_dir, name)
        if os.path.isfile(src):
            copy_retry(src, os.path.join(rag_dir(daemon_home), name))
            applied.append(name)
    return applied


def restore_policy(daemon_home, src_dir):
    """恢复策略文件（回滚路径）。返回恢复清单。"""
    restored = []
    for name in POLICY_FILES:
        src = os.path.join(src_dir, name)
        if os.path.isfile(src):
            copy_retry(src, os.path.join(rag_dir(daemon_home), name))
            restored.append(name)
    return restored


def restart_rag(cfg, timeout=90):
    """按 PID 停 9998（杀掉全部监听进程）→ 拉起 → 轮询 /rag/health。返回 (ok, detail)。"""
    rag_port = _port_of(cfg.get("rag_base_url"), 9998)
    pids = _pids_on_port(rag_port)
    for pid in pids:
        subprocess.run(["taskkill", "/F", "/PID", pid], capture_output=True)
    if pids:
        time.sleep(1)
    python_exe = cfg.get("pyenv_python")
    daemon_home = cfg.get("daemon_home")
    if not python_exe or not daemon_home:
        return False, "pyenv_python / daemon_home 未配置"
    full = os.path.join(rag_dir(daemon_home), "rag_server.py")
    if not os.path.isfile(full):
        return False, "rag_server.py 不存在: " + full
    try:
        flags = 0x00000008 if os.name == "nt" else 0  # DETACHED_PROCESS：脱离父进程存活
        subprocess.Popen([python_exe, full], cwd=rag_dir(daemon_home),
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=flags)
    except Exception as e:  # noqa: BLE001
        return False, "拉起失败: %s" % e
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _health_ok(cfg.get("rag_health_url", "http://127.0.0.1:9998/rag/health")):
            return True, "health 200"
        time.sleep(2)
    return False, "重启后 %ds 内 /rag/health 未恢复" % timeout


def propagate_sop(sop_addendum_path, skill_targets, run_id):
    """SOP 传播 = **追加语义**：把增补内容追加到各端现有 SKILL.md（带 run 版本标记），
    绝不覆盖客户端技能原文——原文丢失等于破坏既有能力。含该标记则幂等跳过。"""
    if not os.path.isfile(sop_addendum_path):
        return [], []
    with open(sop_addendum_path, encoding="utf-8") as f:
        addendum = f.read()
    marker = "自进化增补（%s）" % run_id
    done, failed = [], []
    for t in skill_targets:
        t = os.path.expanduser(t)
        try:
            os.makedirs(t, exist_ok=True)
            sk = os.path.join(t, "SKILL.md")
            text = ""
            if os.path.isfile(sk):
                with open(sk, encoding="utf-8") as f:
                    text = f.read()
            if marker in text:
                done.append(t + "（已含该增补，幂等跳过）")
                continue
            with open(sk, "a", encoding="utf-8") as f:
                f.write("\n\n## " + marker + "\n\n" + addendum + "\n")
            done.append(t)
        except Exception as e:  # noqa: BLE001
            failed.append("%s（%s）" % (t, e))
    return done, failed


def rollback_sop(skill_targets, run_id):
    """撤销 propagate_sop 追加到各端 SKILL.md 的增补段（按 run 标记精确切除，只动那一节）。
    增补段格式固定为 `## 自进化增补（<run_id>）` 起头；若其后还有别的 run 的增补段，只删本节。
    幂等：文件不存在或已无该标记 → 记入 missing。返回 {"removed","missing","failed"}。"""
    hdr = "## 自进化增补（%s）" % run_id
    removed, missing, failed = [], [], []
    for t in skill_targets or []:
        t = os.path.expanduser(t)
        sk = os.path.join(t, "SKILL.md")
        if not os.path.isfile(sk):
            missing.append(t)
            continue
        try:
            with open(sk, encoding="utf-8") as f:
                text = f.read()
            idx = text.find(hdr)
            if idx < 0:
                missing.append(t)
                continue
            nxt = text.find("## 自进化增补（", idx + len(hdr))
            end = nxt if nxt >= 0 else len(text)
            before = text[:idx].rstrip("\n")
            after = text[end:].lstrip("\n")
            if before and after:
                new_text = before + "\n\n" + after
            elif before:
                new_text = before + "\n"
            else:
                new_text = after
            with open(sk, "w", encoding="utf-8", newline="\n") as f:
                f.write(new_text)
            removed.append(t)
        except Exception as e:  # noqa: BLE001
            failed.append("%s（%s）" % (t, e))
    return {"removed": removed, "missing": missing, "failed": failed}


def stage_sop_shadow(sop_addendum_path, storage_root, run_id):
    """SOP 影子模式（sop_shadow=true，默认）：只把增补写进本 run 的 sop-shadow 目录，
    **不碰**客户端 SKILL.md；由人审后用 promote_sop / `evo_cli promote-sop --run-id <run>` 再传播。
    返回影子文件绝对路径；没有增补返回 None。"""
    if not sop_addendum_path or not os.path.isfile(sop_addendum_path):
        return None
    shadow_dir = os.path.join(storage_root, "runs", run_id, "sop-shadow")
    os.makedirs(shadow_dir, exist_ok=True)
    dst = os.path.join(shadow_dir, "SKILL-ADDENDUM.md")
    copy_retry(sop_addendum_path, dst)
    return dst


def promote_sop(cfg, storage_root, run_id):
    """把影子模式落盘的 SOP 增补传播到 skill_targets（人审后手工执行；幂等，可 rollback_sop 撤销）。"""
    src = os.path.join(storage_root, "runs", run_id, "sop-shadow", "SKILL-ADDENDUM.md")
    if not os.path.isfile(src):
        return {"ok": False, "reason": "没有影子 SOP 增补（该 run 未走影子模式或没有 SOP 增补）: " + src}
    done, failed = propagate_sop(src, cfg.get("skill_targets", []), run_id)
    return {"ok": len(failed) == 0, "done": done, "failed": failed,
            "rollback_cmd": "evo_cli rollback-sop --run-id %s" % run_id}


def adopt(cfg, candidate_policy_dir, run_id, db, storage_root, sop_addendum_path=None, backup_dir=None):
    """候选转正：应用候选 + 重启验收 + SOP 追加传播 + 基线指针前移。
    backup_dir 由调用方（调度器在 apply_candidate 前已备份基线）提供；缺基线备份 = 拒绝转正。
    转正后自动重启验收（新策略随 9998 重启加载；reset_policy_defaults 由测试/回滚使用）。"""
    daemon_home = cfg.get("daemon_home")
    backup_dir = backup_dir or os.path.join(storage_root, "runs", run_id, "policy-baseline")
    backed = backup_policy_files(daemon_home, backup_dir)
    missing = [n for n in POLICY_FILES if n not in backed]
    if missing:
        return {"ok": False, "reason": "基线备份不完整（缺: %s）——拒绝在未知基线上转正" % ", ".join(missing)}
    applied = apply_candidate(daemon_home, candidate_policy_dir)
    ok, detail = restart_rag(cfg)
    if not ok:
        restored = restore_policy(daemon_home, backup_dir)
        ok2, detail2 = restart_rag(cfg)
        if not ok2:
            return {"ok": False, "reason": "回滚后服务仍未恢复（严重）: " + detail2, "restored": restored}
        return {"ok": False, "reason": "重启验收失败（已自动回滚基线策略）: " + detail, "restored": restored}
    # SOP 增补：默认影子模式（sop_shadow=true）——只落本 run 的 sop-shadow 目录，不碰客户端 SKILL.md；
    # 人审后 `evo_cli promote-sop --run-id <run>` 再传播。显式 sop_shadow=false 才自动传播（兼容旧行为）。
    sop_done, sop_failed, sop_shadowed = [], [], []
    if sop_addendum_path:
        if cfg.get("sop_shadow", True):
            shadow_file = stage_sop_shadow(sop_addendum_path, storage_root, run_id)
            if shadow_file:
                sop_shadowed.append(shadow_file)
        else:
            sop_done, sop_failed = propagate_sop(sop_addendum_path, cfg.get("skill_targets", []), run_id)
    prev = db.latest_baseline()
    prev_pointer = (prev or {}).get("pointer_sha256")
    new_version = int((prev or {}).get("version") or 0) + 1
    pointer = layout.sha256_dir(candidate_policy_dir)
    db.insert_baseline(new_version, os.path.relpath(backup_dir, storage_root).replace(os.sep, "/"),
                       pointer, run_id, "adopted")
    out = {"ok": True, "version": new_version, "pointer_sha256": pointer,
           "prev_pointer_sha256": prev_pointer,
           "applied_files": applied, "backup_dir": backup_dir,
           "sop_propagated": sop_done, "sop_failed": sop_failed,
           "sop_rollback_cmd": "evo_cli rollback-sop --run-id %s" % run_id}
    if sop_shadowed:
        out["sop_shadowed"] = sop_shadowed
        out["sop_promote_cmd"] = "evo_cli promote-sop --run-id %s" % run_id
    return out


def rollback_to(cfg, baseline_policy_dir):
    """人工回滚：恢复到指定基线策略并重启验收。"""
    daemon_home = cfg.get("daemon_home")
    restored = restore_policy(daemon_home, baseline_policy_dir)
    ok, detail = restart_rag(cfg)
    return {"ok": ok, "restored": restored, "detail": detail}
