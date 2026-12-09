"""Video -> transcript -> Burmese translation -> subtitles burned into video.
Run:  uvicorn app:app --host 0.0.0.0 --port 8000
Needs: ffmpeg installed, GEMINI_API_KEY set, Noto Sans Myanmar font installed.
"""
import json, os, re, subprocess, threading, uuid
from pathlib import Path

from google import genai
from google.genai import types
from fastapi import FastAPI, Form, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

DATA = Path("jobs"); DATA.mkdir(exist_ok=True)
MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
CHUNK = 300  # seconds per audio chunk (keeps timestamps accurate)
app = FastAPI()
jobs: dict = {}


def ts(t: float) -> str:
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3600000); m, ms = divmod(ms, 60000); s, ms = divmod(ms, 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


def write_srt(segs, path: Path):
    with open(path, "w", encoding="utf-8") as f:
        for i, s in enumerate(segs, 1):
            f.write(f"{i}\n{ts(s['start'])} --> {ts(s['end'])}\n{s['text']}\n\n")


def ask_gemini(client, data: bytes, glossary: str, style: str):
    prompt = (
        "Listen to this audio. Transcribe the speech and translate it into natural spoken Burmese "
        f"(Myanmar Unicode). Style: {style}. Split into short subtitle segments of 2-6 seconds. "
        "Return ONLY a JSON array of objects with keys: start (seconds from the start of THIS audio, number), "
        "end (number), original (transcribed text), burmese (Burmese translation). "
        "Skip music/silence. If there is no speech return []."
        + (f"\nGlossary (keep these names/terms consistent):\n{glossary}" if glossary.strip() else "")
    )
    last = None
    for _ in range(3):
        try:
            r = client.models.generate_content(
                model=MODEL,
                contents=[types.Part.from_bytes(data=data, mime_type="audio/mpeg"), prompt],
                config=types.GenerateContentConfig(response_mime_type="application/json"),
            )
            return json.loads(r.text)
        except Exception as e:
            last = e
    raise RuntimeError(f"Gemini error: {last}")


def run(job_id: str, video: Path, glossary: str, style: str, burn: bool):
    j = jobs[job_id]; d = video.parent
    try:
        client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
        j.update(step="အသံထုတ်နေသည်", pct=5)
        subprocess.run(["ffmpeg", "-y", "-i", video.name, "-vn", "-ac", "1", "-ar", "16000",
                        "-c:a", "libmp3lame", "-b:a", "32k", "-f", "segment", "-segment_time", str(CHUNK),
                        "-reset_timestamps", "1", "chunk_%03d.mp3"],
                       cwd=d, check=True, capture_output=True)
        chunks = sorted(d.glob("chunk_*.mp3"))
        orig, mm = [], []
        for n, c in enumerate(chunks):
            j.update(step=f"စာသားထုတ် + မြန်မာလိုပြန်နေသည် ({n + 1}/{len(chunks)})",
                     pct=10 + int(60 * n / len(chunks)))
            for it in ask_gemini(client, c.read_bytes(), glossary, style):
                st = CHUNK * n + float(it["start"])
                en = max(CHUNK * n + float(it["end"]), st + 0.5)
                orig.append({"start": st, "end": en, "text": str(it.get("original", "")).strip()})
                mm.append({"start": st, "end": en, "text": str(it.get("burmese", "")).strip()})
        if not mm:
            raise RuntimeError("အသံထဲမှာ စကားပြောသံ မတွေ့ပါ")
        write_srt(orig, d / "original.srt")
        write_srt(mm, d / "burmese.srt")
        files = {"original_srt": "original.srt", "burmese_srt": "burmese.srt"}
        if burn:
            j.update(step="ဗီဒီယိုထဲ စာတန်းထည့်နေသည်", pct=75)
            vf = "scale=-2:'min(720,ih)',subtitles=burmese.srt:force_style='FontName=Noto Sans Myanmar,FontSize=16,Outline=2,MarginV=25'"
            subprocess.run(["ffmpeg", "-y", "-i", video.name, "-vf", vf, "-c:v", "libx264", "-preset", "ultrafast",
                            "-crf", "28", "-threads", "1", "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart",
                            "output.mp4"],
                           cwd=d, check=True, capture_output=True)
            files["video"] = "output.mp4"
        j.update(step="ပြီးပါပြီ", pct=100, done=True, files=files)
    except subprocess.CalledProcessError as e:
        j.update(error=(e.stderr or b"").decode(errors="ignore")[-400:] or "ffmpeg error", done=True)
    except Exception as e:
        j.update(error=str(e), done=True)


@app.post("/api/start")
async def start(file: UploadFile, glossary: str = Form(""), style: str = Form("conversational"),
                burn: bool = Form(True)):
    job_id = uuid.uuid4().hex[:10]
    d = DATA / job_id; d.mkdir()
    video = d / ("input" + Path(file.filename or "v.mp4").suffix)
    with open(video, "wb") as f:
        while chunk := await file.read(1 << 20):
            f.write(chunk)
    jobs[job_id] = {"step": "စတင်နေသည်", "pct": 0, "done": False}
    threading.Thread(target=run, args=(job_id, video, glossary, style, burn), daemon=True).start()
    return {"id": job_id}


@app.get("/api/status/{job_id}")
def status(job_id: str):
    return jobs.get(job_id) or JSONResponse({"error": "Server restart ဖြစ်သွားပါတယ် (memory ပြည့်နိုင်တယ်)။ ဗီဒီယိုတိုတိုနဲ့ ပြန်စမ်းပါ", "done": True})


@app.get("/api/file/{job_id}/{name}")
def get_file(job_id: str, name: str):
    if name not in {"original.srt", "burmese.srt", "output.mp4"} or not re.fullmatch(r"[0-9a-f]{10}", job_id):
        return JSONResponse({"error": "bad request"}, 400)
    return FileResponse(DATA / job_id / name, filename=name)


PAGE = """<!doctype html><html lang="my"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Myanmar Subtitle Tool</title>
<style>
body{font-family:system-ui,'Noto Sans Myanmar',sans-serif;max-width:560px;margin:0 auto;padding:20px;line-height:1.6;color:#1c1b22}
h1{font-size:22px}label{display:block;margin:14px 0 4px;font-weight:600}
input[type=file],textarea,select{width:100%;padding:10px;border:1px solid #bbb;border-radius:8px;font:inherit;box-sizing:border-box}
button{margin-top:18px;width:100%;padding:14px;border:0;border-radius:8px;background:#2b4acb;color:#fff;font-size:17px}
button:disabled{opacity:.5}.bar{height:10px;background:#e3e3ea;border-radius:5px;margin-top:16px;overflow:hidden}
.bar i{display:block;height:100%;width:0;background:#2b4acb;transition:width .4s}
a.dl{display:block;margin-top:10px;padding:12px;border:1px solid #2b4acb;border-radius:8px;text-align:center;color:#2b4acb;text-decoration:none}
#err{color:#b00020}</style></head><body>
<h1>ဗီဒီယို → မြန်မာ စာတန်း</h1>
<label>ဗီဒီယိုဖိုင်</label><input type="file" id="f" accept="video/*,audio/*">
<label>စတိုင်</label><select id="style">
<option value="conversational">ပုံမှန်စကားပြော</option>
<option value="movie recap narration, lively">ရုပ်ရှင် recap စတိုင်</option>
<option value="formal and precise">ပုံစံတကျ</option></select>
<label>နာမည်စာရင်း (Glossary) – မဖြစ်မနေမလို</label>
<textarea id="g" rows="3" placeholder="John = ဂျွန်&#10;Dragon Gate = နဂါးတံခါး"></textarea>
<label style="font-weight:400"><input type="checkbox" id="burn" checked> ဗီဒီယိုထဲ စာတန်းထည့်မယ်</label>
<button id="go">စတင်မယ်</button>
<div class="bar"><i id="p"></i></div><p id="s"></p><p id="err"></p><div id="out"></div>
<script>
const $=id=>document.getElementById(id);
$('go').onclick=async()=>{
 if(!$('f').files[0]){$('err').textContent='ဖိုင်အရင်ရွေးပါ';return}
 $('err').textContent='';$('out').innerHTML='';$('go').disabled=true;$('s').textContent='တင်နေသည်...';
 const fd=new FormData();fd.append('file',$('f').files[0]);fd.append('glossary',$('g').value);
 fd.append('style',$('style').value);fd.append('burn',$('burn').checked);
 const {id}=await (await fetch('/api/start',{method:'POST',body:fd})).json();
 const t=setInterval(async()=>{
  const j=await (await fetch('/api/status/'+id)).json();
  $('p').style.width=(j.pct||0)+'%';$('s').textContent=j.step||'';
  if(j.done){clearInterval(t);$('go').disabled=false;
   if(j.error){$('err').textContent='Error: '+j.error;return}
   const L={video:'ဗီဒီယို (စာတန်းပါ) ဒေါင်းမယ်',burmese_srt:'မြန်မာ .srt',original_srt:'မူရင်း .srt'};
   $('out').innerHTML=Object.entries(j.files).map(([k,v])=>`<a class="dl" href="/api/file/${id}/${v}">${L[k]}</a>`).join('');}
 },1500);};
</script></body></html>"""


@app.get("/", response_class=HTMLResponse)
def index():
    return PAGE
