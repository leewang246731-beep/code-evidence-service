#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""自进化运维台（零依赖 Web 控制台：无 CDN/无外部字体，全部内网可用）。

用法：python evolution/evo_cli.py console --port 15177
浏览器打开 http://127.0.0.1:<port>/ —— 素材池 / 任务列表 / run 详情 / 待办任务包 /
判官模型热切换 / 逐题评分图表 / 根因簇分布 / 轮次增益趋势。仅绑定回环；POST 拒绝浏览器页面发起。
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
from lib.judge import load_judge_cfg, update_judge_cfg  # noqa: E402
from lib.orchestrator import load_state, pending_tasks, step  # noqa: E402

HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>证据服务自进化运维台</title>
<style>
 :root{--bg:#f5f6f8;--card:#fff;--ink:#1c2330;--dim:#5b6472;--line:#e4e8ef;
       --blue:#2f6fed;--green:#1a7f37;--red:#b02a2a;--amber:#8a6d00}
 body{font-family:"Microsoft YaHei UI",system-ui;margin:0;background:var(--bg);color:var(--ink)}
 header{background:#1f2a44;color:#fff;padding:14px 28px;font-size:18px;display:flex;justify-content:space-between;align-items:center}
 header .sub{font-size:12px;opacity:.7}
 main{padding:20px 28px;max-width:1280px;margin:0 auto}
 .card{background:var(--card);border-radius:10px;padding:16px 20px;margin:14px 0;box-shadow:0 1px 4px rgba(0,0,0,.08)}
 .kpi{display:flex;gap:18px;flex-wrap:wrap}
 .kpi div{background:#eef1f7;border-radius:8px;padding:10px 18px;font-size:14px}
 .kpi b{font-size:22px;display:block}
 .kpi .ok b{color:var(--green)}.kpi .warn b{color:var(--amber)}
 table{width:100%;border-collapse:collapse;font-size:13.5px}
 th,td{padding:8px 10px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
 th{background:#f0f3f9}
 .badge{padding:2px 8px;border-radius:10px;font-size:12px;white-space:nowrap}
 .ok{background:#e2f5e8;color:var(--green)}.warn{background:#fff3d6;color:var(--amber)}
 .bad{background:#fde8e8;color:var(--red)}.mut{background:#eceff3;color:#555}
 button{border:0;border-radius:8px;padding:8px 16px;background:var(--blue);color:#fff;cursor:pointer;margin-right:8px}
 button.gray{background:#8a94a6}
 input{padding:7px 10px;border:1px solid #cfd6e0;border-radius:8px;width:300px}
 pre{background:#0f1526;color:#cfe3ff;padding:12px;border-radius:8px;overflow:auto;font-size:12px;max-height:420px}
 h3{margin:18px 0 8px}
 .mono{font-family:Consolas,monospace;font-size:12.5px}
 .bar-wrap{background:#eef1f7;border-radius:6px;height:16px;position:relative;margin:4px 0}
 .bar{height:16px;border-radius:6px;min-width:2px}
 .bar.base{background:#8a94a6}.bar.cand{background:var(--blue)}
 .bar-label{font-size:12px;color:var(--dim);margin:8px 0 2px}
 .chart-row{display:flex;align-items:center;gap:10px;margin:6px 0}
 .chart-row .name{width:190px;font-size:12.5px;flex:none}
 .chart-row .val{width:56px;font-size:12.5px;text-align:right;color:var(--dim);flex:none}
 .two{display:flex;gap:14px;flex-wrap:wrap}.two>div{flex:1;min-width:420px}
 .judge-row{display:flex;gap:10px;align-items:center;margin:8px 0;flex-wrap:wrap}
 .judge-row label{width:120px;font-size:13px;color:var(--dim)}
</style></head><body>
<header><div>证据服务 · 自进化运维台</div>
 <div class="sub">客户端无关：ZCode / Claude Code / DeepSeek Harness / Codex / 纯 HTTP</div></header>
<main>
 <div class="card"><h3 style="margin-top:0">总览</h3>
  <div class="kpi" id="kpis">加载中…</div>
  <div style="margin-top:12px">
   <button onclick="reconcile()">强制对账</button>
   <button onclick="newRun()">发起自进化</button>
   <button class="gray" onclick="location.reload()">刷新</button>
   <span id="msg" style="margin-left:10px;color:var(--dim)"></span>
  </div>
 </div>

 <div class="card" id="judgeCard"><h3 style="margin-top:0">判官模型（热切换：保存即写入配置，下一次 step 生效，无需重启任何服务）</h3>
  <div class="judge-row"><label>模式</label><span id="jMode" class="mono"></span>
   <span class="badge mut" style="margin-left:14px">client=客户端默认模型 | api=服务端直连</span></div>
  <div class="judge-row"><label>API 地址</label><input id="jUrl" class="mono" placeholder="http://127.0.0.1:11434/v1"></div>
  <div class="judge-row"><label>模型名</label><input id="jModel" class="mono" placeholder="bge-m3 / qwen2.5:7b / embedding-3"></div>
  <div class="judge-row"><label>API Key</label><input id="jKey" type="password" placeholder="留空 = 不修改已存密钥"></div>
  <div style="margin-top:10px"><button onclick="saveJudge()">保存判官配置</button>
   <span id="jMsg" style="color:var(--dim);font-size:13px"></span></div>
  <div style="font-size:12px;color:var(--dim);margin-top:6px">切换只影响之后的判官调用；正在评测的轮次按其启动时快照继续。密钥保存在本机配置文件，仅回环可访问。</div>
 </div>

 <div class="card"><h3 style="margin-top:0">任务列表（自进化 runs）</h3>
  <table id="runs"><thead><tr><th>Run ID</th><th>状态</th><th>轮次 已用/预算</th>
   <th>判官来源</th><th>停止原因</th><th>累计转正</th><th>操作</th></tr></thead><tbody></tbody></table>
 </div>

 <div class="card" id="detail" style="display:none">
  <h3 style="margin-top:0">Run 详情 <span id="runId" class="mono"></span></h3>
  <div class="kpi" id="runKpis"></div>
  <h3>轮次增益趋势（平均 Δ = 候选 − 基线，>0 为提升）</h3>
  <div id="roundChart"></div>
  <h3>根因簇分布（按类别）</h3>
  <div id="rcChart"></div>
  <h3>最新轮逐题评分（基线 vs 候选）</h3>
  <div id="qChart"></div>
  <h3>待办任务包（交给客户端 AI / 判官执行）</h3><pre id="pending">—</pre>
  <button onclick="stepNow()">推进一步 (step)</button>
 </div>
</main>
<script>
const esc = s => String(s==null?'':s).replace(/[&<>"']/g, c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function api(p, opt){ const r = await fetch(p, opt); return r.json(); }
function badge(cls, txt){ return '<span class="badge '+cls+'">'+esc(txt)+'</span>'; }
function barRow(name, val, max, cls){
  const w = max>0 ? Math.max(2, Math.round(val/max*100)) : 0;
  return '<div class="chart-row"><div class="name">'+esc(name)+'</div>'
   + '<div class="bar-wrap"><div class="bar '+cls+'" style="width:'+w+'%"></div></div>'
   + '<div class="val">'+val+'</div></div>';
}
async function load(){
  const o = await api('/api/overview');
  const k = document.getElementById('kpis');
  k.innerHTML =
    '<div class="'+(o.pool.ready?'ok':'warn')+'"><b>'+o.pool.count+'</b>已同意素材（门槛 '+o.pool.need+'）</div>'
   +'<div><b>'+(o.baseline?('v'+o.baseline.version):'v0')+'</b>当前基线</div>'
   +'<div><b>'+o.runs.length+'</b>自进化任务</div>'
   +'<div><b>'+esc(o.judge.mode)+'</b>判官模式</div>'
   +'<div class="mono" style="align-self:center">'+esc(o.judge.api_model||'—')+'</div>';
  const tb = document.querySelector('#runs tbody'); tb.innerHTML='';
  for (const r of o.runs){
    const tr = document.createElement('tr');
    tr.innerHTML = '<td class="mono">'+esc(r.run_id)+'</td>'
      + '<td>'+badge(r.status==='completed'?'ok':r.status==='running'?'warn':'mut', r.status)+'</td>'
      + '<td>'+r.rounds_used+' / '+r.max_rounds+'</td>'
      + '<td class="mono">'+esc(r.judge_source||'—')+'</td>'
      + '<td>'+esc(r.stop_reason||'—')+'</td><td>'+(r.adopted||0)+'</td>'
      + '<td><a href="#" onclick="showRun(\\''+esc(r.run_id)+'\\');return false">详情 / 图表 / 待办</a></td>';
    tb.appendChild(tr);
  }
  document.getElementById('jMode').textContent = o.judge.mode;
  document.getElementById('jUrl').value = o.judge.api_url||'';
  document.getElementById('jModel').value = o.judge.api_model||'';
}
async function showRun(id){
  document.getElementById('detail').style.display='block';
  document.getElementById('runId').textContent = id;
  const d = await api('/api/run/'+id);
  const st = d.state||{};
  const s = d.stats||{};
  document.getElementById('runKpis').innerHTML =
    '<div><b>'+esc(st.phase||'—')+'</b>阶段</div>'
   +'<div><b>'+esc(String(st.round_no||0))+'</b>轮次</div>'
   +'<div><b>'+esc(String(st.adopted||0))+'</b>累计转正</div>'
   +'<div><b>'+esc(String((st.last_gate&&st.last_gate.stats&&st.last_gate.stats.evaluated)||0))+'</b>上轮已评题</div>'
   +'<div><b>'+(st.last_gate&&st.last_gate.passed!==undefined?esc(String(st.last_gate.passed)):'—')+'</b>上轮门禁</div>';
  const rc = document.getElementById('roundChart'); rc.innerHTML='';
  const rounds = (s.rounds||[]);
  const maxAbs = Math.max(0.001, ...rounds.map(r=>Math.abs(r.avg_delta||0)));
  if (!rounds.length) rc.innerHTML = '<div style="font-size:13px;color:var(--dim)">暂无轮次数据</div>';
  for (const r of rounds){
    const dv = r.avg_delta||0;
    const w = Math.round(Math.abs(dv)/maxAbs*100);
    rc.insertAdjacentHTML('beforeend',
      '<div class="chart-row"><div class="name">第 '+r.round+' 轮（'+r.cases+' 题）</div>'
      +'<div class="bar-wrap"><div class="bar '+(dv>0?'cand':(dv<0?'base':''))+'" style="width:'+w+'%"></div></div>'
      +'<div class="val">'+(dv>0?'+':'')+dv+'</div></div>');
  }
  const rcC = document.getElementById('rcChart'); rcC.innerHTML='';
  const cats = Object.entries(s.rc_categories||{});
  if (!cats.length) rcC.innerHTML = '<div style="font-size:13px;color:var(--dim)">暂无根因簇</div>';
  const catMax = Math.max(1, ...cats.map(c=>c[1]));
  for (const [name, n] of cats) rcC.insertAdjacentHTML('beforeend', barRow(name, n, catMax, 'cand'));
  const qc = document.getElementById('qChart'); qc.innerHTML='';
  const qcases = (s.qcases||[]);
  if (!qcases.length) qc.innerHTML = '<div style="font-size:13px;color:var(--dim)">最新轮暂无逐题数据</div>';
  const qmax = Math.max(0.001, ...qcases.flatMap(c=>[c.baseline_score||0, c.candidate_score||0]));
  for (const c of qcases){
    const cls = c.verdict==='improved'?'ok':(c.verdict==='regressed'?'bad':'mut');
    qc.insertAdjacentHTML('beforeend',
      '<div class="bar-label">'+esc(c.sample_id)+' — '+badge(cls, c.verdict)
      +' 基线 '+(c.baseline_score==null?'—':c.baseline_score)+' / 候选 '+(c.candidate_score==null?'—':c.candidate_score)+'</div>'
      + barRow('基线', (c.baseline_score||0), qmax, 'base')
      + barRow('候选', (c.candidate_score||0), qmax, 'cand'));
  }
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
async function saveJudge(){
  const body = {api_model: document.getElementById('jModel').value,
                api_url: document.getElementById('jUrl').value};
  const key = document.getElementById('jKey').value;
  if (key) body.api_key = key;
  const r = await api('/api/judge-config',{method:'POST',
    headers:{'content-type':'application/json'}, body: JSON.stringify(body)});
  document.getElementById('jMsg').textContent = r.ok ? '已保存（下一次 step 生效）' : ('失败: '+(r.error||''));
  load();
}
load(); setInterval(load, 8000);
</script></body></html>
"""


def _run_stats(db, cfg, storage_root):
    """聚合所有 run 的轮次趋势 / 逐题评分 / 判官来源 / 根因簇分布，供前端图表使用。"""
    runs_root = os.path.join(storage_root, "runs")
    out, qcases = [], []
    verdicts = {"improved": 0, "regressed": 0, "unchanged": 0, "invalid": 0, "not_evaluated": 0}
    if os.path.isdir(runs_root):
        for rid in sorted(os.listdir(runs_root)):
            r = db.get_run(rid)
            if not r:
                continue
            rd = layout.run_dir(storage_root, rid)
            st = load_state(rd) if os.path.isfile(os.path.join(rd, "state.json")) else {}
            rounds = []
            used = int(r.get("rounds_used") or 0)
            for rnd in range(1, used + 1):
                cases = db.cases_for_round(rid, rnd)
                deltas = [c["candidate_score"] - c["baseline_score"] for c in cases
                          if c["baseline_score"] is not None and c["candidate_score"] is not None]
                rounds.append({"round": rnd, "cases": len(cases),
                               "avg_delta": round(sum(deltas) / len(deltas), 4) if deltas else None,
                               "improved": sum(1 for c in cases if c["verdict"] == "improved"),
                               "regressed": sum(1 for c in cases if c["verdict"] == "regressed")})
                for c in cases:
                    if c["verdict"] in verdicts:
                        verdicts[c["verdict"]] += 1
                    if rnd == used:
                        qcases.append({"sample_id": c["sample_id"], "verdict": c["verdict"],
                                       "baseline_score": c["baseline_score"],
                                       "candidate_score": c["candidate_score"]})
            out.append({"run_id": rid, "status": r["status"], "rounds_used": used,
                        "max_rounds": r.get("max_rounds"), "stop_reason": r.get("stop_reason"),
                        "judge_source": st.get("judge_source"), "adopted": st.get("adopted", 0),
                        "phase": st.get("phase"), "rounds": rounds})
    rc_categories = {}
    if hasattr(db, "all_rootcauses"):
        rc_categories = db.all_rootcauses()
    return {"runs": out, "qcases": qcases, "verdicts": verdicts, "rc_categories": rc_categories}


def make_handler(cfg, db, storage_root, repo_root=None):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, body, ctype="application/json"):
            data = body.encode("utf-8") if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("content-type", ctype + "; charset=utf-8"
                             if ("json" in ctype or "html" in ctype) else ctype)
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
                                r["judge_source"] = st.get("judge_source")
                                runs.append(r)
                    return self._send(200, json.dumps({
                        "pool": {"count": db.accepted_count(),
                                 "need": int((cfg.get("thresholds") or {}).get("min_samples", 20)),
                                 "ready": db.accepted_count() >= int((cfg.get("thresholds") or {}).get("min_samples", 20))},
                        "baseline": db.latest_baseline(), "runs": runs,
                        "judge": load_judge_cfg(repo_root),
                        "enabled": cfg.get("enabled")}, ensure_ascii=False))
                if path == "/api/stats":
                    return self._send(200, json.dumps(_run_stats(db, cfg, storage_root), ensure_ascii=False))
                if path == "/api/judge-config":
                    return self._send(200, json.dumps(load_judge_cfg(
                        os.path.dirname(os.path.dirname(HERE))), ensure_ascii=False))
                if path.startswith("/api/run/"):
                    rid = path.split("/")[-1]
                    rd = layout.run_dir(storage_root, rid)
                    st = load_state(rd) if os.path.isfile(os.path.join(rd, "state.json")) else {}
                    return self._send(200, json.dumps({
                        "state": st, "run": db.get_run(rid),
                        "stats": _run_stats(db, cfg, storage_root),
                        "cases": db.cases_for_round(rid, st.get("round_no", 0))}, ensure_ascii=False))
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
                n = int(self.headers.get("content-length") or 0)
                body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
                if path == "/api/reconcile":
                    return self._send(200, json.dumps(rec.reconcile(storage_root, db, cfg), ensure_ascii=False))
                if path == "/api/new-run":
                    from lib.orchestrator import new_run
                    return self._send(200, json.dumps(new_run(db, cfg, storage_root), ensure_ascii=False))
                if path == "/api/judge-config":
                    out = update_judge_cfg(repo_root,
                                           api_model=body.get("api_model"),
                                           api_url=body.get("api_url"),
                                           api_key=body.get("api_key"),
                                           mode=body.get("mode"))
                    return self._send(200, json.dumps({"ok": True, **out}, ensure_ascii=False))
                if path.startswith("/api/step/"):
                    rid = path.split("/")[-1]
                    return self._send(200, json.dumps(step(db, cfg, storage_root, rid), ensure_ascii=False))
                self._send(404, json.dumps({"error": "not found"}))
            except Exception as e:  # noqa: BLE001
                self._send(500, json.dumps({"error": str(e)}))

        def log_message(self, *a):  # 安静模式
            pass

    return Handler


def serve(cfg, port, db=None, repo_root=None):
    db = db or EvoDB.connect_or_die(cfg["mysql"])
    storage_root = cfg["storage_root"]
    os.makedirs(storage_root, exist_ok=True)
    httpd = ThreadingHTTPServer(("127.0.0.1", int(port)), make_handler(cfg, db, storage_root, repo_root))
    print("[console] 自进化运维台 http://127.0.0.1:%s/ （Ctrl+C 退出）" % port, flush=True)
    httpd.serve_forever()
