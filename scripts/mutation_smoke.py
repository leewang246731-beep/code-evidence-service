# -*- coding: utf-8 -*-
"""变异测试冒烟（零依赖，仅标准库）：对自进化安全阀做少量定点变异，验证测试能杀死它们。

用法：
    python scripts/mutation_smoke.py [--python <exe>] [--json <out>]

为什么不直接用 mutmut：
    2026-12-28 在本机（Windows + Python 3.11）试跑 mutmut 3.10.0：worker 进程在 spawn 模式下
    反复异常退出（MutantGenerationWorkerDiedException；--max-children 1 仍失败）。为保证
    Windows / 内网离线可复现，这里用标准库实现等效的最小变异测试：
      复制 evolution/ 到临时目录 → 对目标文件做一处文本替换 → 在该副本上运行针对性 unittest 模块
      → 测试失败 = 杀死（KILLED），测试仍通过 = 存活（SURVIVED）。
    Linux/macOS 上仍可用 mutmut；本脚本是任意平台可离线跑的冒烟（docs/adr/0006）。

约定：
    - 每个 MUTANT 的 old 在其文件中必须恰好出现一次（0 次或多次 → 直接报错，防止空转）。
    - 先跑一遍未变异副本的同一组测试作为基线；基线失败则中止（避免把"测试本来就挂"算成 KILLED）。
    - 全部 KILLED → exit 0；有 SURVIVED / 出错 → exit 1。
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 定点变异表：每个都对应一条安全阀语义；tests 为 evolution/test 下的 unittest 模块名。
MUTANTS = [
    {
        "id": "G1", "file": "evolution/lib/gate.py", "tests": ["test_gate_v2"],
        "desc": "improved==0 不再阻断（无增益仍可能 PASS）",
        "old": '    elif stats["improved"] == 0:',
        "new": '    elif stats["improved"] < 0:',
    },
    {
        "id": "G2", "file": "evolution/lib/gate.py", "tests": ["test_gate_v2"],
        "desc": "退化判定阈值被放大（真实退步不阻断）",
        "old": "    regressed = [(c, d) for c, d in deltas if d < -borderline]",
        "new": "    regressed = [(c, d) for c, d in deltas if d < -10.0]",
    },
    {
        "id": "G3", "file": "evolution/lib/gate.py", "tests": ["test_gate_v2"],
        "desc": "满意题修复增量门槛失效",
        "old": "    elif issue_repair_delta is not None and issue_repair_delta < min_improve:",
        "new": "    elif issue_repair_delta is not None and issue_repair_delta < 0:",
    },
    {
        "id": "P1", "file": "evolution/lib/patch_apply.py", "tests": ["test_patch_apply", "test_sop_guard"],
        "desc": "SOP 注入扫描命中后仍放行",
        "old": "    if hits:",
        "new": "    if False:",
    },
    {
        "id": "P2", "file": "evolution/lib/patch_apply.py", "tests": ["test_patch_apply", "test_sop_guard"],
        "desc": "SOP 行数上限失效",
        "old": "    if len(lines) > max_lines:",
        "new": "    if len(lines) > max_lines * 100:",
    },
    {
        "id": "P3", "file": "evolution/lib/patch_apply.py", "tests": ["test_patch_apply", "test_sop_guard"],
        "desc": "domain_words 词条上限失效",
        "old": "    if len(words) > max_words:",
        "new": "    if len(words) > max_words * 100:",
    },
    {
        "id": "L1", "file": "evolution/lib/leak_check.py", "tests": ["test_leak_check"],
        "desc": "任务身份归一不再去括号注记",
        "old": '    text = _PAREN_RE.sub("", text)',
        "new": "    text = text",
    },
    {
        "id": "L2", "file": "evolution/lib/leak_check.py", "tests": ["test_leak_check"],
        "desc": "泄漏集合算成并集（无泄漏也报泄漏）",
        "old": "    leaked = sorted(train_keys & test_keys)",
        "new": "    leaked = sorted(train_keys | test_keys)",
    },
]


def _copy_evolution(dest):
    src = os.path.join(ROOT, "evolution")
    shutil.copytree(src, os.path.join(dest, "evolution"),
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))


def _run_tests(python_exe, evo_dir, modules):
    cwd = os.path.join(evo_dir, "test")
    cmd = [python_exe, "-m", "unittest", *modules]
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=120)
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def _apply_mutation(evo_dir, m):
    path = os.path.join(evo_dir, m["file"].split("evolution/", 1)[1] if m["file"].startswith("evolution/") else m["file"])
    with open(path, encoding="utf-8") as f:
        text = f.read()
    n = text.count(m["old"])
    if n != 1:
        raise RuntimeError("变异点 %s 在 %s 出现 %d 次（应为 1 次）：%r" % (m["id"], m["file"], n, m["old"][:60]))
    text = text.replace(m["old"], m["new"], 1)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def main():
    ap = argparse.ArgumentParser(description="mutation smoke (stdlib only)")
    ap.add_argument("--python", default=sys.executable)
    ap.add_argument("--json", default=None, help="把结果写到 JSON 文件")
    args = ap.parse_args()

    # 0) 基线：未变异副本必须通过同样的测试
    with tempfile.TemporaryDirectory(prefix="mut-base-") as td:
        _copy_evolution(td)
        mods = sorted({t for m in MUTANTS for t in m["tests"]})
        rc, out = _run_tests(args.python, os.path.join(td, "evolution"), mods)
        if rc != 0:
            print("[ABORT] 基线测试失败（未变异副本），无法开始变异测试：\n" + "\n".join(out.splitlines()[-15:]))
            return 2
    print("[baseline] %d 个测试模块在未变异副本上通过" % len(mods))

    results = []
    for m in MUTANTS:
        with tempfile.TemporaryDirectory(prefix="mut-") as td:
            _copy_evolution(td)
            evo_dir = os.path.join(td, "evolution")
            try:
                _apply_mutation(evo_dir, m)
            except Exception as e:  # noqa: BLE001
                print("[ERROR] %s %s — %s" % (m["id"], m["file"], e))
                results.append({"id": m["id"], "file": m["file"], "desc": m["desc"], "status": "error", "detail": str(e)})
                continue
            rc, out = _run_tests(args.python, evo_dir, m["tests"])
            status = "KILLED" if rc != 0 else "SURVIVED"
            tail = "" if status == "KILLED" else "\n".join(out.splitlines()[-4:])
            print("[%s] %s %s — %s（tests: %s）" % (status, m["id"], m["file"], m["desc"], ",".join(m["tests"])))
            results.append({"id": m["id"], "file": m["file"], "desc": m["desc"], "status": status,
                            "tests": m["tests"], "tail": tail})

    killed = sum(1 for r in results if r["status"] == "KILLED")
    survived = [r["id"] for r in results if r["status"] == "SURVIVED"]
    errors = [r["id"] for r in results if r["status"] == "error"]
    print("\n== mutation smoke ==  KILLED %d/%d · SURVIVED %s · ERROR %s"
          % (killed, len(results), survived or "-", errors or "-"))
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump({"total": len(results), "killed": killed, "results": results}, f, ensure_ascii=False, indent=2)
        print("json written: " + args.json)
    return 0 if killed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
