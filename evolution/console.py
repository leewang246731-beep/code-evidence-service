#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""自进化运维台（零依赖 Web 控制台，只读为主 + 少量动作）。

用法：python evolution/evo_cli.py console --port 15177
浏览器打开 http://127.0.0.1:<port>/ —— 素材池 / 任务列表 / run 详情 / 待办任务包。
仅绑定回环；POST 动作仅限本机。
"""
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "lib"))

from lib import config as cfgmod  # noqa: E402
from lib import layout  # noqa: E402
from lib import reconciler as rec  # noqa: E402
from lib.db import EvoDB  # noqa: E402
from lib.orchestrator import load_state, pending_tasks, step  # noqa: E402

HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>证据服务自进化运维台</title>
<style>
 body{font-family:"Microsoft YaHei UI",system-ui;margin:0;background:#f5f6f8;color:#1c2330}
 header{background:#1f2a44;color:#fff;padding:14px 28px;font-size:18px}
 main{padding:20px 28px;max-width:1200px;margin:0 auto}
 .card{background:#fff;border-radius:10px;padding:16px 20px;margin:14px 0;box-shadow:0 1px 4px rgba(0,0,0,.08)}
 .kpi{display:flex;gap:18px;flex-wrap:wrap}
 .kpi div{background:#eef1f7;border-radius:8px;padding:10px 18px;font-size:15px}
 .kpi b{font-size:22px;display:block}
 table{width:100%;border-collapse:collapse;font-size:13.5px;background:#fff}
 th,td{padding:8px 10px;border-bottom:1px solid #e4e8ef;text-align:left;vertical-align:top}
 th{background:#f0f3f9}
 .badge{padding:2px 8px;border-radius:10px;font-size:12px}
 .ok{background:#e2f5e8;color:#1a7f37}.warn{background:#fff3d6;color:#8a6d00}
 .bad{background:#fde8e8;color:#b02a2a}.mut{background:#eceff3;color:#555}
 button{border:0;border-radius:8px;padding:8px 16px;background:#2f6fed;color:#fff;cursor:pointer;margin-right:8px}
 button.gray{background:#8a94a6}
 input{padding:7px 10px;border:1px solid #cfd6e0;border-radius:8px;width:340px}
 pre{background:#0f1526;color:#cfe3ff;padding:12px;border-radius:8px;overflow:auto;font-size:12px;max-height:420px}
 h3{margin:18px 0 8px}
 .mono{font-family:Consolas,monospace;font-size:12.5px}
</style></head><body>
<header>证据服务 · 自进化运维台 <span style="font-size:12px;opacity:.7;margin-left:14px">客户端无关（ZCode / Claude Code / DeepSeek Harness / Codex / 纯 HTTP）</span></header>
<main>
 <div class="card"><h3 style="margin-top:0">总览</h3>
  <div class="kpi" id="kpis">加载中…</div>
  <div style="margin-top:12px">
   <button onclick="reconcile()">强制对账</button>
   <button onclick="newRun()">发起自进化</button>
   <button class="gray" onclick="location.reload()">刷新</button>
   <span id="msg" style="margin-left:10px"></span>
  </div>
 </div>
 <div class="card"><h3 style="margin-top:0">任务列表（自进化 runs）</h3>
  <table id="runs"><thead><tr><th>Run ID</th><th>状态</th><th>轮次 已用/预算</th><th>停止原因</th><th>累计转正</th><th>操作</th></tr></thead><tbody></tbody></table>
 </div>
 <div class="card" id="detail" style="display:none"><h3 style="margin-top:0">Run 详情 <span id="runId" class="mono"></span></h3>
  <pre id="runDetail">—</pre>
  <h3>待办任务包（交给客户端 AI / 判官执行）</h3><pre id="pending">—</pre>
  <button onclick="stepNow()">推进一步 (step)</button>
 </div>
</main>
<script>
async function api(p, opt){ const r = await fetch(p, opt); return r.json(); }
async function load(){
  const o = await api('/api/overview');
  const k = document.getElementById('kpis');
  k.innerHTML = '<div><b>'+o.pool.count+'</b>已同意素材</div>'
    + '<div><b>'+(o.pool.ready?'就绪':'未就绪')+'</b>发起门槛 '+o.pool.need+'</div>'
    + '<div><b>'+(o.baseline?('v'+o.baseline.version):'v0')+'</b>当前基线</div>'
    + '<div><b>'+o.runs.length+'</b>自进化任务</div>'
    + '<div><b>'+(o.last_discard?('有':'无'))+'</b>近期废弃</div>';
  const tb = document.querySelector('#runs tbody'); tb.innerHTML='';
  for (const r of o.runs){
    const tr = document.createElement('tr');
    tr.innerHTML = '<td class="mono">'+r.run_id+'</td>'
      + '<td><span class="badge '+(r.status==='completed'?'ok':r.status==='running'?'warn':'mut')+'">'+r.status+'</span></td>'
      + '<td>'+r.rounds_used+' / '+r.max_rounds+'</td>'
      + '<td>'+(r.stop_reason||'—')+'</td><td>'+(r.adopted||0)+'</td>'
      + '<td><a href="#" onclick="showRun(\\''+r.run_id+'\\');return false">详情 / 待办</a></td>';
    tb.appendChild(tr);
  }
}
async function showRun(id){
  document.getElementById('detail').style.display='block';
  document.getElementById('runId').textContent = id;
  const st = await api('/api/run/'+id);
  document.getElementById('runDetail').textContent = JSON.stringify(st, null, 2);
  const p = await api('/api/pending/'+id);
  document.getElementById('pending').textContent =
    p.pending.length ? JSON.stringify(p.pending, null, 2) : '（无待办任务包）';
  document.getElementById('detail').scrollIntoView({behavior:'smooth'});
}
async function reconcile(){ const r = await api('/api/reconcile',{method:'POST'});
  document.getElementById('msg').textContent='对账完成：'+JSON.stringify(r); load(); }
async function newRun(){ const r = await api('/api/new-run',{method:'POST'});
  document.getElementById('msg').textContent=JSON.stringify(r); load(); if(r.ok) showRun(r.run_id); }
async function stepNow(){ const id=document.getElementById('runId').textContent;
  const r = await api('/api/step/'+id,{method:'POST'});
  document.getElementById('msg').textContent='step: '+r.action; showRun(id); }
load(); setInterval(load, 8000);
</script></body></html>
"""


