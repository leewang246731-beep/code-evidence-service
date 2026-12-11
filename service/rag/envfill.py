# -*- coding: utf-8 -*-
"""配置里的 ${VAR} 展开 + secrets.env 加载（环境变量注入）。

配置文件（rag_config.json）里不再写明文的 key、口令，改成占位符：
  "${GITNEXUS_EMBEDDING_API_KEY}"            取环境变量；没有设置 → 启动失败并列出缺哪几个
  "${GITNEXUS_EMBEDDING_MODEL:-embedding-3}"  取环境变量；没有设置用默认值

环境变量从哪来：**真正的环境变量优先**；没设置的，从 secrets.env 补（KEY=VALUE 每行一条）。
和 9999 守护进程共用同一份 secrets.env（D:\\gitnexus-daemon\\secrets.env），换 key 只改那一个文件。
"""
import os
import re

PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
from_file = {}  # 哪些变量的当前值是 secrets.env 补进来的（变量名 → 值；给 /rag/health 报告来源用）


def _is_set(v):
    return v is not None and v != ""


def expand_string(s, env, missing):
    def repl(m):
        name, default = m.group(1), m.group(2)
        if _is_set(env.get(name)):
            return env[name]
        if default is not None:
            return default
        missing.add(name)
        return ""
    return PATTERN.sub(repl, str(s))


def _walk(value, env, missing):
    if isinstance(value, str):
        return expand_string(value, env, missing)
    if isinstance(value, list):
        return [_walk(v, env, missing) for v in value]
    if isinstance(value, dict):
        return {k: _walk(v, env, missing) for k, v in value.items()}
    return value  # 数字 / 布尔 / None 原样


def expand_config(value, env=None):
    """递归展开配置对象里的所有字符串（返回新对象）。有占位符取不到值 → ValueError，列出全部缺失的变量名。"""
    env = os.environ if env is None else env
    missing = set()
    out = _walk(value, env, missing)
    if missing:
        raise ValueError("环境变量未设置：%s（请设置环境变量，或写进 secrets.env）" % ", ".join(sorted(missing)))
    return out


def parse_secrets(text):
    """解析 secrets.env：每行 KEY=VALUE；# 开头是注释；值两边的成对引号会去掉；允许 CRLF。"""
    out = {}
    text = text.lstrip("\ufeff")
    for idx, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        eq = line.find("=")
        if eq <= 0:
            raise ValueError("secrets.env 第 %d 行不是 KEY=VALUE" % idx)
        key = line[:eq].strip()
        if not KEY_RE.match(key):
            raise ValueError("secrets.env 第 %d 行的变量名不合法：%s" % (idx, key))
        val = line[eq + 1:].strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        out[key] = val
    return out


def load_secrets_file(path, env=None):
    """读 secrets.env，把**还没设置**的环境变量补进 env。返回从文件补进来的变量名列表。
    默认位置的文件不存在不算错（可以完全用真正的环境变量）；但 GITNEXUS_SECRETS_FILE 明确指了一个读不到的文件 → ValueError，
    否则只会报一串「环境变量未设置」，看不出是路径配错了。文件在但格式不对 → ValueError。"""
    env = os.environ if env is None else env
    explicit = _is_set(os.environ.get("GITNEXUS_SECRETS_FILE"))
    if not path or not os.path.isfile(path):
        if explicit:
            raise ValueError("GITNEXUS_SECRETS_FILE 指向的文件不存在：%s" % (path,))
        return []
    try:
        with open(path, encoding="utf-8-sig") as f:
            text = f.read()
    except OSError as e:
        raise ValueError("读取 secrets 文件失败 %s：%s" % (path, e)) from None
    entries = parse_secrets(text)
    from_file.clear()  # 来源以上这一次读到的文件为准
    loaded = []
    for k, v in entries.items():
        if _is_set(env.get(k)):
            if env[k] == v:  # 真正的环境变量优先；值和文件里一样就仍按「文件」报告来源
                from_file[k] = v
            continue
        env[k] = v
        from_file[k] = v
        loaded.append(k)
    return loaded


def sources_of(keys, env=None):
    """每个变量的来源（只给名字，不带值）：env = 真正的环境变量；file = secrets.env；missing = 都没有。
    「file」指当前值就是 secrets.env 补进来的那个值；之后又被真正的环境变量改过，就算 env。"""
    env = os.environ if env is None else env
    return {k: ("missing" if not _is_set(env.get(k)) else "file" if from_file.get(k) == env[k] else "env") for k in keys}


def secrets_path_for(config_path):
    """secrets.env 的位置：环境变量 GITNEXUS_SECRETS_FILE 优先，否则用和守护进程同一份（上一级目录）。"""
    custom = os.environ.get("GITNEXUS_SECRETS_FILE")
    if _is_set(custom):
        return os.path.abspath(custom)
    return os.path.join(os.path.dirname(os.path.abspath(config_path)), os.pardir, "secrets.env")
