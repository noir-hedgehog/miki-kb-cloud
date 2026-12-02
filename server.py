# -*- coding: utf-8 -*-
"""弥希Miki 云版知识库服务 —— SQLite + Python 标准库，单文件可部署。

特性:
- 只保留 B站链接：视频用 player.bilibili.com 外链播放器，点击时间戳按 &t=秒 定位
- 字幕/说话人/总结全在 SQLite；前台改字幕、改说话人即时落库，并记审计
- POST /api/sync/apply 接收本地同步包（Bearer token），增量入库；云端改过的内容不会被覆盖
- GET  /api/sync/edits 导出人工修改记录（Bearer token）：审计流水 + 已校对字幕的
  「识别原文 → 现在文字」+ 已改的说话人映射，供本地做 diff 分析、回灌纠错表/热词

启动:
    python server.py --port 8080 --db data/kb.sqlite3
环境变量:
    KB_SYNC_TOKEN   设置后 /api/sync/apply、/api/sync/edits 必须带 Bearer token
    KB_READONLY=1   只读模式（禁用一切写接口）
"""
import argparse
import json
import os
import re
import sqlite3
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import db as dbmod
from importer import apply_bundle

DB_PATH = os.environ.get("KB_DB") or str(dbmod.DEFAULT_DB)
SYNC_TOKEN = os.environ.get("KB_SYNC_TOKEN", "")
SITE_TITLE = os.environ.get("KB_SITE_TITLE", "录播知识库")
READONLY = os.environ.get("KB_READONLY") == "1"
CLIENT_TAG = os.environ.get("KB_CLIENT_TAG", "web")

TIME_RE = re.compile(r"^av(\d+)_p(\d+)$")


# --------------------------------------------------------------------------- #
# 数据访问
# --------------------------------------------------------------------------- #
def conn():
    c = dbmod.connect(DB_PATH)
    dbmod.init_db(c)
    return c


def video_row(c, vid):
    r = c.execute("SELECT * FROM videos WHERE id=?", (vid,)).fetchone()
    return dict(r) if r else None


def speaker_payload(c):
    out = []
    for r in c.execute("SELECT id, name, seed, avatar FROM speakers ORDER BY name"):
        out.append({"id": r["id"], "name": r["name"], "seed": r["seed"] or r["name"],
                    "avatar": r["avatar"]})
    return out


def detail_payload(c, vid):
    v = video_row(c, vid)
    if not v:
        return None
    spk_map = {}
    for r in c.execute(
            "SELECT vs.spk, s.id, s.name, s.seed, s.avatar FROM video_speakers vs"
            " JOIN speakers s ON s.id = vs.speaker_id WHERE vs.video_id=?", (vid,)):
        spk_map[r["spk"]] = {"id": r["id"], "name": r["name"],
                             "seed": r["seed"] or r["name"], "avatar": r["avatar"]}
    segs = []
    for r in c.execute(
            "SELECT seq, start_sec, end_sec, text, spk, edited FROM segments"
            " WHERE video_id=? ORDER BY seq", (vid,)):
        mp = spk_map.get(r["spk"] or "")
        segs.append({"seq": r["seq"], "start": r["start_sec"], "end": r["end_sec"],
                     "text": r["text"], "spk": r["spk"], "edited": bool(r["edited"]),
                     "speaker": mp["name"] if mp else None})
    return {"video": v, "segments": segs, "speakers": speaker_payload(c),
            "video_speakers": spk_map}


def list_payload(c, q="", date="", limit=200, offset=0):
    where, args = [], []
    if q:
        where.append("(v.title LIKE ? OR v.id LIKE ? OR v.bvid LIKE ?)")
        like = f"%{q}%"
        args += [like, like, like]
    if date:
        where.append("v.date = ?")
        args.append(date)
    w = (" WHERE " + " AND ".join(where)) if where else ""
    total = c.execute(f"SELECT COUNT(*) n FROM videos v{w}", args).fetchone()["n"]
    rows = c.execute(
        f"SELECT v.id, v.title, v.date, v.duration_sec, v.chars, v.bvid, v.page,"
        f" v.bili_embed, v.summary, v.status,"
        f" (SELECT COUNT(*) FROM segments s WHERE s.video_id=v.id) n_seg"
        f" FROM videos v{w} ORDER BY v.date DESC, v.id DESC LIMIT ? OFFSET ?",
        args + [limit, offset]).fetchall()
    vids = []
    for r in rows:
        d = dict(r)
        d["has_summary"] = bool(d.pop("summary"))
        vids.append(d)
    stats = {
        "videos": total,
        "segments": c.execute("SELECT COUNT(*) n FROM segments").fetchone()["n"],
        "chars": c.execute("SELECT COALESCE(SUM(chars),0) n FROM videos").fetchone()["n"],
        "summaries": c.execute("SELECT COUNT(*) n FROM videos WHERE length(summary)>0").fetchone()["n"],
        "speakers": c.execute("SELECT COUNT(*) n FROM speakers").fetchone()["n"],
        "seconds": c.execute("SELECT COALESCE(SUM(duration_sec),0) n FROM videos").fetchone()["n"],
    }
    dates = [r["date"] for r in c.execute(
        "SELECT DISTINCT date FROM videos WHERE date IS NOT NULL AND date<>''"
        " ORDER BY date DESC").fetchall()]
    return {"total": total, "videos": vids, "stats": stats, "dates": dates,
            "updated_at": dbmod.get_meta(c, "last_import")}


