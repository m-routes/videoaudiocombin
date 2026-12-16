#!/usr/bin/env python3
"""
Music Video Merger
------------------
Give it one music file and one or more video clips. It:
  * removes the sound from every video clip (only the music is heard),
  * repeats the clips in a loop until the music ends,
  * cuts the video exactly where the music ends,
  * saves one merged MP4.

Two ways to use it:
  1. App (opens in your browser):   python3 music_video_merger.py
  2. Command line:                  python3 music_video_merger.py --music song.mp3 --clips a.mp4 b.mp4 -o out.mp4

Needs ffmpeg + ffprobe installed (brew install ffmpeg).
"""

import argparse
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

# Finder/double-click launches don't include Homebrew in PATH, so look there too.
_EXTRA_PATHS = "/opt/homebrew/bin:/usr/local/bin:/opt/local/bin"
os.environ["PATH"] = os.environ.get("PATH", "") + os.pathsep + _EXTRA_PATHS
FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")

DEFAULT_OUTPUT_DIR = os.path.expanduser("~/Movies/Music Video Merger")

RESOLUTIONS = {
    "auto": None,               # use the first clip's size
    "1080p": (1920, 1080),      # landscape (YouTube)
    "720p": (1280, 720),
    "vertical": (1080, 1920),   # Reels / Shorts / TikTok
    "square": (1080, 1080),
}


# --------------------------------------------------------------------------- #
#  Core processing
# --------------------------------------------------------------------------- #
def probe_duration(path):
    out = subprocess.run(
        [FFPROBE, "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", path],
        capture_output=True, text=True,
    )
    try:
        return float(out.stdout.strip())
    except ValueError:
        raise RuntimeError(f"Could not read the length of: {os.path.basename(path)}")


def probe_size(path):
    out = subprocess.run(
        [FFPROBE, "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height:stream_side_data=rotation",
         "-of", "json", path],
        capture_output=True, text=True,
    )
    try:
        s = json.loads(out.stdout)["streams"][0]
        w, h = int(s["width"]), int(s["height"])
        rot = 0
        for sd in s.get("side_data_list", []) or []:
            if "rotation" in sd:
                rot = abs(int(sd["rotation"]))
        if rot in (90, 270):
            w, h = h, w
        return w - w % 2, h - h % 2
    except Exception:
        raise RuntimeError(f"No video found in: {os.path.basename(path)}")


