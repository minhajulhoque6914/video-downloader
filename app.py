#!/usr/bin/env python3
"""
Video Downloader — web version (cloud hosted, works on Mac/Windows/mobile).

Paste a URL from YouTube, Facebook, Instagram, TikTok, X, or any site
yt-dlp supports, pick a quality, download. No install needed for users.

Run:  uvicorn app:app --host 0.0.0.0 --port $PORT   (default 7860)
"""

import os
import re
import shutil
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel
from starlette.background import BackgroundTask

app = FastAPI(title="Video Downloader")

QUALITIES = ["Best", "1080p", "720p", "480p", "360p", "Audio MP3"]
MAX_DURATION_SECONDS = 3 * 60 * 60          # 3 hours sanity limit
MAX_FILE_BYTES = 2 * 1024 * 1024 * 1024     # 2 GB sanity limit

# One download at a time (free cloud tiers are small); others get a
# friendly "busy" message instead of crashing the server.
download_lock = threading.Lock()


class UrlRequest(BaseModel):
    url: str


class DownloadRequest(BaseModel):
    url: str
    quality: str = "Best"


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def validate_url(url: str) -> str:
    url = (url or "").strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(
            status_code=400,
            detail="সঠিক লিংক দিন (http:// বা https:// দিয়ে শুরু) / "
                   "Please paste a valid link starting with http:// or https://")
    return url


def format_selector(quality: str) -> str:
    if quality == "Best":
        return "bv*+ba/b"
    match = re.match(r"(\d+)p", quality or "")
    if match:
        h = match.group(1)
        return f"bv*[height<={h}]+ba/b[height<={h}]"
    return "bv*+ba/b"


def friendly_error(exc: Exception) -> str:
    text = str(exc)
    low = text.lower()
    if "private" in low:
        return "এই ভিডিওটি private, ডাউনলোড করা যাবে না। / This video is private."
    if "sign in" in low or "login" in low or "cookies" in low:
        return ("এই ভিডিওতে লগইন লাগবে, public লিংক চেষ্টা করুন। / "
                "This video needs a login; try a public link.")
    if "unavailable" in low or "not available" in low:
        return ("ভিডিওটি পাওয়া যাচ্ছে না (মুছে ফেলা বা region-blocked)। / "
                "Video unavailable (removed or region-blocked).")
    if "unsupported url" in low:
        return "এই লিংক সাপোর্ট করে না। / This link is not supported."
    if "timed out" in low or "network" in low or "unable to download" in low:
        return ("নেটওয়ার্ক সমস্যা, আবার চেষ্টা করুন। / "
                "Network problem, please retry.")
    return f"ডাউনলোড ব্যর্থ / Download failed: {text[:300]}"


def base_opts() -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 30,
        # Datacenter IPs (cloud hosting) often fail with the default web
        # client; these clients usually work without a PO token.
        "extractor_args": {
            "youtube": {"player_client": ["mweb", "tv", "web_safari",
                                          "android_vr", "web"]},
        },
    }
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        opts["ffmpeg_location"] = ffmpeg
    return opts


def safe_filename(title: str, ext: str) -> str:
    name = re.sub(r'[\\/:*?"<>|]+', " ", title or "video").strip()
    name = re.sub(r"\s+", " ", name)[:120] or "video"
    return f"{name}.{ext}"


# --------------------------------------------------------------------------
# API
# --------------------------------------------------------------------------

@app.post("/api/info")
def api_info(req: UrlRequest):
    url = validate_url(req.url)
    opts = base_opts()
    opts["skip_download"] = True
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=friendly_error(exc))

    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        if not entries:
            raise HTTPException(status_code=400,
                                detail="প্লেলিস্ট খালি / Playlist is empty.")
        info = entries[0]  # single-video mode: first item only

    duration = info.get("duration")
    if duration and duration > MAX_DURATION_SECONDS:
        raise HTTPException(
            status_code=400,
            detail="ভিডিওটি ৩ ঘণ্টার বেশি লম্বা, এই সার্ভারে ডাউনলোড হবে না। / "
                   "Video is longer than 3 hours; too large for this server.")

    heights = sorted(
        {f.get("height") for f in info.get("formats", []) if f.get("height")},
        reverse=True)
    available = ["Best"] + [f"{h}p" for h in heights
                            if f"{h}p" in QUALITIES] + ["Audio MP3"]

    return {
        "title": info.get("title") or "(untitled)",
        "thumbnail": info.get("thumbnail"),
        "duration": duration,
        "uploader": info.get("uploader"),
        "qualities": available,
    }