def edits_payload(c, since="", limit=2000, kind=""):
    """导出人工修改记录（给本地做 diff 分析 / 提炼词库用，需要 Bearer token）。

    三部分：
      edits              —— 编辑审计流水（每次改都记了 old_value/new_value）
      edited_segments    —— 当前所有 edited=1 字幕的「识别原文 raw → 现在文字」
      edited_speakers    —— 当前所有 edited=1 的说话人映射
    """
    where, args = [], []
    if since:
        where.append("at > ?")
        args.append(since)
    if kind:
        where.append("field LIKE ?")
        args.append(kind + "%")
    sql = ("SELECT id, at, video_id, seq, field, old_value, new_value, client"
           " FROM edits")
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id ASC LIMIT ?"
    edits = [dict(r) for r in c.execute(sql, args + [limit])]
    segs = [dict(r) for r in c.execute(
        "SELECT video_id, seq, raw, text, updated_at FROM segments"
        " WHERE edited=1 AND raw IS NOT NULL AND length(raw)>0 AND raw<>text"
        " ORDER BY video_id, seq")]
    maps = [dict(r) for r in c.execute(
        "SELECT vs.video_id, vs.spk, s.name FROM video_speakers vs"
        " JOIN speakers s ON s.id=vs.speaker_id WHERE vs.edited=1"
        " ORDER BY vs.video_id, vs.spk")]
    last = c.execute("SELECT MAX(at) AS at FROM edits").fetchone()["at"]
    return {"ok": True, "last_at": last, "count": len(edits),
            "edits": edits, "edited_segments": segs, "edited_speakers": maps}


# --------------------------------------------------------------------------- #
# 页面
# --------------------------------------------------------------------------- #
BASE_CSS = r"""
:root{--bg:#0e1116;--panel:#161b23;--panel2:#1d2430;--line:#2a3342;--fg:#e6edf7;
--dim:#8b98ab;--acc:#64b5ff;--acc2:#7ee787;--warn:#ffb86b;--err:#ff6b6b}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}
a{color:var(--acc);text-decoration:none}a:hover{text-decoration:underline}
header{position:sticky;top:0;z-index:20;background:rgba(14,17,22,.92);
backdrop-filter:blur(8px);border-bottom:1px solid var(--line);padding:10px 18px;
display:flex;align-items:center;gap:14px;flex-wrap:wrap}
header h1{font-size:16px;margin:0;font-weight:600;letter-spacing:.5px}
header .sub{color:var(--dim);font-size:12px}
.wrap{padding:16px 18px;max-width:1500px;margin:0 auto}
input,select,textarea,button{font:inherit;color:var(--fg);background:var(--panel2);
border:1px solid var(--line);border-radius:8px;padding:7px 10px;outline:none}
input:focus,textarea:focus,select:focus{border-color:var(--acc)}
button{cursor:pointer}button:hover{border-color:var(--acc)}
button.primary{background:#1f6feb;border-color:#1f6feb}button.primary:hover{background:#2b7cf5}
.card{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:14px}
.stats{display:flex;gap:18px;flex-wrap:wrap;margin-bottom:14px}
.stat{background:var(--panel);border:1px solid var(--line);border-radius:12px;
padding:10px 16px;min-width:120px}
.stat b{display:block;font-size:20px;line-height:1.2}
.stat span{color:var(--dim);font-size:12px}
table{width:100%;border-collapse:collapse}
th,td{padding:8px 10px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
th{color:var(--dim);font-weight:500;font-size:12px;position:sticky;top:57px;
background:var(--bg);z-index:5}
tr:hover td{background:rgba(100,181,255,.05)}
.mini{padding:2px 8px;font-size:12px;border-radius:6px;line-height:1.5}
.tag{display:inline-block;padding:1px 7px;border-radius:999px;font-size:11px;
border:1px solid var(--line);color:var(--dim)}
.tag.ok{color:var(--acc2);border-color:#2b5a34}
.tag.no{color:var(--dim)}
.ava{border-radius:50%;display:inline-block;vertical-align:middle;flex:none}
.modal{position:fixed;inset:0;background:rgba(0,0,0,.72);display:none;z-index:60;
align-items:center;justify-content:center;padding:24px}
.modal.on{display:flex}
.modal .box{background:var(--panel);border:1px solid var(--line);border-radius:14px;
width:min(1100px,96vw);max-height:92vh;overflow:auto}
.modal .head{display:flex;justify-content:space-between;align-items:center;
padding:10px 14px;border-bottom:1px solid var(--line)}
.modal iframe{width:100%;aspect-ratio:16/9;border:0;background:#000;border-radius:0 0 14px 14px}
.muted{color:var(--dim)}
.toast{position:fixed;left:50%;bottom:26px;transform:translateX(-50%);background:#1f6feb;
color:#fff;padding:9px 16px;border-radius:10px;opacity:0;transition:.25s;z-index:99;
pointer-events:none;max-width:80vw}
.toast.on{opacity:1}
.toast.err{background:#b62324}
.pager{display:flex;gap:8px;justify-content:center;margin:16px 0}
"""