def merge(music, clips, output, resolution="auto", fps=30, shuffle=False,
          fade=True, progress=lambda pct, msg: None):
    """Build the merged video. Returns the output path."""
    if not FFMPEG or not FFPROBE:
        raise RuntimeError("ffmpeg is not installed. Install it with:  brew install ffmpeg")
    if not clips:
        raise RuntimeError("Add at least one video clip.")

    music_len = probe_duration(music)
    if music_len <= 0:
        raise RuntimeError("The music file seems to be empty.")

    size = RESOLUTIONS.get(resolution) or probe_size(clips[0])
    W, H = size
    work = tempfile.mkdtemp(prefix="mvm_")
    try:
        # 1) Normalise each clip: same size, same fps, NO audio.
        prepared = []
        for i, clip in enumerate(clips):
            progress(5 + int(60 * i / len(clips)),
                     f"Preparing clip {i + 1} of {len(clips)}: {os.path.basename(clip)}")
            dst = os.path.join(work, f"clip_{i:03d}.mp4")
            vf = (f"scale={W}:{H}:force_original_aspect_ratio=decrease,"
                  f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:color=black,"
                  f"setsar=1,fps={fps},format=yuv420p")
            run([FFMPEG, "-y", "-i", clip, "-an", "-vf", vf,
                 "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                 "-video_track_timescale", "90000", dst])
            prepared.append((dst, probe_duration(dst)))

        total_clip_len = sum(d for _, d in prepared)
        if total_clip_len <= 0.05:
            raise RuntimeError("The video clips are too short.")

        # 2) Repeat clips until the music is covered.
        progress(68, "Repeating clips to match the music length…")
        order, covered = [], 0.0
        while covered < music_len:
            rnd = prepared[:]
            if shuffle:
                random.shuffle(rnd)
            for path, d in rnd:
                order.append(path)
                covered += d
                if covered >= music_len:
                    break
        list_file = os.path.join(work, "list.txt")
        with open(list_file, "w") as f:
            for p in order:
                f.write("file '" + p.replace("'", "'\\''") + "'\n")

        # 3) Join video + music, cut exactly at the end of the music.
        progress(75, f"Merging {len(order)} clip pieces with the music ({fmt_time(music_len)})…")
        os.makedirs(os.path.dirname(os.path.abspath(output)), exist_ok=True)
        cmd = [FFMPEG, "-y",
               "-f", "concat", "-safe", "0", "-i", list_file,
               "-i", music,
               "-map", "0:v:0", "-map", "1:a:0",
               "-t", f"{music_len:.3f}"]
        if fade and music_len > 4:
            cmd += ["-vf", f"fade=t=in:st=0:d=0.5,fade=t=out:st={music_len - 1:.3f}:d=1",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p"]
        else:
            cmd += ["-c:v", "copy"]
        cmd += ["-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", output]
        run(cmd, total=music_len, progress=progress, lo=75, hi=99)
        progress(100, "Done!")
        return output
    finally:
        shutil.rmtree(work, ignore_errors=True)


def run(cmd, total=None, progress=None, lo=0, hi=100):
    """Run ffmpeg; if total is given, report progress between lo..hi."""
    if total and progress:
        cmd = cmd[:1] + ["-progress", "pipe:1", "-nostats"] + cmd[1:]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    err_lines = []
    t = threading.Thread(target=lambda: err_lines.extend(p.stderr), daemon=True)
    t.start()
    for line in p.stdout:
        if total and progress and line.startswith("out_time_us="):
            try:
                sec = int(line.split("=")[1]) / 1e6
                progress(lo + int((hi - lo) * min(sec / total, 1)),
                         f"Rendering… {fmt_time(sec)} / {fmt_time(total)}")
            except ValueError:
                pass
    p.wait()
    t.join()
    if p.returncode != 0:
        tail = "".join(err_lines[-8:])
        raise RuntimeError("ffmpeg failed:\n" + tail)


def fmt_time(s):
    s = int(round(s))
    return f"{s // 60}:{s % 60:02d}"


# --------------------------------------------------------------------------- #
#  Browser app
# --------------------------------------------------------------------------- #
JOBS = {}          # job_id -> dict(status, pct, msg, output, error)
UPLOAD_DIR = tempfile.mkdtemp(prefix="mvm_uploads_")
OUTPUT_DIR = tempfile.mkdtemp(prefix="mvm_out_")  # web app: kept until you download

PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>Music Video Merger</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
  :root{--bg:#0d0f14;--card:#161922;--card2:#1c2030;--line:#2a3042;--fg:#eef0f6;--mut:#949db0;--acc:#7c5cff;--acc2:#a48bff;--ok:#2ecc71;--bad:#ff5c5c}
  *{box-sizing:border-box}
  body{margin:0;font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;background:radial-gradient(1200px 600px at 50% -200px,#241c4a,var(--bg));color:var(--fg);min-height:100vh}
  main{max-width:900px;margin:0 auto;padding:36px 20px 60px}
  header{display:flex;align-items:center;gap:14px;margin-bottom:26px}
  header .logo{width:46px;height:46px;border-radius:12px;background:linear-gradient(135deg,var(--acc),#ff6bcb);display:grid;place-items:center;font-size:24px}
  h1{font-size:24px;margin:0} .sub{color:var(--mut);margin:0;font-size:14px}
  .steps{display:flex;gap:8px;margin-bottom:20px}
  .step{flex:1;padding:8px 12px;border-radius:10px;background:var(--card);border:1px solid var(--line);color:var(--mut);font-size:13px;text-align:center}
  .step.on{border-color:var(--acc);color:var(--fg);background:#221d40}
  .step.done{color:var(--ok)}
  .hero{border:2px dashed var(--line);border-radius:18px;padding:44px 20px;text-align:center;cursor:pointer;background:var(--card);transition:.15s}
  .hero:hover{border-color:var(--acc)}
  .hero .big{font-size:44px} .hero b{display:block;font-size:18px;margin:6px 0 2px} .hero span{color:var(--mut);font-size:14px}
  .hero .btns{margin-top:16px;display:flex;gap:10px;justify-content:center;flex-wrap:wrap}
  .btn{border:1px solid var(--line);background:var(--card2);color:var(--fg);padding:9px 16px;border-radius:10px;font:600 14px inherit;cursor:pointer}
  .btn:hover{border-color:var(--acc)}
  .btn.primary{background:var(--acc);border-color:var(--acc);color:#fff}
  .btn.green{background:var(--ok);border-color:var(--ok);color:#062312}
  .btn:disabled{opacity:.4;cursor:not-allowed}
  input[type=file]{display:none}
  .card{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:18px;margin-top:16px}
  .card h2{font-size:15px;margin:0 0 12px;display:flex;justify-content:space-between;align-items:center}
  .card h2 small{color:var(--mut);font-weight:400}
  .empty{color:var(--mut);font-size:14px;padding:14px;text-align:center;border:1px dashed var(--line);border-radius:10px;cursor:pointer}
  .empty:hover{border-color:var(--acc);color:var(--fg)}
  .music{display:flex;align-items:center;gap:14px;background:var(--card2);border-radius:12px;padding:12px}
  .music .ic{font-size:26px} .music .meta{flex:1;min-width:0}
  .music .name{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-weight:600}
  .music audio{width:100%;height:34px;margin-top:6px}
  .x{background:none;border:0;color:var(--mut);font-size:18px;cursor:pointer;padding:4px 8px;border-radius:8px}
  .x:hover{color:var(--bad);background:#2a1a1f}
  .grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(170px,1fr));gap:12px}
  .clip{background:var(--card2);border-radius:12px;overflow:hidden;border:2px solid transparent;cursor:grab;position:relative}
  .clip.dragging{opacity:.4} .clip.target{border-color:var(--acc)}
  .clip video{width:100%;aspect-ratio:16/9;object-fit:cover;background:#000;display:block}
  .clip .info{padding:7px 10px;font-size:12.5px;display:flex;justify-content:space-between;gap:6px}
  .clip .info span:first-child{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .clip .num{position:absolute;top:6px;left:6px;background:#000a;border-radius:6px;padding:1px 7px;font-size:12px}
  .clip .x{position:absolute;top:2px;right:2px;background:#000a}
  .add{display:grid;place-items:center;border:2px dashed var(--line);border-radius:12px;color:var(--mut);cursor:pointer;min-height:120px;font-size:14px}
  .add:hover{border-color:var(--acc);color:var(--fg)}
  .summary{margin-top:14px;padding:12px 14px;border-radius:12px;background:#1a2a22;color:#bff0d2;font-size:14px;display:none}
  .opts{display:flex;gap:18px;flex-wrap:wrap;align-items:center}
  label.opt{display:flex;gap:8px;align-items:center;color:var(--mut);font-size:14px}
  select{background:var(--card2);color:var(--fg);border:1px solid var(--line);border-radius:8px;padding:7px 10px;font:inherit}
  .go{width:100%;margin-top:18px;padding:15px;font-size:16px;border-radius:14px}
  .bar{height:10px;background:var(--card2);border-radius:6px;overflow:hidden;margin:6px 0 10px}
  .bar div{height:100%;width:0;background:linear-gradient(90deg,var(--acc),#ff6bcb);transition:width .3s}
  #status{color:var(--mut);font-size:14px;white-space:pre-wrap}
  .err{color:var(--bad)!important}
  #preview video{width:100%;max-height:70vh;border-radius:12px;background:#000;display:block}
  .actions{display:flex;gap:10px;margin-top:14px;flex-wrap:wrap}
  .actions .btn{flex:1;padding:13px;font-size:15px}
  .overlay{position:fixed;inset:0;background:#0d0f14e6;border:4px dashed var(--acc);display:none;place-items:center;z-index:9;font-size:22px;text-align:center}
  .overlay.on{display:grid}
  .hidden{display:none!important}
</style></head><body>
<div class="overlay" id="overlay"><div><div style="font-size:60px">⬇</div>Drop music and video clips anywhere<br><small style="color:var(--mut)">Audio files become the music, video files become clips</small></div></div>
<main>
<header><div class="logo">🎬</div><div><h1>Music Video Merger</h1>
<p class="sub">Clip sound is muted. Clips repeat until your song ends.</p></div></header>

<div class="steps"><div class="step on" id="s1">1 · Add files</div><div class="step" id="s2">2 · Create</div><div class="step" id="s3">3 · Preview &amp; download</div></div>

<section id="editor">
  <div class="hero" id="hero">
    <div class="big">⬇</div><b>Drag &amp; drop your music and video clips here</b>
    <span>Drop them all at once — audio goes to Music, videos go to Clips</span>
    <div class="btns"><button class="btn" id="pickMusic">🎵 Choose music</button><button class="btn" id="pickClips">🎞 Choose clips</button></div>
  </div>
  <input type="file" id="mfile" accept="audio/*,.mp3,.wav,.m4a,.aac,.flac,.ogg">
  <input type="file" id="vfile" accept="video/*,.mp4,.mov,.m4v,.mkv,.avi,.webm" multiple>

  <div class="card"><h2>🎵 Music <small id="mdur"></small></h2><div id="mbox"></div></div>
  <div class="card"><h2>🎞 Video clips <small id="vdur"></small></h2>
    <div class="grid" id="grid"></div>
    <div class="summary" id="summary"></div></div>

  <div class="card"><h2>⚙️ Options</h2>
    <div class="opts">
      <label class="opt">Size <select id="res">
        <option value="auto">Same as first clip</option>
        <option value="1080p">1920×1080 landscape</option>
        <option value="720p">1280×720 landscape</option>
        <option value="vertical">1080×1920 vertical (Reels/Shorts)</option>
        <option value="square">1080×1080 square</option></select></label>
      <label class="opt"><input type="checkbox" id="shuffle"> Shuffle clip order</label>
      <label class="opt"><input type="checkbox" id="fade" checked> Fade in/out</label>
    </div></div>
  <button class="btn primary go" id="go" disabled>Create merged video</button>
</section>

<section class="card hidden" id="working">
  <h2>⏳ Creating your video…</h2>
  <div class="bar"><div id="fill"></div></div>
  <div id="status"></div>
  <div class="actions hidden" id="errActions"><button class="btn" id="back1">← Back to edit</button></div>
</section>

<section class="card hidden" id="result">
  <h2>✅ Preview your video <small id="rinfo"></small></h2>
  <div id="preview"></div>
  <div class="actions">
    <button class="btn" id="back2">← Edit &amp; remake</button>
    <a class="btn green" id="dl" style="text-align:center;text-decoration:none">⬇ Download video</a>
    <button class="btn" id="fresh">✚ Start new</button>
  </div>
</section>
</main>

<script>
const $=id=>document.getElementById(id);
let music=null, clips=[];   // {file,url,dur}
const fmt=s=>{s=Math.round(s||0);return Math.floor(s/60)+":"+String(s%60).padStart(2,"0")};
const isAudio=f=>f.type.startsWith("audio/")||/\.(mp3|wav|m4a|aac|flac|ogg|wma)$/i.test(f.name);
const isVideo=f=>f.type.startsWith("video/")||/\.(mp4|mov|m4v|mkv|avi|webm|3gp)$/i.test(f.name);
function esc(s){return s.replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]))}

function getDur(url,tag){return new Promise(r=>{const m=document.createElement(tag);m.preload="metadata";
  m.onloadedmetadata=()=>r(isFinite(m.duration)?m.duration:0);m.onerror=()=>r(0);m.src=url;});}

async function addFiles(files){
  for(const f of files){
    if(isAudio(f)){ if(music) URL.revokeObjectURL(music.url);
      const url=URL.createObjectURL(f); music={file:f,url,dur:await getDur(url,"audio")}; }
    else if(isVideo(f)){ const url=URL.createObjectURL(f); clips.push({file:f,url,dur:await getDur(url,"video")}); }
  }
  render();
}

function render(){
  $("mbox").innerHTML = music
    ? `<div class="music"><div class="ic">🎵</div><div class="meta"><div class="name">${esc(music.file.name)}</div>
       <audio controls src="${music.url}"></audio></div><button class="x" title="Remove" onclick="removeMusic()">✕</button></div>`
    : `<div class="empty" onclick="$('mfile').click()">No music yet — drop an audio file or click to choose</div>`;
  $("mdur").textContent = music ? "Length "+fmt(music.dur) : "";
  const g=$("grid"); g.innerHTML="";
  clips.forEach((c,i)=>{
    const d=document.createElement("div"); d.className="clip"; d.draggable=true; d.dataset.i=i;
    d.innerHTML=`<span class="num">${i+1}</span><button class="x" title="Remove">✕</button>
      <video src="${c.url}#t=0.5" muted loop playsinline preload="metadata"></video>
      <div class="info"><span>${esc(c.file.name)}</span><span>${fmt(c.dur)}</span></div>`;
    const v=d.querySelector("video");
    d.onmouseenter=()=>v.play().catch(()=>{}); d.onmouseleave=()=>{v.pause()};
    d.querySelector(".x").onclick=e=>{e.stopPropagation();URL.revokeObjectURL(c.url);clips.splice(i,1);render()};
    d.ondragstart=e=>{dragFrom=i;d.classList.add("dragging");e.dataTransfer.effectAllowed="move";e.dataTransfer.setData("text/plain","clip")};
    d.ondragend=()=>{dragFrom=null;render()};
    d.ondragover=e=>{if(dragFrom!==null){e.preventDefault();d.classList.add("target")}};
    d.ondragleave=()=>d.classList.remove("target");
    d.ondrop=e=>{if(dragFrom===null)return;e.preventDefault();e.stopPropagation();
      const [m]=clips.splice(dragFrom,1);clips.splice(i,0,m);dragFrom=null;render()};
    g.appendChild(d);
  });
  const add=document.createElement("div"); add.className="add"; add.textContent= clips.length?"＋ Add more clips":"＋ Drop or choose video clips";
  add.onclick=()=>$("vfile").click(); g.appendChild(add);
  const tot=clips.reduce((a,c)=>a+c.dur,0);
  $("vdur").textContent = clips.length ? `${clips.length} clip${clips.length>1?"s":""} · ${fmt(tot)} total · drag to reorder` : "";
  const s=$("summary");
  if(music&&clips.length&&tot>0&&music.dur>0){ s.style.display="block";
    s.textContent=`Your clips (${fmt(tot)}) will play about ${(music.dur/tot).toFixed(1)}× to fill the ${fmt(music.dur)} song. Final video: ${fmt(music.dur)}.`;}
  else s.style.display="none";
  $("go").disabled=!(music&&clips.length);
  $("s1").className="step on"+(music&&clips.length?" done":"");
}
let dragFrom=null;
function removeMusic(){URL.revokeObjectURL(music.url);music=null;render()}

// pickers
$("pickMusic").onclick=e=>{e.stopPropagation();$("mfile").click()};
$("pickClips").onclick=e=>{e.stopPropagation();$("vfile").click()};
$("hero").onclick=()=>$("vfile").click();
$("mfile").onchange=e=>{addFiles([...e.target.files]);e.target.value=""};
$("vfile").onchange=e=>{addFiles([...e.target.files]);e.target.value=""};

// drop anywhere on the window
let depth=0; const ov=$("overlay");
const hasFiles=e=>[...(e.dataTransfer?.types||[])].includes("Files");
addEventListener("dragenter",e=>{if(!hasFiles(e))return;e.preventDefault();depth++;ov.classList.add("on")});
addEventListener("dragleave",e=>{if(!hasFiles(e))return;if(--depth<=0){depth=0;ov.classList.remove("on")}});
addEventListener("dragover",e=>{if(hasFiles(e))e.preventDefault()});
addEventListener("drop",e=>{if(!hasFiles(e))return;e.preventDefault();depth=0;ov.classList.remove("on");
  if($("editor").classList.contains("hidden"))return; addFiles([...e.dataTransfer.files])});

function show(view){
  for(const v of ["editor","working","result"]) $(v).classList.toggle("hidden",v!==view);
  $("s1").className="step"+(view==="editor"?" on":" done");
  $("s2").className="step"+(view==="working"?" on":view==="result"?" done":"");
  $("s3").className="step"+(view==="result"?" on":"");
  scrollTo({top:0,behavior:"smooth"});
}

async function upload(file){
  const r=await fetch("/upload?name="+encodeURIComponent(file.name),{method:"POST",body:file});
  if(!r.ok) throw new Error("Could not load "+file.name);
  return (await r.json()).path;
}
$("go").onclick=async()=>{
  show("working"); $("errActions").classList.add("hidden");
  const st=$("status"); st.className=""; $("fill").style.width="0";
  try{
    const all=[music.file,...clips.map(c=>c.file)], paths=[];
    for(let i=0;i<all.length;i++){ st.textContent=`Loading file ${i+1} of ${all.length}: ${all[i].name}`;
      $("fill").style.width=(5*i/all.length)+"%"; paths.push(await upload(all[i])); }
    const r=await fetch("/start",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({music:paths[0],clips:paths.slice(1),resolution:$("res").value,
        shuffle:$("shuffle").checked,fade:$("fade").checked})});
    const j=await r.json(); if(!j.job) throw new Error(j.error||"Could not start");
    poll(j.job);
  }catch(e){ fail(e.message) }
};
function fail(msg){ $("status").textContent=msg; $("status").className="err"; $("errActions").classList.remove("hidden"); }
async function poll(job){
  const j=await (await fetch("/status?job="+job)).json();
  $("fill").style.width=j.pct+"%"; $("status").textContent=j.msg;
  if(j.status==="running") return setTimeout(()=>poll(job),600);
  if(j.status==="error") return fail(j.msg);
  const base=music.file.name.replace(/\.[^.]+$/,"").replace(/[^\w\- ]+/g,"").trim()||"merged";
  $("preview").innerHTML=`<video controls autoplay src="/file?job=${job}"></video>`;
  $("dl").href=`/file?job=${job}&dl=1&name=${encodeURIComponent(base+" - video.mp4")}`;
  $("rinfo").textContent=`${fmt(music.dur)} · ${j.size||""}`;
  show("result");
}
$("back1").onclick=()=>show("editor");
$("back2").onclick=()=>{$("preview").innerHTML="";show("editor")};
$("fresh").onclick=()=>{$("preview").innerHTML="";if(music)URL.revokeObjectURL(music.url);clips.forEach(c=>URL.revokeObjectURL(c.url));
  music=null;clips=[];render();show("editor")};
render();
</script></body></html>"""


LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "merger_log.txt")


def log(msg):
    line = time.strftime("%H:%M:%S ") + msg
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        import traceback
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            return   # the browser stopped a download/preview early: harmless
        log("Request error:\n" + traceback.format_exc())


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path == "/":
            data = PAGE.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif u.path == "/status":
            job = JOBS.get(q.get("job"))
            self._json(job or {"status": "error", "pct": 0, "msg": "Unknown job"})
        elif u.path == "/file":
            job = JOBS.get(q.get("job"))
            if not job or job["status"] != "done":
                return self._json({"error": "not ready"}, 404)
            self._send_file(job["output"], download=bool(q.get("dl")), name=q.get("name"))
        else:
            self._json({"error": "not found"}, 404)

    def _send_file(self, path, download, name=None):
        size = os.path.getsize(path)
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            a, _, b = rng[6:].split(",")[0].strip().partition("-")
            try:
                if a:
                    start, end = int(a), min(int(b) if b else size - 1, size - 1)
                else:                                   # "bytes=-500" = last 500 bytes
                    start, end = max(size - int(b), 0), size - 1
            except ValueError:
                start, end = 0, size - 1
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if download:
            self.send_header("Content-Disposition",
                             f'attachment; filename="{safe_name(name or os.path.basename(path))}"')
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            left = end - start + 1
            try:
                while left > 0:
                    chunk = f.read(min(1 << 20, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def do_POST(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        length = int(self.headers.get("Content-Length", 0))
        if u.path == "/upload":
            name = os.path.basename(unquote(q.get("name", "file"))) or "file"
            path = os.path.join(UPLOAD_DIR, f"{uuid.uuid4().hex[:8]}_{name}")
            with open(path, "wb") as f:
                left = length
                while left > 0:
                    chunk = self.rfile.read(min(1 << 20, left))
                    if not chunk:
                        break
                    f.write(chunk)
                    left -= len(chunk)
            self._json({"path": path})
        elif u.path == "/start":
            body = json.loads(self.rfile.read(length) or b"{}")
            ok = lambda p: os.path.dirname(os.path.abspath(p)) == UPLOAD_DIR
            if not ok(body.get("music", "")) or not all(ok(c) for c in body.get("clips", [])):
                return self._json({"error": "bad paths"}, 400)
            job_id = uuid.uuid4().hex[:10]
            JOBS[job_id] = {"status": "running", "pct": 0, "msg": "Starting…", "output": None}
            threading.Thread(target=self._work, args=(job_id, body), daemon=True).start()
            self._json({"job": job_id})
        else:
            self._json({"error": "not found"}, 404)

    @staticmethod
    def _work(job_id, body):
        job = JOBS[job_id]

        def prog(pct, msg):
            job["pct"], job["msg"] = pct, msg

        out = os.path.join(OUTPUT_DIR, f"merged_{time.strftime('%Y%m%d_%H%M%S')}.mp4")
        try:
            merge(body["music"], body["clips"], out,
                  resolution=body.get("resolution", "auto"),
                  shuffle=bool(body.get("shuffle")), fade=bool(body.get("fade", True)),
                  progress=prog)
            job.update(status="done", output=out, pct=100,
                       size=f"{os.path.getsize(out) / 1048576:.1f} MB")
        except Exception as e:
            import traceback
            log("Merge failed:\n" + traceback.format_exc())
            job.update(status="error", msg=str(e))


def safe_name(n):
    n = "".join(c for c in os.path.basename(n) if c.isalnum() or c in " ._-()")
    return (n or "merged_video") if n.lower().endswith(".mp4") else (n or "merged_video") + ".mp4"


def serve(port, open_browser=True):
    srv = None
    for p in [port] + list(range(port + 1, port + 50)) + [0]:   # skip ports already in use
        try:
            srv = Server(("127.0.0.1", p), Handler)
            break
        except OSError:
            continue
    url = f"http://127.0.0.1:{srv.server_address[1]}/"
    log(f"Music Video Merger is running at {url}  (python {sys.version.split()[0]}, ffmpeg {FFMPEG})")
    print("Preview your video in the page, then click Download to save it.")
    print("Press Ctrl+C to stop.")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log("Stopped (Ctrl+C).")
    except BaseException:
        import traceback
        log("SERVER CRASHED:\n" + traceback.format_exc())
        raise
    finally:
        shutil.rmtree(UPLOAD_DIR, ignore_errors=True)
        shutil.rmtree(OUTPUT_DIR, ignore_errors=True)


# --------------------------------------------------------------------------- #
def main():
    ap = argparse.ArgumentParser(description="Loop muted video clips under a music track.")
    ap.add_argument("--music", help="music file")
    ap.add_argument("--clips", nargs="+", help="one or more video clips")
    ap.add_argument("-o", "--output", help="output .mp4 (command-line mode)")
    ap.add_argument("--resolution", default="auto", choices=list(RESOLUTIONS))
    ap.add_argument("--shuffle", action="store_true", help="shuffle clip order each loop")
    ap.add_argument("--no-fade", action="store_true", help="no fade in/out")
    ap.add_argument("--port", type=int, default=8765, help="port for the browser app")
    ap.add_argument("--outdir", default=DEFAULT_OUTPUT_DIR, help="command-line mode: folder for output")
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()

    if not FFMPEG or not FFPROBE:
        print("ffmpeg is not installed. Install it with:  brew install ffmpeg")
        sys.exit(1)
    if a.music or a.clips:
        if not (a.music and a.clips):
            ap.error("command-line mode needs both --music and --clips")
        out = a.output or os.path.join(a.outdir, f"merged_{time.strftime('%Y%m%d_%H%M%S')}.mp4")
        merge(a.music, a.clips, out, resolution=a.resolution, shuffle=a.shuffle,
              fade=not a.no_fade, progress=lambda p, m: print(f"[{p:3d}%] {m}", flush=True))
        print("Saved:", out)
    else:
        serve(a.port, open_browser=not a.no_browser)


if __name__ == "__main__":
    main()