@app.post("/api/download")
def api_download(req: DownloadRequest):
    url = validate_url(req.url)
    quality = req.quality if req.quality in QUALITIES else "Best"

    if not download_lock.acquire(blocking=False):
        raise HTTPException(
            status_code=429,
            detail="সার্ভার এখন ব্যস্ত, একটু পরে আবার চেষ্টা করুন। / "
                   "Server is busy with another download, please retry shortly.")

    tmp_dir = tempfile.mkdtemp(prefix="vdl_")
    try:
        opts = base_opts()
        opts["outtmpl"] = os.path.join(tmp_dir, "%(title)s.%(ext)s")
        opts["max_filesize"] = MAX_FILE_BYTES
        if quality == "Audio MP3":
            opts["format"] = "ba/b"
            opts["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "0",
            }]
        else:
            opts["format"] = format_selector(quality)
            opts["merge_output_format"] = "mp4"

        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            if info.get("_type") == "playlist":
                entries = [e for e in (info.get("entries") or []) if e]
                info = entries[0] if entries else info
            title = info.get("title") or "video"

        files = [p for p in Path(tmp_dir).iterdir() if p.is_file()]
        if not files:
            raise HTTPException(
                status_code=400,
                detail="ফাইল তৈরি হয়নি, আবার চেষ্টা করুন। / "
                       "No file was produced, please retry.")
        file_path = max(files, key=lambda p: p.stat().st_size)
        ext = file_path.suffix.lstrip(".") or "mp4"
        media_type = "audio/mpeg" if ext == "mp3" else "video/mp4"

        def cleanup():
            shutil.rmtree(tmp_dir, ignore_errors=True)
            download_lock.release()

        return FileResponse(
            path=str(file_path),
            media_type=media_type,
            filename=safe_filename(title, ext),
            background=BackgroundTask(cleanup),
        )
    except HTTPException:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        download_lock.release()
        raise
    except Exception as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        download_lock.release()
        raise HTTPException(status_code=400, detail=friendly_error(exc))


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/api/debug-pot")
def debug_pot():
    """Temporary diagnostic: is the bgutil PO-token server up?"""
    import urllib.request
    out = {}
    try:
        with urllib.request.urlopen("http://127.0.0.1:4416/ping",
                                    timeout=10) as resp:
            out["ping_status"] = resp.status
            out["ping_body"] = resp.read().decode("utf-8", "replace")[:500]
    except Exception as exc:  # noqa: BLE001
        out["ping_error"] = f"{type(exc).__name__}: {exc}"
    try:
        out["bgutil_log_tail"] = Path("/tmp/bgutil.log").read_text(
            errors="replace")[-2000:]
    except Exception as exc:  # noqa: BLE001
        out["log_error"] = f"{type(exc).__name__}: {exc}"
    out["yt_dlp_version"] = yt_dlp.version.__version__
    return out


@app.get("/api/debug-yt")
def debug_yt():
    """Temporary diagnostic: verbose yt-dlp extraction log for one video."""
    lines = []

    class Logger:
        def debug(self, msg):
            lines.append(msg)

        def info(self, msg):
            lines.append(msg)

        def warning(self, msg):
            lines.append("WARNING: " + msg)

        def error(self, msg):
            lines.append("ERROR: " + msg)

    opts = base_opts()
    opts.update({"skip_download": True, "verbose": True, "quiet": False,
                 "no_warnings": False, "logger": Logger()})
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(
                "https://www.youtube.com/watch?v=jNQXAC9IVRw",
                download=False)
        result = {"ok": True, "title": info.get("title")}
    except Exception as exc:  # noqa: BLE001
        result = {"ok": False, "error": str(exc)[:500]}
    result["log_tail"] = "\n".join(lines)[-6000:]
    return result


# --------------------------------------------------------------------------
# Frontend (single page, Bengali + English, mobile-friendly)
# --------------------------------------------------------------------------