def _adopted_map(db):
    """从 state.json 汇总每个 run 的累计转正数（账本没有的字段，读运行目录）。"""
    out = {}
    root = None
    return out


def make_handler(cfg, db, storage_root):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, body, ctype="application/json"):
            data = body.encode("utf-8") if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("content-type", ctype + "; charset=utf-8" if "json" in ctype or "html" in ctype else ctype)
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _guard(self):
            host = (self.headers.get("Host") or "").split(":")[0]
            if host not in ("127.0.0.1", "localhost", "::1"):
                self._send(403, json.dumps({"error": "仅限本机访问"}))
                return False
            return True

        def do_GET(self):
            if not self._guard():
                return
            path = urlparse(self.path).path
            try:
                if path == "/":
                    return self._send(200, HTML, "text/html")
                if path == "/api/overview":
                    runs = []
                    runs_root = os.path.join(storage_root, "runs")
                    if os.path.isdir(runs_root):
                        for rid in sorted(os.listdir(runs_root)):
                            r = db.get_run(rid)
                            if r:
                                rd = layout.run_dir(storage_root, rid)
                                st = load_state(rd) if os.path.isfile(os.path.join(rd, "state.json")) else {}
                                r["adopted"] = st.get("adopted", 0)
                                r["phase"] = st.get("phase")
                                runs.append(r)
                    last_discards = db.discards[-5:] if hasattr(db, "discards") else []
                    return self._send(200, json.dumps({
                        "pool": {"count": db.accepted_count(),
                                 "need": int((cfg.get("thresholds") or {}).get("min_samples", 20)),
                                 "ready": db.accepted_count() >= int((cfg.get("thresholds") or {}).get("min_samples", 20))},
                        "baseline": db.latest_baseline(), "runs": runs,
                        "enabled": cfg.get("enabled")}, ensure_ascii=False))
                if path.startswith("/api/run/"):
                    rid = path.split("/")[-1]
                    rd = layout.run_dir(storage_root, rid)
                    st = load_state(rd) if os.path.isfile(os.path.join(rd, "state.json")) else {}
                    return self._send(200, json.dumps({"state": st, "run": db.get_run(rid),
                                                       "cases": db.cases_for_round(rid, st.get("round_no", 0))},
                                                      ensure_ascii=False))
                if path.startswith("/api/pending/"):
                    rid = path.split("/")[-1]
                    rd = layout.run_dir(storage_root, rid)
                    return self._send(200, json.dumps({"pending": pending_tasks(rd)}, ensure_ascii=False))
                self._send(404, json.dumps({"error": "not found"}))
            except Exception as e:  # noqa: BLE001 —— 运维台绝不炸进程
                self._send(500, json.dumps({"error": str(e)}))

        def do_POST(self):
            if not self._guard():
                return
            # 与主服务同级防护：拒绝浏览器页面发起的状态变更（防网页盲打）
            origin = self.headers.get("Origin") or ""
            sec_site = self.headers.get("Sec-Fetch-Site") or ""
            if origin or sec_site:
                self._send(403, json.dumps({"error": "写接口拒绝浏览器页面发起的请求"}))
                return
            path = urlparse(self.path).path
            try:
                if path == "/api/reconcile":
                    return self._send(200, json.dumps(rec.reconcile(storage_root, db, cfg), ensure_ascii=False))
                if path == "/api/new-run":
                    from lib.orchestrator import new_run
                    return self._send(200, json.dumps(new_run(db, cfg, storage_root), ensure_ascii=False))
                if path.startswith("/api/step/"):
                    rid = path.split("/")[-1]
                    return self._send(200, json.dumps(step(db, cfg, storage_root, rid), ensure_ascii=False))
                self._send(404, json.dumps({"error": "not found"}))
            except Exception as e:  # noqa: BLE001
                self._send(500, json.dumps({"error": str(e)}))

        def log_message(self, *a):  # 安静模式
            pass

    return Handler


def serve(cfg, port, db=None):
    db = db or EvoDB.connect_or_die(cfg["mysql"])
    storage_root = cfg["storage_root"]
    os.makedirs(storage_root, exist_ok=True)
    httpd = ThreadingHTTPServer(("127.0.0.1", int(port)), make_handler(cfg, db, storage_root))
    print("[console] 自进化运维台 http://127.0.0.1:%s/ （Ctrl+C 退出）" % port, flush=True)
    httpd.serve_forever()
