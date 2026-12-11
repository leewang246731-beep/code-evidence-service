# -*- coding: utf-8 -*-
"""相关度阈值标定（只读）。

在一批「应该有结果 / 应该没有结果」的查询上，用**线上同一套判定函数**（rag_server.judge_candidate）
回放 raw=1 的候选，看不同的阈值组合下：无关查询有多少会漏出、业务问题有多少拿不到结果；
最后再用服务当前生效的规则（非 raw）实测一遍。

- 直接 import rag_server 只用到纯函数（_too_generic / judge_candidate；检索词取 raw=1 响应里的 terms，
其中含线上从语料反查拼回的业务词），不会打开 Chroma。
- 在多个仓库上跑：阈值只在一个仓库上标定的话，换一批语料就不成立。

用法：D:\\chromadb_env\\Scripts\\python.exe calibrate_relevance.py [仓库别名 ...]
阈值定好后写回 rag_server.py 的 REL。
"""
import itertools
import json
import os
import sys
import urllib.parse
import urllib.request

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import rag_server as R  # noqa: E402

TOP_K = 10

# 每个仓库的业务问题（语料里确实有对应内容）。
# 使用前改成你自己的：repo 名 = 你的索引别名；每条查询必须先在语料里人工验证有对应内容。
POSITIVES = {
    "repo_docs": [
        "部署 步骤", "配置 怎么写", "环境 变量 说明", "有哪些检查点", "注意事项",
    ],
    "repo_billing": [
        "发票 开票 流程", "账单 对账 规则", "金额 计算 精度", "退款 怎么处理", "对账 平账 差异",
    ],
    "repo_search": [
        "检索 相关度 阈值", "分词 词典", "向量 维度 模型", "结果 为空 原因", "查询 改写 建议",
    ],
    # jieba 不认识的业务词示例（独立复验时整类查询返回 0 才证明 OOV 拼回生效）：
    # "执行闸是干什么用的", "执行闸", "去重是怎么做的", "去重",
}
# 语料里确实没有对应内容的查询：正确行为就是返回空（人工核对过，不是误杀）
NEG_ABSENT = [("repo_search", "量子加密 认证 流程"), ("repo_billing", "区块链 共识 机制")]

# 与仓库无关 / 无意义：必须一条都不漏
NEG_IRRELEVANT = [
    "齉爨龘靐", "abcd efgh ijkl", "量子色动力学泡茶壶", "今天天气怎么样", "番茄炒蛋的做法",
    "宇宙的尽头是铁岭", "怎么给手机换电池", "足球比赛的越位规则是什么", "xx yy zz", "哈哈哈哈哈哈哈哈",
    "asdf", "紫外线消毒柜推荐", "股票明天会涨吗", "如何训练一只鹦鹉", "zxr qvw kjh",
    "旅游 攻略 推荐", "买什么车好", "周末去哪玩", "红烧肉怎么烧",
]
# 只有通用词 / 疑问词：必须被判为「没有可用于检索的词」而返回空
NEG_GENERIC = [
    "处理", "信息 处理", "怎么做", "怎么办", "系统", "公司", "说明", "功能 介绍", "流程 说明",
    "测试 test", "data 数据", "CP", "info", "列表", "文件", "接口",
]
# 欠具体但有字面指向：允许有结果（不算噪声），只展示不计数
WEAK = ["注意事项", "环境 变量", "部署 步骤", "报错怎么办", "失败怎么办", "不生效怎么办", "配置 怎么写", "有哪些检查点"]

GRID = {
    "lex_vec_min": [0.50, 0.55, 0.59, 0.62],
    "lex_terms_free": [3, 4],
    "vec_strong": [0.71, 0.73, 0.75],
    "min_vec_len": [0, 8, 12, 16],
    "short_extra": [0.0, 0.02],
}


def short(repo):
    return repo.replace("repo_", "")


def _get(url_path):
    with urllib.request.urlopen("http://127.0.0.1:9999" + url_path, timeout=90) as r:
        return json.loads(r.read().decode("utf-8"))


def raw_search(repo, q):
    return _get("/rag/search?repo=%s&q=%s&top_k=%d&raw=1" % (urllib.parse.quote(repo), urllib.parse.quote(q), TOP_K))


def live_search(repo, q):
    return _get("/rag/search?repo=%s&q=%s&top_k=%d" % (urllib.parse.quote(repo), urllib.parse.quote(q), TOP_K))


def simulate(cands, generic, params):
    """按给定阈值回放线上规则（与 _hybrid_search 的非 raw 分支同一逻辑）。"""
    if generic:
        return []
    kept = []
    for c in sorted(cands, key=lambda c: -(c.get("score") or 0)):
        ok, _why = R.judge_candidate({"exact": c.get("exact"), "lexical": c.get("lexical"), "matched": c.get("matchedTerms"),
                                      "vector": c.get("vector"), "chars": c.get("chars"), "nTerms": c.get("nTerms"),
                                      "strongTerms": c.get("strongTerms"),
                                      "rareTerms": c.get("rareTerms")}, params)
        if ok:
            kept.append(c)
        if len(kept) >= TOP_K:
            break
    return kept


