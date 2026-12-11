# -*- coding: utf-8 -*-
"""判官 API 直连模式（LLM-as-Judge，骨架移植自维护者 all_ds/backend/eval）。

两种判官执行方式（evolution_config.json -> judge.mode）：
  "client"（默认）—— 判官任务包交给客户端 AI（工具默认模型）执行，见 orchestrator；
  "api"           —— 调度器服务端直连用户配置的 OpenAI 兼容 /chat/completions，
                     客户端不在场也能完成测评（适合内网无人值守）。

对齐 all_ds 的工程模式：
  逐维度独立调用 / 强类型 JSON 输出 + 鲁棒提取 / 3 次重试 / 输入截断 / 安全格式化。
"""
import json
import re
import time
import urllib.request

MAX_INPUT_CHARS = 24000
MAX_RETRIES = 3
RETRY_DELAY = 1.5


def _truncate(text, limit=MAX_INPUT_CHARS):
    t = str(text or "")
    if len(t) <= limit:
        return t
    return t[:limit] + "\n…[输入超长已截断 %d 字符]" % (len(t) - limit)


def _safe_format(template, **kw):
    """{占位符} 安全填充：值里的花括号不会破坏模板；未知占位符原样保留。"""
    out = template
    for k, v in kw.items():
        out = out.replace("{" + k + "}", str(v))
    return out


def _extract_json(text):
    """鲁棒 JSON 提取：裸 JSON / ```json 围栏 / 首个平衡大括号。"""
    if not text:
        raise ValueError("判官返回为空")
    m = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    if m:
        text = m.group(1)
    text = text.strip()
    try:
        return json.loads(text)
    except Exception:  # noqa: BLE001
        start = text.find("{")
        if start < 0:
            raise ValueError("判官返回里找不到 JSON")
        depth = 0
        for i in range(start, len(text)):
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
                if depth == 0:
                    return json.loads(text[start:i + 1])
        raise ValueError("JSON 不平衡")


class JudgeAPI:
    """服务端直连判官。api_url 到 /v1 为止；模型与密钥来自配置。"""

    def __init__(self, judge_cfg):
        self.url = (judge_cfg.get("api_url") or "").rstrip("/")
        self.model = judge_cfg.get("api_model") or ""
        self.key = judge_cfg.get("api_key") or ""
        self.timeout = int(judge_cfg.get("timeout_seconds", 60))
        if not self.url or not self.model:
            raise SystemExit("[evo] judge.mode=api 需要 judge.api_url 与 judge.api_model "
                             "（OpenAI 兼容 /chat/completions；本地 Ollama 亦可）")

    def chat(self, system, user):
        body = json.dumps({
            "model": self.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "temperature": 0,
        }).encode("utf-8")
        last = None
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                req = urllib.request.Request(
                    self.url + "/chat/completions", data=body,
                    headers={"content-type": "application/json",
                             "authorization": "Bearer " + self.key if self.key else ""})
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    data = json.loads(r.read().decode("utf-8"))
                return data["choices"][0]["message"]["content"]
            except Exception as e:  # noqa: BLE001
                last = e
                if attempt < MAX_RETRIES:
                    time.sleep(RETRY_DELAY * attempt)
        raise RuntimeError("判官调用 %d 次均失败: %s" % (MAX_RETRIES, last))

    # ---- 逐维度评分（两侧各一次调用） ----
    RUBRIC = """你是严格的代码证据质量评审员。对比两个 AI 助手对同一代码问题的回答（基线 vs 候选），
只针对维度「{dim}」打 0..1 分（保留两位小数），并给一句依据。评分锚点：
  0.0-0.3 完全没做到或误导；0.3-0.6 部分/模糊；0.6-0.85 基本做到；0.85-1.0 精确且带可核对位置。
引用必须写「分支 + 相对路径:行号」才可信。只输出 JSON：{"score": 0.0, "rationale": "…"}
保守要求：证据缺失或无法比较时给低分并说明，不要凭感觉给中间分。"""

    def score_side(self, dim, reply, question):
        system = _safe_format(self.RUBRIC, dim=dim)
        user = _truncate("用户问题：{q}\n\n待评回答：\n{reply}".format(
            q=_truncate(question, 2000), reply=reply or "（无回答）"))
        raw = self.chat(system, user)
        parsed = _extract_json(raw)
        score = float(parsed.get("score", 0))
        score = max(0.0, min(1.0, score))
        return {"score": round(score, 4), "rationale": str(parsed.get("rationale", ""))[:400]}

    def judge_question(self, dims, baseline_reply, candidate_reply, question):
        """对两侧各维度独立评分。返回 {"baseline_dims":…, "candidate_dims":…}。"""
        out = {}
        for side, reply in (("baseline_dims", baseline_reply), ("candidate_dims", candidate_reply)):
            dims_out = {}
            for dim in dims:
                dims_out[dim] = self.score_side(dim, reply, question)
            out[side] = dims_out
        return out


def judge_mode(cfg):
    return (cfg.get("judge") or {}).get("mode", "client")



def _citation_ok(reply_text):
    """引用规范（硬指标）：回答里必须出现 路径:行号 形式的引用（确定性，不信任判官）。"""
    return bool(re.search(r"[\w./\-]+\.(py|js|ts|jsx|tsx|vue|mjs|md):\d{1,5}", reply_text or ""))



# ---------- 判官配置热切换（改文件即生效：evo_cli 每次调用都重新读取） ----------
def cfg_path(repo_root=None):
    import os
    root = repo_root or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(root, "evolution", "evolution_config.json")


DEFAULT_JUDGE_CFG = {"mode": "client", "api_url": "", "api_model": "", "api_key": ""}


def load_judge_cfg(repo_root=None):
    """容忍缺失：evolution_config.json 不存在时返回出厂默认（运维台/测试环境友好）。"""
    import os
    p = cfg_path(repo_root)
    if not os.path.isfile(p):
        return dict(DEFAULT_JUDGE_CFG)
    with open(p, encoding="utf-8-sig") as f:
        cfg = json.load(f)
    jc = cfg.get("judge") or {}
    return {"mode": jc.get("mode", "client"),
            "api_url": jc.get("api_url", ""),
            "api_model": jc.get("api_model", ""),
            "api_key_set": bool(jc.get("api_key"))}


def update_judge_cfg(repo_root=None, api_model=None, api_url=None, api_key=None, mode=None):
    """原子更新判官配置：写临时文件 + os.replace；旧配置备份为 .bak。
    生效语义：下一次 new-run / step 进程启动时读取——不影响正在运行的轮次。"""
    import os
    p = cfg_path(repo_root)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    if os.path.isfile(p):
        with open(p, encoding="utf-8-sig") as f:
            cfg = json.load(f)
    else:
        cfg = {}
    bak = p + ".bak"
    if os.path.isfile(p):
        import shutil
        shutil.copy2(p, bak)
    jc = cfg.setdefault("judge", {})
    if mode is not None:
        if mode not in ("client", "api"):
            raise ValueError("mode 只能是 client 或 api")
        jc["mode"] = mode
    if api_url is not None:
        jc["api_url"] = api_url
    if api_model is not None:
        jc["api_model"] = api_model
    if api_key:
        jc["api_key"] = api_key
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)
    return {"mode": jc.get("mode", "client"), "api_url": jc.get("api_url", ""),
            "api_model": jc.get("api_model", ""), "api_key_set": bool(jc.get("api_key"))}