INDEX_HTML = r"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>__SITE__ · 云版</title>
<style>__CSS__</style></head><body>
<header><h1>__SITE__</h1><span class="sub">云版 · 字幕/说话人可在线校对</span>
<span style="flex:1"></span>
<input id="q" placeholder="搜标题 / 视频ID / BV号" style="width:260px">
<select id="date"><option value="">全部月份</option></select>
</header>
<div class="wrap">
<div class="stats" id="stats"></div>
<div class="card" style="padding:8px 10px">
<table><thead><tr><th style="width:70px">日期</th><th>标题</th>
<th style="width:76px">时长</th><th style="width:88px">字数</th>
<th style="width:70px">总结</th><th style="width:70px">字幕</th>
<th style="width:120px">B站</th></tr></thead><tbody id="rows"></tbody></table>
</div>
<div class="pager"><button id="more">加载更多</button></div>
</div>
<div class="modal" id="ov"><div class="box">
<div class="head"><b id="btitle">B站播放器</b>
<span><a id="blink" target="_blank" rel="noopener">在B站打开 ↗</a>
<button class="mini" onclick="closeB()" style="margin-left:10px">关闭</button></span></div>
<iframe id="bframe" allowfullscreen scrolling="no" frameborder="0"></iframe>
</div></div>
<div class="toast" id="toast"></div>
<script>
const $=s=>document.querySelector(s);
let OFF=0, LIMIT=100, ALL=0, rows=[];
function fmtDur(s){const h=Math.floor(s/3600),m=Math.round(s%3600/60);return h?h+'h'+m+'m':m+'m';}
function esc(s){return String(s==null?'':s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}
function toast(msg,err){const t=$('#toast');t.textContent=msg;t.className='toast on'+(err?' err':'');
  clearTimeout(t._t);t._t=setTimeout(()=>t.className='toast',2200);}
function withT(u,t){return u+(u.includes('?')?'&':'?')+'t='+Math.floor(t);}
function openB(id,emb,title){
  const v=rows.find(x=>x.id===id);
  $('#btitle').textContent=title||id;
  $('#bframe').src=emb||('https://player.bilibili.com/player.html?bvid='+(v?v.bvid:'')+'&page='+(v?v.page:1)+'&autoplay=0');
  $('#blink').href=(v&&v.bili_page_url)||('https://www.bilibili.com/video/'+(v?v.bvid:''));
  $('#ov').classList.add('on');
}
function closeB(){$('#ov').classList.remove('on');$('#bframe').src='about:blank';}
document.addEventListener('keydown',e=>{if(e.key==='Escape')closeB();});
function renderStats(s){
  const items=[['视频',s.videos],['字幕条数',s.segments.toLocaleString()],
    ['总时长',(s.seconds/3600).toFixed(1)+' 小时'],['字数',(s.chars/10000).toFixed(1)+' 万字'],
    ['总结',s.summaries],['说话人',s.speakers]];
  $('#stats').innerHTML=items.map(([k,v])=>'<div class="stat"><b>'+v+'</b><span>'+k+'</span></div>').join('');
}
function render(){
  const list=ALL.slice(OFF,OFF+LIMIT);
  $('#rows').innerHTML=list.map(v=>{
    const title=v.title.replace(/^【直播回放】/,'');
    return '<tr><td class="muted">'+(v.date||'')+'</td>'
     +'<td><a href="/v/'+v.id+'">'+esc(title)+'</a>'
     +'<div class="muted" style="font-size:11px">'+v.id+' · '+esc(v.bvid||'')+'</div></td>'
     +'<td class="muted">'+fmtDur(v.duration_sec||0)+'</td>'
     +'<td class="muted">'+(v.chars?Math.round(v.chars/1000)+'k':'')+'</td>'
     +'<td>'+(v.has_summary?'<span class="tag ok">有</span>':'<span class="tag no">—</span>')+'</td>'
     +'<td class="muted">'+v.n_seg+'</td>'
     +'<td><button class="mini" onclick="openB(\''+v.id+'\',\''+(v.bili_embed||'').replace(/'/g,'%27')+'\')">▶ 播放</button> '
     +'<a class="mini" target="_blank" rel="noopener" href="'+(v.bili_page_url||('https://www.bilibili.com/video/'+v.bvid))+'">↗</a></td></tr>';
  }).join('');
  $('#more').style.display=(OFF+LIMIT<ALL.length)?'':'none';
}
async function load(){
  const p=new URLSearchParams({q:$('#q').value.trim(),date:$('#date').value,limit:2000});
  const j=await (await fetch('/api/videos?'+p)).json();
  ALL=j.videos;rows=ALL;OFF=0;render();
  renderStats(j.stats);
  if(!$('#date').options.length||$('#date').options.length===1){
    $('#date').innerHTML='<option value="">全部月份</option>'+j.dates.map(d=>'<option>'+d+'</option>').join('');
  }
  $('#more').textContent='加载更多（已显示 '+Math.min(LIMIT,ALL.length)+' / '+ALL.length+'）';
}
$('#q').addEventListener('input',()=>{clearTimeout(window._qt);window._qt=setTimeout(load,260);});
$('#date').addEventListener('change',load);
$('#more').addEventListener('click',()=>{OFF+=LIMIT;render();
  $('#more').textContent='加载更多（已显示 '+Math.min(OFF+LIMIT,ALL.length)+' / '+ALL.length+'）';});
load();
</script></body></html>"""

DETAIL_HTML = r"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>__TITLE__ · 校对</title>
<style>__CSS__</style>
<style>
body{height:100vh;overflow:hidden}
.layout{display:grid;grid-template-columns:minmax(420px,44%) 1fr;height:calc(100vh - 57px)}
.left{overflow:auto;padding:12px 14px;border-right:1px solid var(--line)}
.right{overflow:auto;padding:0 0 40px}
.player{width:100%;aspect-ratio:16/9;border:0;background:#000;border-radius:10px}
.bar{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:8px 0}
.seg{display:grid;grid-template-columns:64px 96px 1fr;gap:10px;padding:6px 14px;
border-bottom:1px solid rgba(42,51,66,.6);align-items:start}
.seg:hover{background:rgba(100,181,255,.05)}
.seg .t{color:var(--acc);cursor:pointer;font-variant-numeric:tabular-nums;font-size:12px;padding-top:2px}
.seg .who{cursor:pointer;font-size:12px;display:flex;align-items:center;gap:6px}
.seg .tx{cursor:text;white-space:pre-wrap;word-break:break-word}
.seg .tx:hover{outline:1px dashed var(--line);border-radius:4px}
.seg.editing{background:rgba(100,181,255,.08)}
.seg textarea{width:100%;min-height:64px;resize:vertical}
.chips{display:flex;gap:6px;flex-wrap:wrap;margin:8px 0}
.chip{display:flex;align-items:center;gap:6px;padding:4px 9px;border:1px solid var(--line);
border-radius:999px;cursor:pointer;font-size:12px;background:var(--panel2)}
.chip.on{border-color:var(--acc);color:var(--acc)}
.chip .n{color:var(--dim)}
.chip .ren{opacity:.45;font-size:11px;padding-left:2px}
.chip .ren:hover{opacity:1;color:var(--acc)}
.spklist{display:flex;flex-direction:column;gap:6px;max-height:50vh;overflow:auto;padding:4px 0}
.spkrow{display:flex;align-items:center;gap:10px;padding:8px 10px;border:1px solid var(--line);
border-radius:10px;cursor:pointer;background:var(--panel2)}
.spkrow:hover{border-color:var(--acc)}
.summary{white-space:pre-wrap;font-size:13px;line-height:1.75;color:#cfd8e3}
details summary{cursor:pointer;color:var(--dim);margin:6px 0}
</style></head><body>
<header><h1><a href="/" style="color:inherit">__SITE__</a></h1>
<span class="sub" id="meta">__VID__</span><span style="flex:1"></span>
<a id="bililink" target="_blank" rel="noopener" class="muted">B站 ↗</a></header>
<div class="layout">
<div class="left">
<iframe id="bili" class="player" allowfullscreen scrolling="no" frameborder="0"></iframe>
<div class="bar">
<span class="muted" id="clock">00:00</span>
<button class="mini" id="tobili">在B站打开当前时间点 ↗</button>
<button class="mini" id="copyt">复制当前时间点</button>
<button class="mini" id="reset">回到开头</button>
</div>
<h3 id="title" style="margin:12px 0 4px;font-size:15px"></h3>
<div class="muted" id="sub"></div>
<details id="sumwrap"><summary>内容总结</summary><div class="summary" id="summary"></div></details>
<div class="bar" style="margin-top:12px">
<input id="search" placeholder="在字幕里搜…" style="flex:1">
<select id="spkfilter"><option value="">全部说话人</option></select>
</div>
<div class="chips" id="chips"></div>
<div class="chips" style="border-top:1px solid var(--line);padding-top:10px">
<span class="muted" style="font-size:12px">批量替换：</span>
<input id="find" placeholder="查找" style="width:130px">
<input id="repl" placeholder="替换为" style="width:150px">
<button class="mini" id="replace">替换本视频全部</button>
</div>
</div>
<div class="right" id="segs"></div>
</div>

<div class="modal" id="spkmodal"><div class="box" style="width:min(460px,94vw)">
<div class="head"><b>选择说话人</b><button class="mini" onclick="closeSpk()">关闭</button></div>
<div style="padding:12px 14px">
<div class="muted" id="spkhint" style="margin-bottom:8px"></div>
<div class="spklist" id="spklist"></div>
<div class="bar" style="margin-top:12px"><input id="newname" placeholder="新说话人名字" style="flex:1">
<button class="primary mini" id="addspk">新建并指定</button></div>
</div></div></div>
<div class="toast" id="toast"></div>
<script>
const VID='__VID__';
const $=s=>document.querySelector(s);
let S=null, REG=[], SPKMAP={}, FILTER='', EDITING=null, PENDING=null, NEWSEED=null;
let curT=0, SEGS=[];
function fmt(s){const m=Math.floor(s/60),x=Math.floor(s%60);return String(m).padStart(2,'0')+':'+String(x).padStart(2,'0');}
function esc(s){return String(s==null?'':s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}
function toast(msg,err){const t=$('#toast');t.textContent=msg;t.className='toast on'+(err?' err':'');
  clearTimeout(t._t);t._t=setTimeout(()=>t.className='toast',2200);}
function withT(u,t){if(!u)return u;return u+(u.includes('?')?'&':'?')+'t='+Math.floor(t);}
/* 像素头像：图案由名字/标签哈希决定（同一个说话人长相永远一致）；
   色相按「本视频里出现的说话人顺序」用黄金角均匀分配，保证不同说话人不撞色。
   已命名的两个标签如果映射到同一个人，共享同一个头像和颜色。 */
function hashStr(s){let h=2166136261>>>0;for(let i=0;i<s.length;i++){h^=s.charCodeAt(i);h=Math.imul(h,16777619)>>>0;}return h>>>0;}
function hueOf(i){return (i*137.508+14)%360;}
function svgAvaSeed(seed,hue,size){
  const h=hashStr(seed||'x');
  const fg='hsl('+hue+' 70% 62%)',fg2='hsl('+((hue+24)%360)+' 68% 47%)',bg='hsl('+hue+' 26% 15%)';
  let bits=h||1,out='<rect width="5" height="5" fill="'+bg+'"/>';
  for(let y=0;y<5;y++)for(let x=0;x<3;x++){bits=(Math.imul(bits,1103515245)+12345)>>>0;
    if((bits>>>15)&1){const c=((x+y)%2)?fg2:fg;
      out+='<rect x="'+x+'" y="'+y+'" width="1" height="1" fill="'+c+'"/>';
      if(x!==2)out+='<rect x="'+(4-x)+'" y="'+y+'" width="1" height="1" fill="'+c+'"/>';}}
  return '<svg class="ava" width="'+size+'" height="'+size+'" viewBox="0 0 5 5" shape-rendering="crispEdges">'+out+'</svg>';
}
function svgAva(seed,size){return svgAvaSeed(seed,hashStr(seed||'x')%360,size);}
function spkKey(spk){return (spk===null||spk===undefined)?'':String(spk);}
let SPKORDER=[], SPKHUE={};
function buildSpkColors(){
  const labels=[...new Set(SEGS.map(s=>spkKey(s.spk)))];
  const named=[],unnamed=[];
  labels.forEach(k=>{const mp=SPKMAP[k];(mp&&mp.name?named:unnamed).push(k);});
  named.sort((a,b)=>SPKMAP[a].name.localeCompare(SPKMAP[b].name,'zh'));
  unnamed.sort((a,b)=>a.localeCompare(b,undefined,{numeric:true}));
  SPKORDER=named.concat(unnamed);
  SPKHUE={};let i=0;
  SPKORDER.forEach(k=>{const ck=spkColorKey(k);
    if(!(ck in SPKHUE)){SPKHUE[ck]=hueOf(i);i++;}});
}
function spkColorKey(k){const mp=SPKMAP[k];return (mp&&mp.name)?'n:'+mp.name:'l:'+k;}
function spkHue(k){const ck=spkColorKey(k);
  return (ck in SPKHUE)?SPKHUE[ck]:(hashStr(k||'x')%360);}
function spkName(k){const mp=SPKMAP[k];return (mp&&mp.name)?mp.name:(k?('说话人'+k):'未分离');}
function spkAva(k,size){
  const mp=SPKMAP[k];
  if(mp&&mp.avatar)return '<img class="ava" width="'+size+'" height="'+size+'" src="'+mp.avatar+'">';
  return svgAvaSeed((mp&&mp.seed)?mp.seed:(k||'spk'),spkHue(k),size);
}
function regByName(n){return REG.find(x=>x.name===n);}
function avaByName(n,size){
  const e=regByName(n),idx=REG.findIndex(x=>x.name===n);
  if(e&&e.avatar)return '<img class="ava" width="'+size+'" height="'+size+'" src="'+e.avatar+'">';
  return svgAvaSeed(e?e.seed:(n||'spk'),idx>=0?hueOf(idx):(hashStr(n||'x')%360),size);
}
function spkLabel(spk){return spk?'说话人'+spk:'未分离';}

async function load(){
  const j=await (await fetch('/api/v/'+encodeURIComponent(VID))).json();
  if(!j.ok){document.body.innerHTML='<div class="wrap"><h2>没找到 '+esc(VID)+'</h2></div>';return;}
  S=j;REG=j.speakers;SEGS=j.segments;SPKMAP=j.video_speakers;
  const v=j.video;
  document.title=(v.title||VID)+' · 校对';
  $('#meta').textContent=VID+' · '+(v.date||'')+' · '+Math.round((v.duration_sec||0)/60)+' 分钟 · '+(v.chars||0)+' 字';
  $('#title').textContent=v.title||VID;
  $('#sub').textContent=(v.bvid||'')+(v.page>1?' · P'+v.page:'')+' · '+SEGS.length+' 条字幕';
  $('#bililink').href=v.bili_page_url||('https://www.bilibili.com/video/'+(v.bvid||''));
  $('#summary').textContent=v.summary||'（这个视频还没有总结）';
  $('#bili').src=v.bili_embed||('https://player.bilibili.com/player.html?bvid='+(v.bvid||'')+'&page='+(v.page||1)+'&autoplay=0');
  buildSpkColors();buildChips();buildSpeakers();render();
}
function buildChips(){
  if(!SPKORDER.length)buildSpkColors();
  const counts={};SEGS.forEach(s=>{const k=spkKey(s.spk);counts[k]=(counts[k]||0)+1});
  const keys=SPKORDER.filter(k=>(k in counts));
  Object.keys(counts).forEach(k=>{if(keys.indexOf(k)<0)keys.push(k);});
  $('#chips').innerHTML=keys.map(k=>{
    return '<span class="chip'+(FILTER===k?' on':'')+'" onclick="setFilter(\''+k+'\')"'
      +' title="点击筛选该说话人的字幕；点 ✎ 改名">'
      +spkAva(k,18)+'<span>'+esc(spkName(k))+'</span>'
      +'<span class="n">'+counts[k]+'</span>'
      +'<span class="ren" onclick="event.stopPropagation();pickSpk(\''+k+'\')">✎</span></span>';
  }).join('');
  const names=new Set();SEGS.forEach(s=>{if(s.speaker)names.add(s.speaker)});
  $('#spkfilter').innerHTML='<option value="">全部说话人</option>'
    +[...names].sort().map(n=>'<option'+(FILTER==='name:'+n?' selected':'')+'>'+esc(n)+'</option>').join('');
}
function setFilter(k){FILTER=(FILTER===k?'':k);buildChips();render();}
function render(){
  let list=SEGS;
  if(FILTER.startsWith('name:'))list=list.filter(s=>s.speaker===FILTER.slice(5));
  else if(FILTER)list=list.filter(s=>spkKey(s.spk)===FILTER);
  const q=$('#search').value.trim();
  if(q)list=list.filter(s=>s.text.includes(q));
  if(!list.length){$('#segs').innerHTML='<div class="wrap muted">没有匹配的字幕</div>';return;}
  $('#segs').innerHTML=list.map(s=>{
    const k=spkKey(s.spk);
    return '<div class="seg" data-seq="'+s.seq+'">'
      +'<div class="t" onclick="seek('+s.start+')">'+fmt(s.start)+'</div>'
      +'<div class="who" onclick="pickSpk(\''+k+'\')">'
      +spkAva(k,18)+'<span>'+esc(spkName(k))+'</span></div>'
      +'<div class="tx" onclick="editSeg('+s.seq+')">'+esc(s.text)+'</div></div>';
  }).join('');
}
function seek(t){curT=t;$('#clock').textContent=fmt(t);
  const base=S.video.bili_embed||('https://player.bilibili.com/player.html?bvid='+(S.video.bvid||'')+'&page='+(S.video.page||1));
  const u=withT(base.replace(/[&?]t=\d+/,''),t);
  $('#bili').src=u;
  document.getElementById('segs').querySelectorAll('.seg').forEach(el=>{
    const s=SEGS.find(x=>x.seq===+el.dataset.seq);
    el.style.background=(s&&Math.abs(s.start-t)<1e-6)?'rgba(100,181,255,.12)':'';
  });
  toast('已定位到 '+fmt(t)+'（B站播放器重新加载中）');
}
function editSeg(seq){
  if(EDITING!==null)return;
  const s=SEGS.find(x=>x.seq===seq);if(!s)return;
  EDITING=seq;
  const el=document.querySelector('.seg[data-seq="'+seq+'"]');if(!el)return;
  el.classList.add('editing');
  el.querySelector('.tx').innerHTML='<textarea>'+esc(s.text)+'</textarea>'
    +'<div class="bar"><button class="primary mini" onclick="saveSeg('+seq+')">保存 Ctrl+Enter</button>'
    +'<button class="mini" onclick="cancelSeg()">取消</button></div>';
  const ta=el.querySelector('textarea');ta.focus();ta.setSelectionRange(ta.value.length,ta.value.length);
  ta.addEventListener('keydown',e=>{
    if(e.key==='Enter'&&(e.ctrlKey||e.metaKey)){e.preventDefault();saveSeg(seq);}
    if(e.key==='Escape'){e.preventDefault();cancelSeg();}
  });
}
function cancelSeg(){if(EDITING===null)return;EDITING=null;render();}
async function saveSeg(seq){
  const ta=document.querySelector('.seg[data-seq="'+seq+'"] textarea');if(!ta)return;
  const text=ta.value;
  const r=await fetch('/api/v/'+VID+'/segment',{method:'POST',
    headers:{'Content-Type':'application/json'},body:JSON.stringify({seq,text})});
  const j=await r.json();
  if(!j.ok){toast(j.error||'保存失败',true);return;}
  const s=SEGS.find(x=>x.seq===seq);if(s){s.text=text;s.edited=true;}
  EDITING=null;render();toast('已保存并落库');
}
function pickSpk(spk){
  PENDING=spk;NEWSEED=null;
  $('#spkhint').textContent='为「'+spkLabel(spk)+'」选择说话人'
    +'（会应用到本视频里所有该标签的字幕）';
  renderSpkList();$('#spkmodal').classList.add('on');
}
function renderSpkList(){
  $('#spklist').innerHTML=REG.map(s=>'<div class="spkrow" onclick="assignSpk(\''+esc(s.name)+'\')">'
    +avaByName(s.name,26)+'<div><div>'+esc(s.name)+'</div>'
    +'<div class="muted" style="font-size:11px">'+(SPKMAP[PENDING]&&SPKMAP[PENDING].name===s.name?'当前':'')+'</div></div></div>').join('')
    ||'<div class="muted">还没有说话人，用下面「新建并指定」。</div>';
}
async function assignSpk(name){
  const r=await fetch('/api/v/'+VID+'/speaker',{method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({spk:PENDING,name})});
  const j=await r.json();
  if(!j.ok){toast(j.error||'失败',true);return;}
  SPKMAP[PENDING]={name,seed:name,avatar:null};
  SEGS.forEach(s=>{if((s.spk||'')===PENDING)s.speaker=name;});
  if(!REG.find(x=>x.name===name))REG.push({name,seed:name,avatar:null});
  closeSpk();buildSpkColors();buildChips();render();toast('说话人已保存：'+name);
}
function closeSpk(){$('#spkmodal').classList.remove('on');PENDING=null;}
function buildSpeakers(){/* 预留：把视频的 spk 映射表展示在左侧时用 */}
$('#addspk').addEventListener('click',()=>{const n=$('#newname').value.trim();
  if(!n){toast('名字不能为空',true);return;}
  $('#newname').value='';assignSpk(n);});
$('#search').addEventListener('input',()=>{FILTER=FILTER;render();});
$('#spkfilter').addEventListener('change',e=>{const v=e.target.value;FILTER=v?'name:'+v:'';render();});
$('#reset').addEventListener('click',()=>seek(0));
$('#copyt').addEventListener('click',async()=>{
  const u=withT(S.video.bili_page_url||('https://www.bilibili.com/video/'+(S.video.bvid||'')),curT);
  try{await navigator.clipboard.writeText(u);toast('已复制：'+u);}catch(e){toast(u);}});
$('#tobili').addEventListener('click',()=>{
  window.open(withT(S.video.bili_page_url||('https://www.bilibili.com/video/'+(S.video.bvid||'')),curT),'_blank');});
$('#replace').addEventListener('click',async()=>{
  const find=$('#find').value,repl=$('#repl').value;
  if(!find){toast('查找内容不能为空',true);return;}
  if(!confirm('把本视频所有含「'+find+'」的字幕替换成「'+repl+'」？'))return;
  const r=await fetch('/api/v/'+VID+'/replace',{method:'POST',
    headers:{'Content-Type':'application/json'},body:JSON.stringify({find,repl})});
  const j=await r.json();
  if(!j.ok){toast(j.error||'失败',true);return;}
  toast('已替换 '+j.changed+' 条');
  await load();
});
document.addEventListener('keydown',e=>{if(e.key==='Escape'){closeSpk();cancelSeg();}});
load();
</script></body></html>"""


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    server_version = "MikiKBCloud/1.0"

    def log_message(self, fmt, *args):  # 安静一点
        pass

    # --- 工具 ---
    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False), "application/json; charset=utf-8")

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        raw = self.rfile.read(n)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def _authorized(self):
        if not SYNC_TOKEN:
            return True
        got = (self.headers.get("Authorization") or "").replace("Bearer ", "").strip()
        if got == SYNC_TOKEN:
            return True
        # 备用口令位置：反代（如 Caddy basic_auth）已经占用 Authorization 时，
        # 可用 X-Sync-Token 头或 ?token= 查询参数传同步口令。
        if (self.headers.get("X-Sync-Token") or "").strip() == SYNC_TOKEN:
            return True
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        return (q.get("token") or [""])[0] == SYNC_TOKEN

    # --- GET ---
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/":
            html = INDEX_HTML.replace("__CSS__", BASE_CSS).replace("__SITE__", SITE_TITLE)
            return self._send(200, html, "text/html; charset=utf-8")

        if path.startswith("/v/"):
            vid = urllib.parse.unquote(path[3:])
            c = conn()
            try:
                v = video_row(c, vid)
                if not v:
                    return self._send(404, "<h2>视频不存在</h2>", "text/html; charset=utf-8")
            finally:
                c.close()
            html = (DETAIL_HTML.replace("__CSS__", BASE_CSS).replace("__SITE__", SITE_TITLE)
                    .replace("__VID__", vid)
                    .replace("__TITLE__", (v.get("title") or vid)[:60]))
            return self._send(200, html, "text/html; charset=utf-8")

        if path == "/api/videos":
            c = conn()
            try:
                return self._json(list_payload(
                    c, q=(qs.get("q") or [""])[0].strip(),
                    date=(qs.get("date") or [""])[0],
                    limit=min(int((qs.get("limit") or ["200"])[0]), 3000),
                    offset=int((qs.get("offset") or ["0"])[0])))
            finally:
                c.close()

        if path.startswith("/api/v/"):
            vid = urllib.parse.unquote(path[7:])
            c = conn()
            try:
                d = detail_payload(c, vid)
            finally:
                c.close()
            if not d:
                return self._json({"ok": False, "error": "视频不存在"}, 404)
            return self._json({"ok": True, **d})

        if path == "/api/speakers":
            c = conn()
            try:
                return self._json({"ok": True, "speakers": speaker_payload(c)})
            finally:
                c.close()

        if path == "/api/stats":
            c = conn()
            try:
                return self._json({"ok": True, **list_payload(c, limit=0)["stats"]})
            finally:
                c.close()

        if path == "/api/sync/edits":
            if not self._authorized():
                return self._json({"ok": False, "error": "token 不正确"}, 401)
            c = conn()
            try:
                return self._json(edits_payload(
                    c,
                    since=(qs.get("since") or [""])[0],
                    limit=min(int((qs.get("limit") or ["2000"])[0]), 20000),
                    kind=(qs.get("kind") or [""])[0]))
            finally:
                c.close()

        return self._json({"ok": False, "error": "not found"}, 404)

    # --- POST ---
    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        body = self._body()

        if path == "/api/sync/apply":
            if not self._authorized():
                return self._json({"ok": False, "error": "token 不正确"}, 401)
            bundle = body.get("bundle") if isinstance(body.get("bundle"), dict) else body
            c = conn()
            try:
                stats = apply_bundle(c, bundle, protect_edits=True)
                dbmod.set_meta(c, "last_import", dbmod.now_iso())
                c.commit()
            finally:
                c.close()
            return self._json({"ok": True, "stats": stats})

        if READONLY:
            return self._json({"ok": False, "error": "服务处于只读模式"}, 403)

        if path.startswith("/api/v/") and path.endswith("/segment"):
            vid = urllib.parse.unquote(path[7:-len("/segment")])
            seq, text = body.get("seq"), body.get("text")
            if seq is None or text is None:
                return self._json({"ok": False, "error": "需要 seq 和 text"}, 400)
            c = conn()
            try:
                row = c.execute(
                    "SELECT text FROM segments WHERE video_id=? AND seq=?",
                    (vid, int(seq))).fetchone()
                if not row:
                    return self._json({"ok": False, "error": "字幕不存在"}, 404)
                if row["text"] == text:
                    return self._json({"ok": True, "changed": False})
                c.execute(
                    "UPDATE segments SET text=?, edited=1, updated_at=? "
                    "WHERE video_id=? AND seq=?",
                    (text, dbmod.now_iso(), vid, int(seq)))
                dbmod.log_edit(c, vid, int(seq), "text", row["text"], text, CLIENT_TAG)
                c.commit()
            finally:
                c.close()
            return self._json({"ok": True, "changed": True})

        if path.startswith("/api/v/") and path.endswith("/speaker"):
            vid = urllib.parse.unquote(path[7:-len("/speaker")])
            spk, name = str(body.get("spk") or ""), (body.get("name") or "").strip()
            if not name:
                return self._json({"ok": False, "error": "需要 name"}, 400)
            c = conn()
            try:
                sid = dbmod.upsert_speaker(c, name)
                old = "—"
                row = c.execute(
                    "SELECT s.name FROM video_speakers vs JOIN speakers s ON s.id=vs.speaker_id"
                    " WHERE vs.video_id=? AND vs.spk=?", (vid, spk)).fetchone()
                if row:
                    old = row["name"]
                c.execute(
                    "INSERT INTO video_speakers(video_id, spk, speaker_id, edited, updated_at)"
                    " VALUES(?,?,?,1,?) ON CONFLICT(video_id, spk) DO UPDATE SET"
                    " speaker_id=excluded.speaker_id, edited=1, updated_at=excluded.updated_at",
                    (vid, spk, sid, dbmod.now_iso()))
                dbmod.log_edit(c, vid, None, "speaker:" + spk, old, name, CLIENT_TAG)
                c.commit()
            finally:
                c.close()
            return self._json({"ok": True, "speaker_id": sid, "name": name})

        if path.startswith("/api/v/") and path.endswith("/replace"):
            vid = urllib.parse.unquote(path[7:-len("/replace")])
            find, repl = body.get("find") or "", body.get("repl") or ""
            if not find:
                return self._json({"ok": False, "error": "需要 find"}, 400)
            changed = 0
            c = conn()
            try:
                rows = c.execute(
                    "SELECT seq, text FROM segments WHERE video_id=? AND instr(text, ?) > 0",
                    (vid, find)).fetchall()
                ts = dbmod.now_iso()
                for r in rows:
                    new = r["text"].replace(find, repl)
                    if new == r["text"]:
                        continue
                    c.execute(
                        "UPDATE segments SET text=?, edited=1, updated_at=?"
                        " WHERE video_id=? AND seq=?", (new, ts, vid, r["seq"]))
                    dbmod.log_edit(c, vid, r["seq"], "text-replace",
                                   r["text"], new, CLIENT_TAG)
                    changed += 1
                c.commit()
            finally:
                c.close()
            return self._json({"ok": True, "changed": changed})

        if path == "/api/speakers":
            name = (body.get("name") or "").strip()
            if not name:
                return self._json({"ok": False, "error": "需要 name"}, 400)
            c = conn()
            try:
                sid = dbmod.upsert_speaker(c, name, body.get("seed"), body.get("avatar"))
                c.commit()
            finally:
                c.close()
            return self._json({"ok": True, "speaker_id": sid, "name": name})

        return self._json({"ok": False, "error": "not found"}, 404)


def main():
    global DB_PATH
    ap = argparse.ArgumentParser(description="弥希Miki 云版知识库服务")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--db", default=DB_PATH)
    args = ap.parse_args()
    DB_PATH = args.db
    c = conn()
    dbmod.set_meta(c, "schema_ready", "1")
    c.commit()
    c.close()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"云版知识库已启动: http://{args.host}:{args.port}/  (db={args.db})")
    print(f"同步接口: POST /api/sync/apply  token={'已设置' if SYNC_TOKEN else '未设置（开放）'}"
          f"  readonly={READONLY}")
    srv.serve_forever()


if __name__ == "__main__":
    main()