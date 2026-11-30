#!/usr/bin/env python3
"""VoiceNote 本地 GUI — 零依赖（仅 Python 标准库）。

浏览 ~/VoiceNotes/transcripts/ 下的转写库：
- 左侧：录音列表（标题 / 日期 / 时长 / 说话人确认状态）
- 右侧：转写全文（按说话人着色）+ 发言密度条
- 每条 utterance 带 <audio> 播放按钮（有对应音频片段时可播放）
- speakers/<姓名>/ 片段与 all.wav 直接播放
- insights/<id>/ 的 summary / my_points / coaching / review 侧栏查看

用法：python3 gui_server.py [端口]    默认 8778
"""
import html
import json
import mimetypes
import re
import socketserver
import sys
import time
import webbrowser
from http.server import BaseHTTPRequestHandler
from pathlib import Path

def _load_dirs():
    """从 ~/.voicenote/config.json 读取输出目录（P2-6：尊重用户自定义 output_dir）。"""
    cfg_path = Path.home() / ".voicenote" / "config.json"
    out_dir = Path.home() / "VoiceNotes"
    if cfg_path.exists():
        try:
            cfg = json.loads(cfg_path.read_text())
            out_dir = Path(cfg.get("output_dir", out_dir)).expanduser()
        except Exception:
            pass
    return out_dir, out_dir.parent / "insights"


TRANSCRIPTS_DIR, INSIGHTS_DIR = _load_dirs()
PORT = 8778

PALETTE = ["#4f8ef7", "#f76e4f", "#4fbf7f", "#b04ff7", "#f7c34f", "#4fd7f7",
           "#f74f9e", "#8ef74f", "#a04ff7", "#f79e4f"]


def list_transcripts():
    """返回按创建时间倒序的转写记录元数据列表。"""
    items = []
    if not TRANSCRIPTS_DIR.exists():
        return items
    for d in sorted(TRANSCRIPTS_DIR.iterdir(), reverse=True):
        if not d.is_dir():
            continue
        tj = d / "transcript.json"
        if not tj.exists():
            continue
        try:
            meta = json.loads(tj.read_text())
        except Exception:
            continue
        speakers = meta.get("speakers", {})
        items.append({
            "id": d.name,
            "title": meta.get("title", d.name),
            "created": meta.get("created", ""),
            "duration": meta.get("duration", 0),
            "backend": meta.get("backend", ""),
            "language": meta.get("language", ""),
            "speakers": {
                k: {"name": v.get("name", k), "confirmed": bool(v.get("confirmed"))}
                for k, v in speakers.items()
            },
            "utterances": meta.get("utterances", []),
            "has_pronunciation": (d / "pronunciation.json").exists(),
            "insights": [p.name for p in [  # insights 文件是否已生成
                INSIGHTS_DIR / d.name / "summary.md",
                INSIGHTS_DIR / d.name / "my_points.md",
                INSIGHTS_DIR / d.name / "coaching.md",
                INSIGHTS_DIR / d.name / "review.md",
            ] if p.exists()],
        })
    return items


def speaker_color(spk):
    try:
        i = int(re.sub(r"\D", "", spk) or 0)
    except ValueError:
        i = 0
    return PALETTE[i % len(PALETTE)]


def fmt_dur(sec):
    m, s = divmod(int(sec or 0), 60)
    return f"{m:02d}:{s:02d}"


def audio_files(tid):
    """某录音下所有可播放的音频，映射为相对 URL。"""
    base = TRANSCRIPTS_DIR / tid
    out = {}
    spk_dir = base / "speakers"
    if spk_dir.exists():
        for person in sorted(spk_dir.iterdir()):
            if person.is_dir():
                for wav in sorted(person.glob("*.wav")):
                    out[str(wav.relative_to(base))] = wav
    return out