PAGE = """<!DOCTYPE html>
<html lang="bn">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Video Downloader — ভিডিও ডাউনলোডার</title>
<style>
  * { box-sizing: border-box; }
  body { font-family: system-ui, -apple-system, "Segoe UI", sans-serif;
         margin: 0; background: #0f172a; color: #e2e8f0;
         display: flex; justify-content: center; padding: 24px 14px; }
  .card { width: 100%; max-width: 620px; background: #1e293b;
          border-radius: 16px; padding: 26px 22px;
          box-shadow: 0 10px 40px rgba(0,0,0,.45); }
  h1 { font-size: 24px; margin: 0 0 4px; }
  .sub { color: #94a3b8; font-size: 14px; margin-bottom: 20px; }
  label { display: block; font-size: 14px; margin: 14px 0 6px; }
  input[type=text], select { width: 100%; padding: 12px; font-size: 16px;
    border-radius: 10px; border: 1px solid #334155;
    background: #0f172a; color: #e2e8f0; }
  button { width: 100%; padding: 13px; font-size: 16px; font-weight: 600;
    border: 0; border-radius: 10px; cursor: pointer; margin-top: 14px; }
  #fetchBtn { background: #334155; color: #e2e8f0; }
  #downloadBtn { background: #2563eb; color: #fff; }
  button:disabled { opacity: .55; cursor: wait; }
  #preview { display: none; margin-top: 18px; }
  #thumb { width: 100%; border-radius: 12px; }
  #title { font-size: 16px; font-weight: 600; margin-top: 10px;
           line-height: 1.45; }
  #meta { color: #94a3b8; font-size: 13px; margin-top: 4px; }
  #status { margin-top: 16px; font-size: 14px; line-height: 1.5;
            white-space: pre-wrap; }
  .error { color: #f87171; }
  .ok { color: #4ade80; }
  .spinner { display: none; margin: 16px auto 0; width: 34px; height: 34px;
    border: 4px solid #334155; border-top-color: #2563eb;
    border-radius: 50%; animation: spin 0.9s linear infinite; }
  @keyframes spin { to { transform: rotate(360deg); } }
  .foot { color: #64748b; font-size: 12px; margin-top: 22px;
          text-align: center; }
</style>
</head>
<body>
<div class="card">
  <h1>🎬 Video Downloader</h1>
  <div class="sub">ভিডিও ডাউনলোডার — YouTube, Facebook, Instagram,
    TikTok, X সহ প্রায় সব সাইট থেকে ডাউনলোড করুন। Install লাগবে না।</div>

  <label for="url">ভিডিওর লিংক / Video URL</label>
  <input type="text" id="url" placeholder="https://www.youtube.com/watch?v=..."
         autocomplete="off">
  <button id="fetchBtn" onclick="fetchInfo()">🔍 ভিডিও খুঁজুন / Fetch</button>

  <div id="preview">
    <img id="thumb" alt="">
    <div id="title"></div>
    <div id="meta"></div>
    <label for="quality">কোয়ালিটি / Quality</label>
    <select id="quality"></select>
    <button id="downloadBtn" onclick="downloadVideo()">
      ⬇️ ডাউনলোড করুন / Download</button>
  </div>

  <div class="spinner" id="spinner"></div>
  <div id="status"></div>
  <div class="foot">শুধু নিজের অধিকার আছে এমন ভিডিও ডাউনলোড করুন।<br>
    Only download videos you have the right to save.</div>
</div>

<script>
const $ = id => document.getElementById(id);
function setStatus(msg, cls) {
  const s = $("status"); s.textContent = msg; s.className = cls || "";
}
function busy(on) {
  $("spinner").style.display = on ? "block" : "none";
  $("fetchBtn").disabled = on;
  const d = $("downloadBtn"); if (d) d.disabled = on;
}
function fmtDuration(sec) {
  if (!sec) return "";
  const m = Math.floor(sec / 60), s = sec % 60;
  return m + ":" + String(s).padStart(2, "0");
}
async function fetchInfo() {
  const url = $("url").value.trim();
  if (!url) { setStatus("আগে লিংক দিন / Paste a link first.", "error"); return; }
  busy(true); setStatus("খুঁজছি… / Fetching…");
  try {
    const r = await fetch("/api/info", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({url})
    });
    const data = await r.json();
    if (!r.ok) throw new Error(data.detail || "Error");
    $("thumb").src = data.thumbnail || "";
    $("thumb").style.display = data.thumbnail ? "block" : "none";
    $("title").textContent = data.title;
    $("meta").textContent =
      [data.uploader, fmtDuration(data.duration)].filter(Boolean).join(" • ");
    const q = $("quality"); q.innerHTML = "";
    data.qualities.forEach(x => {
      const o = document.createElement("option");
      o.value = x; o.textContent = x; q.appendChild(o);
    });
    $("preview").style.display = "block";
    setStatus("কোয়ালিটি বেছে ডাউনলোড করুন / Pick a quality and download.", "ok");
  } catch (e) {
    $("preview").style.display = "none";
    setStatus(e.message, "error");
  } finally { busy(false); }
}
async function downloadVideo() {
  const url = $("url").value.trim();
  const quality = $("quality").value;
  busy(true);
  setStatus("ডাউনলোড হচ্ছে, অপেক্ষা করুন… বড় ভিডিওতে সময় লাগতে পারে।\\n" +
            "Downloading, please wait… large videos take a while.");
  try {
    const r = await fetch("/api/download", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({url, quality})
    });
    if (!r.ok) {
      const data = await r.json().catch(() => ({}));
      throw new Error(data.detail || "Download failed");
    }
    const blob = await r.blob();
    const disp = r.headers.get("Content-Disposition") || "";
    const m = disp.match(/filename\\*=UTF-8''([^;]+)/) ||
              disp.match(/filename="?([^";]+)"?/);
    const name = m ? decodeURIComponent(m[1]) : "video.mp4";
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = name;
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 5000);
    setStatus("✅ ডাউনলোড শেষ / Download complete: " + name, "ok");
  } catch (e) {
    setStatus(e.message, "error");
  } finally { busy(false); }
}
$("url").addEventListener("keydown", e => {
  if (e.key === "Enter") fetchInfo();
});
</script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
def index():
    return PAGE


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", "7860"))
    uvicorn.run(app, host="0.0.0.0", port=port)
