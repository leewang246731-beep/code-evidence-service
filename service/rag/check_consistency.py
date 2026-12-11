# -*- coding: utf-8 -*-
"""一次性只读核对：RAG 的 MySQL 与内存/Chroma 语料是否账实一致、kind 元数据是否齐全、检索质量抽样。
只读，不写任何数据；不直接打开 Chroma 目录（那会和 9998 进程抢同一个库），Chroma 侧数字取自 /rag/stats。
用法：D:\\chromadb_env\\Scripts\\python.exe check_consistency.py
"""
import io
import json
import os
import sys
import urllib.parse
import urllib.request

import pymysql

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import envfill  # noqa: E402


def get(url_path):
    with urllib.request.urlopen("http://127.0.0.1:9999" + url_path, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


def mysql_rows(repo):
    # 和服务同一套配置加载：rag_config.json 里是 ${VAR} 占位符，真正的环境变量优先，缺的从 secrets.env 补
    with io.open(os.path.join(HERE, "rag_config.json"), encoding="utf-8-sig") as f:
        cfg = json.load(f)["mysql"]
    envfill.load_secrets_file(envfill.secrets_path_for(os.path.join(HERE, "rag_config.json")))
    cfg = envfill.expand_config(cfg)
    conn = pymysql.connect(host=cfg["host"], port=int(cfg["port"]), user=cfg["user"], password=cfg["password"],
                           database=cfg["database"], charset="utf8mb4", connect_timeout=10, read_timeout=60)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM rag_chunk WHERE repo=%s", (repo,))
            return cur.fetchone()[0]
    finally:
        conn.close()


def search(repo, q, mode="hybrid"):
    return get("/rag/search?repo=%s&q=%s&top_k=8&mode=%s" % (urllib.parse.quote(repo), urllib.parse.quote(q), mode))


def short(repo):
    return repo.replace("repo_", "")


def main():
    stats = get("/rag/stats")
    print("== 账实一致（Chroma 语料 vs MySQL）与 kind 元数据 ==  loading=%s" % stats.get("loading"))
    total_c = total_m = 0
    for repo, s in stats["repos"].items():
        n_mysql = mysql_rows(repo)
        total_c += s["chunks"]
        total_m += n_mysql
        kinds = " ".join("%s=%d" % (k, v) for k, v in sorted(s["kinds"].items(), key=lambda kv: -kv[1]))
        print("  %-14s chroma=%-6d mysql=%-6d %-8s files=%-5d kind: %s" % (
            short(repo), s["chunks"], n_mysql, "OK" if s["chunks"] == n_mysql else "MISMATCH", s["files"], kinds))
    print("  合计 chroma=%d mysql=%d" % (total_c, total_m))

    print("\n== 检索质量抽样（hybrid）==")
    cases = [
        ("repo_docs", "部署 步骤"),
        ("repo_docs", "配置 怎么写"),
        ("repo_billing", "发票 开票 流程"),
        ("repo_billing", "账单 对账 规则"),
        ("repo_search", "检索 相关度 阈值"),
        # 以下应当为空（无关词 / 只有通用词）
        ("repo_docs", "齉爨龘靐"),
        ("repo_docs", "怎么做"),
        ("repo_docs", "量子色动力学泡茶壶"),
    ]
    for repo, q in cases:
        r = search(repo, q)
        res = r.get("results") or []
        top = res[0] if res else None
        print("  %-12s %-20s count=%-2d terms=%s" % (short(repo), q, r.get("count"), ",".join((r.get("terms") or [])[:4])))
        if top:
            print("      首条 %s:%s [%s] bm25=%s vec=%s%s%s  %s" % (
                top.get("file"), top.get("line"), top.get("kind"), top.get("bm25"), top.get("vector"),
                " exact" if top.get("exact") else "", " WEAK" if top.get("weak") else "",
                (top.get("text") or "")[:44].replace("\n", " ")))
        if r.get("vectorError"):
            print("      vectorError:", r["vectorError"])


if __name__ == "__main__":
    main()