def fmt(c):
    if not c:
        return "-"
    return "%s:%s v=%s lex=%s%s %s" % ((c.get("file") or "").split("/")[-1][:34], c.get("line"), c.get("vector"),
                                      "Y" if c.get("lexical") else "N", " exact" if c.get("exact") else "",
                                      (c.get("text") or "")[:26].replace("\n", " "))


def main():
    repos = sys.argv[1:] or list(POSITIVES)
    base = dict(R.REL)
    data = []
    for repo in repos:
        # "a"：语料里确实没有对应内容的查询——正确行为是返回空（实测核对过）
        absent = [q for r, q in NEG_ABSENT if r == repo]
        for sign, cases in (("+", POSITIVES.get(repo, [])), ("-", NEG_IRRELEVANT), ("g", NEG_GENERIC), ("a", absent), ("w", WEAK)):
            for q in cases:
                r = raw_search(repo, q)
                terms = r.get("terms") or []  # 线上实际的检索词（含拼回的业务词）
                data.append({"repo": repo, "sign": sign, "q": q, "cands": r.get("results") or [],
                             "generic": bool(r.get("tooGeneric")), "terms": terms, "err": r.get("vectorError")})
                top = (r.get("results") or [{}])[0]
                print("%s %-10s %-22s terms=%-30s 候选=%-2d 首条 %s%s" % (
                    {"+": "+", "-": "-", "g": "G", "a": "A", "w": "w"}[sign], short(repo), q, ",".join(terms[:6]),
                    len(r.get("results") or []), fmt(top), ("  vectorError=" + r["vectorError"]) if r.get("vectorError") else ""))

    print("\n== 阈值网格（无关+通用词 漏出条数 / 业务问题拿不到结果的条数；越少越好）==")
    keys = list(GRID)
    rows = []
    for values in itertools.product(*(GRID[k] for k in keys)):
        params = dict(base, **dict(zip(keys, values)))
        fp = sum(1 for d in data if d["sign"] in ("-", "g", "a") and simulate(d["cands"], d["generic"], params))
        fn = sum(1 for d in data if d["sign"] == "+" and not simulate(d["cands"], d["generic"], params))
        rows.append((fp, fn, params))
    rows.sort(key=lambda x: (x[0], x[1]))
    for fp, fn, params in rows[:8]:
        print("  漏出 %d / 拿不到 %d   %s" % (fp, fn, json.dumps({k: params[k] for k in keys}, ensure_ascii=False)))
    cur = dict(base)
    fp = sum(1 for d in data if d["sign"] in ("-", "g", "a") and simulate(d["cands"], d["generic"], cur))
    fn = sum(1 for d in data if d["sign"] == "+" and not simulate(d["cands"], d["generic"], cur))
    n_neg = sum(1 for d in data if d["sign"] in ("-", "g", "a"))
    n_pos = sum(1 for d in data if d["sign"] == "+")
    print("  当前 REL：%s" % json.dumps({k: cur[k] for k in keys}, ensure_ascii=False))
    print("  回放：无关/通用词 %d 条中漏出 %d；业务问题 %d 条中拿不到 %d" % (n_neg, fp, n_pos, fn))

    print("\n== 当前阈值下的问题样本 ==")
    for d in data:
        kept = simulate(d["cands"], d["generic"], cur)
        if d["sign"] in ("-", "g", "a") and kept:
            print("  漏出  %-10s %-22s → %d 条，首条 %s" % (short(d["repo"]), d["q"], len(kept), fmt(kept[0])))
        if d["sign"] == "+" and not kept:
            best = max(d["cands"], key=lambda c: (len(c.get("matchedTerms") or []), c.get("vector") or 0), default=None)
            why = R.judge_candidate({"exact": best.get("exact"), "lexical": best.get("lexical"), "matched": best.get("matchedTerms"),
                                     "vector": best.get("vector"), "chars": best.get("chars"), "nTerms": best.get("nTerms"),
                                     "strongTerms": best.get("strongTerms"),
                                     "rareTerms": best.get("rareTerms")}, cur)[1] if best else "-"
            print("  拿不到 %-10s %-22s 最接近的候选 %s  [%s]" % (short(d["repo"]), d["q"], fmt(best), why))

    print("\n== 按服务当前规则实际返回（非 raw）==")
    bad = 0
    for d in data:
        r = live_search(d["repo"], d["q"])
        n = r.get("count", 0)
        ok = (n > 0) if d["sign"] == "+" else (n == 0)
        if d["sign"] == "w":
            continue
        if not ok:
            bad += 1
            print("  BAD %-10s %-22s count=%-2d %s" % (short(d["repo"]), d["q"], n, fmt((r.get("results") or [{}])[0])))
    print("  不符合预期：%d 条（应返回却为空 / 应为空却有结果）" % bad)


if __name__ == "__main__":
    main()