def render_index():
    data = list_transcripts()
    items_json = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    return ("""<!DOCTYPE html>
<html lang="zh"><head><meta charset="utf-8">
<title>VoiceNote</title>
<style>
:root {{ --bg:#12141c; --panel:#1a1d28; --panel2:#20242f; --fg:#dde1ea; --dim:#8a90a0; --line:#2a2e3c; --accent:#e94560; }}
* {{ box-sizing:border-box; margin:0; }}
body {{ font:14px/1.6 -apple-system,"PingFang SC",sans-serif; background:var(--bg); color:var(--fg); display:flex; height:100vh; }}
#side {{ width:330px; min-width:280px; background:var(--panel); border-right:1px solid var(--line); display:flex; flex-direction:column; }}
#side header {{ padding:16px 18px 10px; }}
#side h1 {{ font-size:18px; letter-spacing:.5px; }}
#side h1 span {{ color:var(--accent); }}
#cnt {{ color:var(--dim); font-size:12px; margin-top:2px; }}
#search {{ margin:6px 14px 10px; padding:7px 12px; border-radius:8px; border:1px solid var(--line); background:var(--panel2); color:var(--fg); width:calc(100%% - 28px); outline:none; }}
#list {{ overflow-y:auto; flex:1; padding:0 8px 12px; }}
.card {{ border:1px solid var(--line); border-radius:10px; padding:10px 12px; margin:6px 6px; cursor:pointer; background:var(--panel2); transition:.12s; }}
.card:hover {{ border-color:#3d4356; }}
.card.on {{ border-color:var(--accent); background:#2a1f2e; }}
.card .t {{ font-weight:600; font-size:13px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }}
.card .m {{ color:var(--dim); font-size:11.5px; margin-top:3px; display:flex; gap:8px; flex-wrap:wrap; }}
.badge {{ font-size:10.5px; padding:1px 7px; border-radius:99px; border:1px solid var(--line); }}
.badge.ok {{ color:#5fd08a; border-color:#2c5c40; }}
.badge.no {{ color:#f0b45a; border-color:#6b5426; }}
.badge.ins {{ color:#7aa8f7; border-color:#2c4a6c; }}
#main {{ flex:1; display:flex; flex-direction:column; min-width:0; }}
#main header {{ padding:14px 22px; border-bottom:1px solid var(--line); background:var(--panel); }}
#title {{ font-size:16px; font-weight:600; }}
#meta {{ color:var(--dim); font-size:12px; margin-top:3px; }}
#legend {{ margin-top:8px; display:flex; gap:14px; flex-wrap:wrap; }}
#legend .lg {{ font-size:12px; display:flex; align-items:center; gap:6px; }}
.dot {{ width:10px; height:10px; border-radius:99px; display:inline-block; }}
#content {{ flex:1; overflow-y:auto; padding:20px 26px 60px; }}
.u {{ display:flex; gap:12px; padding:9px 12px; border-radius:10px; margin:7px 0; background:var(--panel); border:1px solid transparent; }}
.u:hover {{ border-color:var(--line); }}
.u .who {{ min-width:86px; max-width:120px; font-weight:600; font-size:12.5px; text-align:right; padding-top:2px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }}
.u .txt {{ flex:1; }}
.u .ts {{ color:var(--dim); font-size:11px; }}
.u audio {{ display:none; width:230px; height:28px; }}
.u.playing audio {{ display:block; }}
.play {{ border:none; background:var(--panel2); color:var(--dim); width:26px; height:26px; border-radius:99px; cursor:pointer; font-size:12px; flex-shrink:0; margin-top:2px; }}
.play:hover {{ color:var(--fg); border:1px solid var(--line); }}
.bar {{ height:5px; background:var(--panel2); border-radius:3px; overflow:hidden; display:flex; margin:14px 0 4px; }}
.bar i {{ display:block; height:100%%; }}
#insights {{ padding:10px 14px; border-top:1px solid var(--line); background:var(--panel); display:none; }}
#insights a {{ color:#7aa8f7; text-decoration:none; font-size:12.5px; margin-right:14px; }}
#doc {{ position:fixed; inset:0; background:rgba(0,0,0,.6); display:none; z-index:9; }}
#doc .inner {{ background:var(--panel); margin:5vh auto; width:min(860px,90vw); max-height:88vh; border-radius:14px; border:1px solid var(--line); display:flex; flex-direction:column; }}
#doc .hd {{ padding:12px 18px; border-bottom:1px solid var(--line); display:flex; justify-content:space-between; }}
#doc .hd button {{ background:none; border:none; color:var(--dim); font-size:16px; cursor:pointer; }}
#doc pre {{ padding:18px 22px; overflow:auto; font:12.5px/1.7 ui-monospace,Menlo,monospace; white-space:pre-wrap; }}
#empty {{ color:var(--dim); text-align:center; margin-top:18vh; }}
</style></head><body>
<div id="side">
  <header><h1>🎙 Voice<span>Note</span></h1><div id="cnt"></div></header>
  <input id="search" placeholder="搜索标题 / 说话人 / 内容…">
  <div id="list"></div>
</div>
<div id="main">
  <header id="hd"><div id="title">选择左侧录音</div><div id="meta"></div><div id="legend"></div></header>
  <div id="content"><div id="empty">← 从左侧选择一条录音</div></div>
  <div id="insights"></div>
</div>
<div id="doc" onclick="if(event.target===this)this.style.display='none'">
  <div class="inner"><div class="hd"><b id="docT"></b><button onclick="document.getElementById('doc').style.display='none'">✕</button></div><pre id="docB"></pre></div>
</div>
<script>
const DATA = %s;
const esc = s => s.replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;");
const dur = s => {{const m=Math.floor((s||0)/60),x=Math.floor((s||0)%%60);return String(m).padStart(2,"0")+":"+String(x).padStart(2,"0");}};
let cur = null, curIdx = -1;

function render(filter="") {{
  const q = filter.trim().toLowerCase();
  const el = document.getElementById("list");
  el.innerHTML = "";
  const list = DATA.filter(d => !q ||
    d.title.toLowerCase().includes(q) ||
    d.id.toLowerCase().includes(q) ||
    Object.values(d.speakers).some(s=>s.name.toLowerCase().includes(q)) ||
    d.utterances.some(u=>(u.text||"").toLowerCase().includes(q)));
  document.getElementById("cnt").textContent = list.length + " / " + DATA.length + " 条录音";
  for (const d of list) {{
    const div = document.createElement("div");
    div.className = "card" + (cur && d.id===cur.id ? " on":"");
    div.onclick = () => select(d.id);
    const spk = Object.entries(d.speakers).map(([k,v])=>v.name).join("、");
    const badges = Object.entries(d.speakers).map(([k,v])=>
      `<span class="badge ${{v.confirmed?"ok":"no"}}">${{esc(v.name)}}${{v.confirmed?"":"?"}}</span>`).join(" ")
      + (d.has_pronunciation?` <span class="badge ins">发音</span>`:"")
      + (d.insights.length?` <span class="badge ins">insights×${{d.insights.length}}</span>`:"");
    div.innerHTML = `<div class="t">${{esc(d.title)}}</div>
      <div class="m"><span>${{d.created.slice(0,16).replace("T"," ")}}</span><span>${{dur(d.duration)}}</span></div>
      <div class="m">${{badges}}</div>`;
    el.appendChild(div);
  }}
}}

function select(id) {{
  cur = DATA.find(d=>d.id===id); if(!cur) return;
  curIdx = DATA.indexOf(cur);
  document.querySelectorAll(".card").forEach(c=>c.classList.remove("on"));
  const cards=[...document.querySelectorAll(".card")];
  const hit=cards.find(c=>c.textContent.includes(cur.title));
  if(hit) hit.classList.add("on");
  document.getElementById("title").textContent = cur.title;
  document.getElementById("meta").textContent =
    `${{cur.created.slice(0,19).replace("T"," ")}} · ${{dur(cur.duration)}} · ${{cur.backend}} · ${{cur.language}} · ${{cur.id}}`;
  const legend = document.getElementById("legend");
  legend.innerHTML = Object.entries(cur.speakers).map(([k,v])=>{
    const c = color(k); return `<span class="lg"><span class="dot" style="background:${{c}}"></span>${{esc(v.name)}}${{v.confirmed?"（已确认）":"（未确认）"}}</span>`;
  }).join("");
  const content = document.getElementById("content");
  if(!cur.utterances.length) {{ content.innerHTML = `<div id="empty">无转写内容</div>`; }}
  else {{
    // 密度条
    const total = cur.duration || 1;
    let bars = cur.utterances.map(u=>`<i style="width:${{(u.end-u.start)/total*100}}%%;margin-left:${{(u.start/(total))* (100 - (u.end-u.start)/total*100) * 0 + 0}}%%" title=""></i>`).join("");
    // 简化：按位置渲染
    bars = cur.utterances.map(u=>{
      const w=(u.end-u.start)/total*100, l=u.start/total*100;
      return `<i style="width:${{w}}%%;margin-left:${{Math.max(0,l)}}%%;background:${{color(u.speaker)}};border-radius:3px"></i>`;
    }).join("");
    content.innerHTML = `<div class="bar">${{bars}}</div>` + cur.utterances.map((u,i)=>{
      const spk = cur.speakers[u.speaker] || {{name:u.speaker,confirmed:false}};
      return `<div class="u" id="u${{i}}">
        <button class="play" onclick="togglePlay(${{i}})" title="播放该句">▶</button>
        <div class="who" style="color:${{color(u.speaker)}}">${{esc(spk.name)}}</div>
        <div class="txt"><span class="ts">[${{dur(u.start)}}–${{dur(u.end)}}]</span> ${{esc(u.text||"")}}</div>
      </div>`;
    }).join("");
  }}
  const ins = document.getElementById("insights");
  if(cur.insights.length){{
    ins.style.display="block";
    ins.innerHTML = "📋 " + cur.insights.map(f=>`<a href="#" onclick="doc('${{f}}');return false">${{f.replace(".md","")}}</a>`).join("");
  }} else {{ ins.style.display="none"; ins.innerHTML=""; }}
}}

function color(spk) {{
  const m = spk.match(/\\d+/); const i = m?+m[0]:0;
  const P = %s;
  return P[i %% P.length];
}}

function togglePlay(i) {{
  const row = document.getElementById("u"+i);
  let a = row.querySelector("audio");
  if (!a) {{
    a = document.createElement("audio");
    a.controls = true;
    a.src = "/audio/" + encodeURIComponent(cur.id) + "/clip?i=" + i;
    row.appendChild(a);
  }}
  row.classList.add("playing");
  a.play().catch(()=>{{}});
  a.onended = ()=>row.classList.remove("playing");
}}

function doc(name) {{
  fetch("/insight/" + encodeURIComponent(cur.id) + "/" + name)
    .then(r=>r.text()).then(t=>{{
      document.getElementById("docT").textContent = name;
      document.getElementById("docB").textContent = t;
      document.getElementById("doc").style.display = "block";
    }});
}}

document.getElementById("search").oninput = e => render(e.target.value);
document.onkeydown = e => {{
  if(e.key==="Escape") document.getElementById("doc").style.display="none";
  if((e.key==="j"||e.key==="k") && document.activeElement.tagName!=="INPUT" && DATA.length){{
    const n = e.key==="j" ? Math.min(curIdx+1, DATA.length-1) : Math.max(curIdx-1, 0);
    select(DATA[n].id);
  }}
}};
render();
if (DATA.length) select(DATA[0].id);
</script></body></html>""" % (items_json, json.dumps(PALETTE)))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # 静默
        pass

    def _send(self, code, body, ctype="text/html; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        from urllib.parse import unquote, urlparse, parse_qs
        try:
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            query = parse_qs(parsed.query)
            # DNS rebinding 防护：只接受本机 Host 头
            if self.headers.get("Host") not in (f"127.0.0.1:{PORT}", f"localhost:{PORT}"):
                self._send(403, b"forbidden host", "text/plain")
                return
            if path == "/" or path == "/index.html":
                self._send(200, render_index().encode())
                return
            m = re.match(r"^/audio/([^/]+)/clip$", path)
            if m:
                tid = m.group(1)
                try:
                    i = int(query.get("i", ["0"])[0])
                except ValueError:
                    self._send(400, b"bad index", "text/plain")
                    return
                data = list_transcripts()
                t = next((x for x in data if x["id"] == tid), None)
                if not t or not (0 <= i < len(t["utterances"])):
                    self._send(404, b"not found", "text/plain")
                    return
                u = t["utterances"][i]
                name = t["speakers"].get(u["speaker"], {}).get("name") or u["speaker"]
                if not re.fullmatch(r"[\w\u4e00-\u9fff\-. ]+", name):  # 姓名 sanitize，防路径注入
                    self._send(404, b"bad speaker name", "text/plain")
                    return
                wav = TRANSCRIPTS_DIR / tid / "speakers" / name / "all.wav"
                if wav.is_file():
                    self._serve_file(wav)
                else:
                    self._send(404, b"no audio segment for this speaker", "text/plain")
                return
            m = re.match(r"^/insight/([^/]+)/([^/]+)$", path)
            if m:
                tid, fname = m.group(1), m.group(2)
                if not re.fullmatch(r"[\w\-. ]+", tid) or not re.fullmatch(r"[\w\-. ]+", fname):
                    self._send(400, b"bad id", "text/plain")
                    return
                f = INSIGHTS_DIR / tid / fname
                if f.is_file() and INSIGHTS_DIR.resolve() in f.resolve().parents:
                    self._send(200, f.read_bytes(), "text/plain; charset=utf-8")
                else:
                    self._send(404, b"not found", "text/plain")
                return
            self._send(404, b"not found", "text/plain")
        except Exception as e:  # 兜底：handler 崩溃会让连接无响应
            try:
                self._send(500, f"internal error: {e}".encode(), "text/plain")
            except Exception:
                pass

    def _serve_file(self, p: Path):
        ctype = mimetypes.guess_type(str(p))[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(p.stat().st_size))
        self.send_header("Accept-Ranges", "none")
        self.end_headers()
        with open(p, "rb") as fh:
            self.wfile.write(fh.read())


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else PORT
    PORT = port
    with Server(("127.0.0.1", port), Handler) as srv:
        url = f"http://127.0.0.1:{port}"
        print(f"VoiceNote GUI: {url}")
        webbrowser.open(url)
        srv.serve_forever()
