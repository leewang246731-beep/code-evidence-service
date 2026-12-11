# -*- coding: utf-8 -*-
"""存储布局：目录规范、manifest 构建/校验、内容寻址哈希。
两层存储的契约：MySQL(evo_*) 只存映射；目录存大文件；manifest.json 是目录内
所有文件的清单与哈希，manifest_sha256 是对 manifest.json 字节的哈希——两层
通过这一对哈希绑定。对账器(reconciler)据此判定"账实是否一致"。"""
import hashlib
import json
import os

SCHEMA_VERSION = 1
SAMPLE_SUBDIRS = ("trace", "reply", "correction", "artifact")


def sha256_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_bytes(b):
    return hashlib.sha256(b).hexdigest()


def new_id(prefix, *parts):
    return prefix + "-" + sha256_bytes("|".join(str(x) for x in parts).encode("utf-8"))[:12]


def sample_dir(storage_root, sample_id):
    return os.path.join(storage_root, "samples", sample_id)


def run_dir(storage_root, run_id):
    return os.path.join(storage_root, "runs", run_id)


def trash_dir(storage_root):
    return os.path.join(storage_root, "trash")


def build_manifest(sample_dir_path, meta):
    """扫描样本目录，生成 manifest.json（含全部文件哈希清单）并落盘。返回 (manifest, sha256)。"""
    files = {}
    for sub in ("trace", "reply", "correction", "artifact"):
        sd = os.path.join(sample_dir_path, sub)
        if not os.path.isdir(sd):
            continue
        for name in sorted(os.listdir(sd)):
            fp = os.path.join(sd, name)
            if os.path.isfile(fp):
                rel = sub + "/" + name
                files[rel] = sha256_file(fp)
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "sample_id": meta["sample_id"],
        "created_at": meta["created_at"],
        "task_segment_id": meta.get("task_segment_id"),
        "branch": meta.get("branch"),
        "dissatisfaction": meta.get("dissatisfaction", {"level": 0, "signals": []}),
        "endpoints_used": meta.get("endpoints_used", []),
        "consent": meta.get("consent", False),
        "question": meta.get("question", ""),
        "files": files,
    }
    raw = (json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    with open(os.path.join(sample_dir_path, "manifest.json"), "wb") as f:
        f.write(raw)
    return manifest, hashlib.sha256(raw).hexdigest()


def verify_manifest(sample_dir_path):
    """校验一个样本目录的账实一致。返回 (ok, manifest|None, problems[])。
    保守原则：任何不一致都算失败，不做部分接受。"""
    problems = []
    mp = os.path.join(sample_dir_path, "manifest.json")
    if not os.path.isfile(mp):
        return False, None, ["manifest.json 缺失"]
    try:
        with open(mp, "rb") as f:
            raw = f.read()
        manifest = json.loads(raw.decode("utf-8"))
    except Exception as e:  # noqa: BLE001 —— 损坏清单按失败处理
        return False, None, ["manifest.json 解析失败: %s" % e]
    if manifest.get("schema_version") != SCHEMA_VERSION:
        problems.append("schema_version 不符")
    if not manifest.get("consent"):
        problems.append("缺少用户同意标记")
    for rel, expected in (manifest.get("files") or {}).items():
        fp = os.path.join(sample_dir_path, rel.replace("/", os.sep))
        if not os.path.isfile(fp):
            problems.append("文件缺失: " + rel)
            continue
        if sha256_file(fp) != expected:
            problems.append("哈希不符: " + rel)
    actual_files = set()
    for sub in SAMPLE_SUBDIRS:
        sd = os.path.join(sample_dir_path, sub)
        if os.path.isdir(sd):
            for name in os.listdir(sd):
                actual_files.add(sub.replace(os.sep, "/") + "/" + name)
    extra = actual_files - set(manifest.get("files") or {})
    if extra:
        problems.append("清单外文件: " + ", ".join(sorted(extra)))
    if problems:
        return False, manifest, problems
    return True, manifest, []


def build_run_snapshot(run_dir_path, meta):
    """冻结一次自进化任务的快照（题库引用/策略指纹/预算），返回 (snapshot, sha256)。"""
    raw = (json.dumps(meta, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    with open(os.path.join(run_dir_path, "snapshot.json"), "wb") as f:
        f.write(raw)
    return meta, hashlib.sha256(raw).hexdigest()



def sha256_dir(d):
    import hashlib
    h = hashlib.sha256()
    for root, _, files in sorted(os.walk(d)):
        for name in sorted(files):
            fp = os.path.join(root, name)
            h.update(os.path.relpath(fp, d).encode('utf-8'))
            with open(fp, 'rb') as f:
                h.update(f.read())
    return h.hexdigest()
