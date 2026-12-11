# -*- coding: utf-8 -*-
"""转正执行器：候选 → 新基线。唯一的"写主服务"路径。
全程：备份 → 原子替换策略文件 → 重启 9998 → 健康验收 → 失败自动回滚。
9999 守护进程全程不重启（策略层不影响它）。"""
import os
import shutil
import subprocess
import time
import urllib.request

from . import layout

POLICY_FILES = ["rag_policy.json", "domain_words.txt"]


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


def rag_dir(daemon_home):
    return os.path.join(daemon_home, "rag")


def _health_ok(url, timeout=5):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def _pid_on_port(port):
    r = subprocess.run(["netstat", "-ano"], capture_output=True, text=True)
    out = r.stdout or ""
    for line in out.splitlines():
        if "LISTENING" in line and (":%s " % port) in line:
            return line.split()[-1]
    return None


def backup_policy_files(daemon_home, dest_dir):
    """备份当前（基线）策略文件。返回备份清单；空 = 无法确认基线，拒绝转正。"""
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
    """按 PID 停 9998 → 拉起 → 轮询 /rag/health。返回 (ok, detail)。"""
    rag_port = str((cfg.get("rag_base_url") or "http://127.0.0.1:9998").rstrip("/").split(":")[-1] or "9998")
    pid = _pid_on_port(rag_port)
    if pid:
        subprocess.run(["taskkill", "/F", "/PID", pid], capture_output=True)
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


def propagate_sop(sop_src, skill_targets):
    """SOP 传播：把新 SKILL.md 覆盖到各客户端技能目录（文件替换，无服务重启）。"""
    done, failed = [], []
    for t in skill_targets:
        t = os.path.expanduser(t)
        try:
            os.makedirs(t, exist_ok=True)  # 完整目标目录（首次接入时 code-evidence 子目录尚不存在）
            copy_retry(os.path.join(sop_src, "SKILL.md"), os.path.join(t, "SKILL.md"))
            done.append(t)
        except Exception as e:  # noqa: BLE001
            failed.append("%s（%s）" % (t, e))
    return done, failed


def adopt(cfg, candidate_policy_dir, run_id, db, storage_root, sop_src=None, backup_dir=None):
    """候选转正：应用候选 + 重启验收 + 基线指针前移。
    backup_dir 必须由调用方提前准备好（每轮 apply_candidate 前已备份当前态）——
    本函数不再自行备份，避免把候选态误存成基线。"""
    daemon_home = cfg.get("daemon_home")
    backup_dir = backup_dir or os.path.join(storage_root, "runs", run_id, "policy-baseline")
    missing = [n for n in POLICY_FILES if not os.path.isfile(os.path.join(backup_dir, n))]
    if missing:
        return {"ok": False,
                "reason": "基线备份不完整（缺: %s）——拒绝在未知基线上转正" % ", ".join(missing)}
    applied = apply_candidate(daemon_home, candidate_policy_dir)
    ok, detail = restart_rag(cfg)
    if not ok:
        restored = restore_policy(daemon_home, backup_dir)
        restart_rag(cfg)
        return {"ok": False, "reason": "重启验收失败，已自动回滚到原基线: " + detail,
                "applied": applied, "restored": restored}
    sop_done, sop_failed = [], []
    if sop_src and os.path.isdir(sop_src):
        sop_done, sop_failed = propagate_sop(sop_src, cfg.get("skill_targets", []))
    prev = db.latest_baseline()
    new_version = int((prev or {}).get("version") or 0) + 1
    pointer = layout.sha256_dir(candidate_policy_dir)
    db.insert_baseline(new_version, os.path.relpath(backup_dir, storage_root).replace(os.sep, "/"),
                       pointer, run_id, "adopted")
    return {"ok": True, "version": new_version, "pointer_sha256": pointer,
            "applied_files": applied, "backup_dir": backup_dir,
            "sop_propagated": sop_done, "sop_failed": sop_failed}


def rollback_to(cfg, baseline_policy_dir):
    """人工回滚：恢复到指定基线策略并重启验收。"""
    daemon_home = cfg.get("daemon_home")
    restored = restore_policy(daemon_home, baseline_policy_dir)
    ok, detail = restart_rag(cfg)
    return {"ok": ok, "restored": restored, "detail": detail}
