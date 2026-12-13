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
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp
from yt_dlp.utils import download_range_func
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


# --------------------------------------------------------------------------
# Download jobs with progress (polled by the frontend progress bar)
# --------------------------------------------------------------------------

JOBS = {}
JOBS_LOCK = threading.Lock()
JOB_TTL_SECONDS = 30 * 60


def cleanup_jobs():
    now = time.time()
    with JOBS_LOCK:
        stale = [jid for jid, j in JOBS.items()
                 if j["status"] in ("done", "error")
                 and now - j["created"] > JOB_TTL_SECONDS]
        for jid in stale:
            tmp = JOBS[jid].get("tmp_dir")
            if tmp:
                shutil.rmtree(tmp, ignore_errors=True)
            del JOBS[jid]


def new_job():
    cleanup_jobs()
    job_id = uuid.uuid4().hex[:12]
    job = {
        "status": "starting",       # starting|downloading|merging|done|error
        "percent": 0.0,
        "downloaded_bytes": 0,
        "total_bytes": None,
        "speed": None,
        "eta_seconds": None,
        "filename": None,
        "path": None,
        "size_bytes": None,
        "error": None,
        "created": time.time(),
        "tmp_dir": None,
        "file_path": None,
        "media_type": None,
        "segment_index": 1,
        "segment_total": 1,
        "files": None,
    }
    with JOBS_LOCK:
        JOBS[job_id] = job
    return job_id, job


def make_hooks(job, seg_index=1, seg_total=1, completed_bytes=0):
    """yt-dlp progress/postprocessor hooks that update the job dict.
    Video+audio are two streams: bytes are aggregated across streams,
    so percent may step back when the second stream starts (truthful
    overall progress)."""
    streams = {}

    def progress_hook(d):
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            streams[d.get("filename")] = (d.get("downloaded_bytes") or 0,
                                           total)
            downloaded = sum(v[0] for v in streams.values())
            totals = [v[1] for v in streams.values() if v[1]]
            agg_total = sum(totals) if totals else None
            frac = (downloaded / agg_total) if agg_total else 0
            job.update(
                status="downloading",
                percent=((seg_index - 1) + min(frac, 1)) / seg_total * 100
                        if agg_total else None,
                downloaded_bytes=completed_bytes + downloaded,
                total_bytes=(completed_bytes + agg_total)
                            if agg_total else None,
                speed=d.get("speed"),
                eta_seconds=d.get("eta"),
            )
        elif d.get("status") == "finished":
            total = d.get("total_bytes") or d.get("downloaded_bytes")
            streams[d.get("filename")] = (d.get("downloaded_bytes") or 0,
                                           total)
            downloaded = sum(v[0] for v in streams.values())
            totals = [v[1] for v in streams.values() if v[1]]
            agg_total = sum(totals) if totals else None
            frac = (downloaded / agg_total) if agg_total else 0
            job.update(
                downloaded_bytes=completed_bytes + downloaded,
                total_bytes=(completed_bytes + agg_total)
                            if agg_total else None,
                percent=((seg_index - 1) + min(frac, 1)) / seg_total * 100
                        if agg_total else None,
                speed=None,
                eta_seconds=None,
            )

    def postprocessor_hook(d):
        if d.get("status") == "started":
            job.update(status="merging",
                       percent=seg_index / seg_total * 100,
                       speed=None, eta_seconds=0)

    return progress_hook, postprocessor_hook


@app.get("/api/progress/{job_id}")
def api_progress(job_id: str):
    cleanup_jobs()
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if not job:
        raise HTTPException(
            status_code=404,
            detail="ডাউনলোডের তথ্য পাওয়া যাচ্ছে না / Download job not found")
    return {k: job.get(k) for k in (
        "status", "percent", "downloaded_bytes", "total_bytes", "speed",
        "eta_seconds", "filename", "path", "size_bytes", "error",
        "segment_index", "segment_total", "files")}


class UrlRequest(BaseModel):
    url: str


class DownloadRequest(BaseModel):
    url: str
    quality: str = "Best"
    segments: list = []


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
    # Never dump raw yt-dlp errors/paths to the user; log detail server-side.
    print(f"[error] {text[:2000]}", flush=True)
    return ("ডাউনলোড ব্যর্থ, লিংকটি ঠিক আছে কিনা দেখে আবার চেষ্টা করুন। / "
            "Download failed; check the link and try again.")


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
    # Strip path separators, filesystem-hostile chars and control chars,
    # then truncate (~80 chars keeps even 3-byte Bengali well under the
    # 255-byte filename limit).
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]+', " ", title or "video")
    name = re.sub(r"\s+", " ", name).strip(" .")[:80].strip(" .") or "video"
    return f"{name}.{ext}"


def quality_options(info, heights):
    """Dropdown entries with approximate download sizes: best video
    format at each height + best audio (they are merged on download).
    Size omitted when yt-dlp doesn't report it — never guessed, except
    MP3 which can be estimated from duration x audio bitrate."""
    formats = info.get("formats") or []

    def fmt_size(f):
        size = f.get("filesize") or f.get("filesize_approx")
        if not size and f.get("tbr") and info.get("duration"):
            # Some formats (e.g. YouTube premium) report no filesize;
            # bitrate x duration is the standard approximation.
            size = f["tbr"] * 1000 / 8 * info["duration"]
        return size

    def has_video(f):
        return f.get("vcodec") not in (None, "none")

    def has_audio(f):
        return f.get("acodec") not in (None, "none")

    audio_only = [f for f in formats if has_audio(f) and not has_video(f)]
    best_audio = max(audio_only,
                     key=lambda f: f.get("abr") or f.get("tbr") or 0,
                     default=None)
    best_audio_size = fmt_size(best_audio) if best_audio else None

    def size_at_height(h):
        vids = [f for f in formats if has_video(f) and f.get("height") == h]
        if not vids:
            return None
        best = max(vids, key=lambda f: f.get("tbr") or 0)
        size = fmt_size(best)
        if not size:
            return None
        if not has_audio(best):        # video-only: audio merged in
            if not best_audio_size:
                return None
            size += best_audio_size
        return size

    def entry(value, size_bytes):
        if size_bytes:
            mb = size_bytes / 1048576
            mb = round(mb) if mb >= 10 else round(mb, 1)
            return {"label": f"{value} — ~{mb} MB", "value": value,
                    "size_mb": mb}
        return {"label": value, "value": value, "size_mb": None}

    options = [entry("Best", size_at_height(heights[0]) if heights else None)]
    options += [entry(f"{h}p", size_at_height(h)) for h in heights]

    mp3_size = best_audio_size
    if not mp3_size and best_audio and info.get("duration"):
        abr = best_audio.get("abr") or best_audio.get("tbr")
        if abr:
            mp3_size = info["duration"] * abr * 1000 / 8
    options.append(entry("Audio MP3", mp3_size))
    return options


class SegmentError(Exception):
    pass


def validate_segments(raw, duration=None):
    """[(start, end), ...] in seconds; friendly errors on bad input."""
    segs = []
    for item in (raw or [])[:50]:
        try:
            start = float(item.get("start"))
            end = float(item.get("end"))
        except (AttributeError, TypeError, ValueError):
            raise SegmentError(
                "অংশের সময় ঠিকমতো দিন (যেমন 1:30) / "
                "Enter segment times like 1:30")
        if start < 0 or end <= start:
            raise SegmentError(
                "শেষের সময় শুরুর চেয়ে বড় হতে হবে / "
                "End time must be after start time")
        if duration and end > duration + 1:
            raise SegmentError(
                "শেষের সময় ভিডিওর দৈর্ঘ্যের চেয়ে বেশি / "
                "End time is beyond the video duration")
        segs.append((start, min(end, duration) if duration else end))
    return segs


def fmt_clip_time(sec):
    sec = int(round(sec))
    h, m, s = sec // 3600, (sec % 3600) // 60, sec % 60
    return f"{h:02d}-{m:02d}-{s:02d}" if h else f"{m:02d}-{s:02d}"


def clip_filename(title, ext, index, start, end):
    base = safe_filename(title, "x")[:-2][:60].strip(" .") or "video"
    return (f"{base}_clip{index}_{fmt_clip_time(start)}_"
            f"{fmt_clip_time(end)}.{ext}")


def preview_info(info):
    """Playable preview: YouTube embed, else a progressive stream URL
    for HTML5 <video>, else none (thumbnail only)."""
    extractor = (info.get("extractor_key")
                 or info.get("extractor") or "").lower()
    if "youtube" in extractor and info.get("id"):
        return {"type": "youtube",
                "embed_url": "https://www.youtube.com/embed/"
                             f"{info['id']}?enablejsapi=1"}
    cands = [f for f in (info.get("formats") or [])
             if f.get("vcodec") not in (None, "none")
             and f.get("acodec") not in (None, "none")
             and (f.get("url") or "").startswith("http")
             and f.get("protocol") in (None, "http", "https")
             and f.get("ext") == "mp4"]
    if cands:
        under = [f for f in cands if (f.get("height") or 0) <= 720]
        best = max(under or cands, key=lambda f: f.get("height") or 0)
        return {"type": "video", "stream_url": best["url"]}
    return {"type": "none"}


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

    # All actually-available heights (Facebook may expose e.g. 540/640/1280
    # only — filtering to a fixed list left just "Best").
    heights = sorted(
        {f.get("height") for f in info.get("formats", []) if f.get("height") and f.get("vcodec") not in (None, "none")},
        reverse=True)
    available = quality_options(info, heights[:8])

    return {
        "title": info.get("title") or "(untitled)",
        "thumbnail": info.get("thumbnail"),
        "duration": duration,
        "uploader": info.get("uploader"),
        "qualities": available,
        "preview": preview_info(info),
    }


@app.post("/api/download")
def api_download(req: DownloadRequest):
    url = validate_url(req.url)
    quality = req.quality if (req.quality in QUALITIES
                               or re.fullmatch(r"\d+p", req.quality or "")) \
        else "Best"
    try:
        segments = validate_segments(req.segments)
    except SegmentError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    if not download_lock.acquire(blocking=False):
        raise HTTPException(
            status_code=429,
            detail="সার্ভার এখন ব্যস্ত, একটু পরে আবার চেষ্টা করুন। / "
                   "Server is busy with another download, please retry shortly.")

    job_id, job = new_job()
    threading.Thread(target=run_download_job,
                     args=(job, url, quality, segments),
                     daemon=True).start()
    return {"job_id": job_id}


def run_download_job(job, url, quality, segments):
    tmp_dir = tempfile.mkdtemp(prefix="vdl_")
    job["tmp_dir"] = tmp_dir
    try:
        with yt_dlp.YoutubeDL(base_opts()) as ydl:
            info = ydl.extract_info(url, download=False)
        if info.get("_type") == "playlist":
            entries = [e for e in (info.get("entries") or []) if e]
            info = entries[0] if entries else info
        title = info.get("title") or "video"
        if info.get("duration") and \
                info["duration"] > MAX_DURATION_SECONDS:
            raise SegmentError(
                "ভিডিওটি ৩ ঘণ্টার বেশি লম্বা, এই সার্ভারে ডাউনলোড হবে না। / "
                "Video is longer than 3 hours; too large for this server.")
        segments = validate_segments(
            [{"start": s, "end": e} for s, e in segments],
            duration=info.get("duration"))
        units = segments or [(None, None)]
        job["segment_total"] = len(units)

        out_files = []
        internal = []
        completed = 0
        for i, (start, end) in enumerate(units, 1):
            job.update(segment_index=i, status="downloading")
            opts = base_opts()
            opts["outtmpl"] = os.path.join(tmp_dir, f"video{i}.%(ext)s")
            opts["max_filesize"] = MAX_FILE_BYTES
            progress_hook, pp_hook = make_hooks(job, i, len(units), completed)
            opts["progress_hooks"] = [progress_hook]
            opts["postprocessor_hooks"] = [pp_hook]
            if start is not None:
                opts["download_ranges"] = download_range_func(
                    None, [(start, end)])
                opts["force_keyframes_at_cuts"] = True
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
                ydl.extract_info(url, download=True)

            files = [p for p in Path(tmp_dir).glob(f"video{i}.*")
                     if p.is_file()]
            if not files:
                raise RuntimeError("no file produced")
            file_path = max(files, key=lambda p: p.stat().st_size)
            ext = file_path.suffix.lstrip(".") or "mp4"
            size = file_path.stat().st_size
            completed += size
            name = (clip_filename(title, ext, i, start, end)
                    if start is not None else safe_filename(title, ext))
            out_files.append({"filename": name, "size_bytes": size,
                              "index": i})
            internal.append({
                "file_path": str(file_path), "filename": name,
                "media_type": "audio/mpeg" if ext == "mp3" else "video/mp4",
            })

        # Files stay in tmp_dir until fetched via /api/file/{job_id}/{i}
        # (cleanup when all served, or by job TTL).
        job.update(status="done", percent=100.0,
                   downloaded_bytes=completed, total_bytes=completed,
                   speed=None, eta_seconds=0, files=out_files,
                   filename=out_files[0]["filename"],
                   size_bytes=out_files[0]["size_bytes"],
                   file_path=internal[0]["file_path"],
                   media_type=internal[0]["media_type"],
                   _files=internal, _served=set())
    except SegmentError as exc:
        job.update(status="error", error=str(exc),
                   speed=None, eta_seconds=None)
        shutil.rmtree(tmp_dir, ignore_errors=True)
    except Exception as exc:
        job.update(status="error", error=friendly_error(exc),
                   speed=None, eta_seconds=None)
        shutil.rmtree(tmp_dir, ignore_errors=True)
    finally:
        download_lock.release()


@app.get("/api/file/{job_id}")
@app.get("/api/file/{job_id}/{index}")
def api_file(job_id: str, index: int = 1):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    internal = (job or {}).get("_files") or []
    if not job or job["status"] != "done" or not (1 <= index <= len(internal)) \
            or not Path(internal[index - 1]["file_path"]).is_file():
        raise HTTPException(
            status_code=404,
            detail="ফাইল তৈরি হয়নি বা মেয়াদ শেষ / "
                   "File not ready or expired, please download again.")
    entry = internal[index - 1]

    def cleanup():
        job["_served"].add(index)
        if len(job["_served"]) >= len(internal):
            shutil.rmtree(job.get("tmp_dir"), ignore_errors=True)
            with JOBS_LOCK:
                JOBS.pop(job_id, None)

    return FileResponse(
        path=entry["file_path"],
        media_type=entry["media_type"],
        filename=entry["filename"],
        background=BackgroundTask(cleanup),
    )


@app.get("/health")
def health():
    return {"ok": True}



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
  #progressWrap { display: none; margin-top: 18px; }
  #progressBarOuter { height: 16px; background: #0f172a;
    border: 1px solid #334155; border-radius: 999px; overflow: hidden; }
  #progressBar { height: 100%; width: 0%; background: #2563eb;
    border-radius: 999px; transition: width .4s ease; }
  #progressText { margin-top: 8px; font-size: 14px; color: #cbd5e1;
    line-height: 1.5; }
  #playerWrap { display: none; margin-top: 18px; }
  #playerWrap iframe, #playerWrap video { width: 100%; aspect-ratio: 16/9;
    border: 0; border-radius: 12px; background: #000; }
  #previewNote { color: #94a3b8; font-size: 13px; margin-top: 6px; }
  #segmentBox { margin-top: 18px; border-top: 1px solid #334155;
    padding-top: 6px; }
  .segRow { display: flex; gap: 8px; margin-top: 8px; }
  .segRow input { flex: 1; }
  .smallBtn { width: auto; margin-top: 0; padding: 12px 10px;
    font-size: 13px; background: #334155; color: #e2e8f0; white-space: nowrap; }
  #addSegBtn { background: #334155; color: #e2e8f0; }
  #segmentList { list-style: none; padding: 0; margin: 12px 0 0; }
  #segmentList li { display: flex; justify-content: space-between;
    align-items: center; background: #0f172a; border: 1px solid #334155;
    border-radius: 10px; padding: 10px 12px; margin-top: 8px; font-size: 14px; }
  #segmentList button { width: auto; margin: 0; padding: 4px 10px;
    background: transparent; color: #f87171; font-size: 16px; }
  .hint { color: #94a3b8; font-size: 13px; margin-top: 8px; }
  #clipLinks a { display: block; margin-top: 10px; padding: 12px;
    background: #14532d; color: #bbf7d0; border-radius: 10px;
    text-decoration: none; font-size: 14px; word-break: break-all; }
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

  <div id="playerWrap">
    <iframe id="ytPlayer" allowfullscreen
      allow="accelerometer; autoplay; encrypted-media; picture-in-picture">
    </iframe>
    <video id="htmlPlayer" controls playsinline style="display:none"></video>
    <div id="previewNote"></div>
  </div>
  <div id="preview">
    <img id="thumb" alt="">
    <div id="title"></div>
    <div id="meta"></div>
    <label for="quality">কোয়ালিটি / Quality</label>
    <select id="quality"></select>
    <div id="segmentBox">
      <label>✂️ অংশ কেটে ডাউনলোড / Download clips (optional)</label>
      <div class="segRow">
        <input type="text" id="segStart" placeholder="শুরু / Start 0:05">
        <button type="button" class="smallBtn"
          onclick="setFromPlayer('segStart')">
          বর্তমান সময় বসাও / Set from player</button>
      </div>
      <div class="segRow">
        <input type="text" id="segEnd" placeholder="শেষ / End 0:15">
        <button type="button" class="smallBtn"
          onclick="setFromPlayer('segEnd')">
          বর্তমান সময় বসাও / Set from player</button>
      </div>
      <button type="button" id="addSegBtn" onclick="addSegment()">
        ➕ অংশ যোগ করুন / Add segment</button>
      <ul id="segmentList"></ul>
      <div class="hint">কোনো অংশ যোগ না করলে পুরো ভিডিও নামবে /
        No segments = full video. প্রতিটি অংশ আলাদা ফাইল হবে /
        Each segment becomes its own file.</div>
    </div>
    <button id="downloadBtn" onclick="downloadVideo()">
      ⬇️ ডাউনলোড করুন / Download</button>
    <div id="saveLoc" style="margin-top:12px;font-size:13px;color:#94a3b8;">
      📁 ফাইলটি browser দিয়ে আপনার device-এর Downloads ফোল্ডারে নামবে। /
      The file will download through your browser to your device's
      Downloads folder.</div>
    <div id="progressWrap">
      <div id="progressBarOuter"><div id="progressBar"></div></div>
      <div id="progressText"></div>
    </div>
  </div>

  <div id="clipLinks"></div>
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
function busy(on, spinner) {
  $("spinner").style.display =
    (on && spinner !== false) ? "block" : "none";
  $("fetchBtn").disabled = on;
  const d = $("downloadBtn"); if (d) d.disabled = on;
}
function fmtDuration(sec) {
  if (!sec) return "";
  const m = Math.floor(sec / 60), s = sec % 60;
  return m + ":" + String(s).padStart(2, "0");
}
function fmtMB(b) {
  if (b == null) return "?";
  return (b / 1048576).toFixed(1);
}
function fmtETA(s) {
  if (s == null || !isFinite(s)) return "";
  s = Math.round(s);
  if (s > 7200) return "";  // speed still ramping up, estimate useless
  if (s >= 3600) return Math.floor(s / 3600) + "h " +
    Math.floor((s % 3600) / 60) + "m";
  const m = Math.floor(s / 60);
  return m > 0 ? m + "m " + (s % 60) + "s" : s + "s";
}
function showProgress(p) {
  $("progressWrap").style.display = "block";
  const pct = p.percent == null ? null
    : Math.max(0, Math.min(100, p.percent));
  $("progressBar").style.width = (pct == null ? 5 : pct) + "%";
  let txt;
  const segPrefix = p.segment_total > 1
    ? "অংশ " + p.segment_index + "/" + p.segment_total +
      " / Segment " + p.segment_index + "/" + p.segment_total + " • "
    : "";
  if (p.status === "starting") {
    txt = "শুরু হচ্ছে… / Starting…";
  } else if (p.status === "merging") {
    txt = "🔧 জোড়া লাগানো / প্রসেস হচ্ছে… / Merging / processing…";
  } else if (p.status === "done") {
    txt = "✅ 100% • " + fmtMB(p.size_bytes || p.downloaded_bytes) + " MB";
  } else {
    txt = "⬇️ ডাউনলোড হচ্ছে / Downloading: " +
      (pct == null ? "…" : pct.toFixed(1) + "%") + " • " +
      fmtMB(p.downloaded_bytes) + " / " + fmtMB(p.total_bytes) + " MB";
    if (p.speed) txt += " • " + fmtMB(p.speed) + " MB/s";
    const eta = fmtETA(p.eta_seconds);
    if (eta) txt += " • বাকি / ETA " + eta;
  }
  $("progressText").textContent = segPrefix + txt;
}
async function pollJob(jobId) {
  while (true) {
    const r = await fetch("/api/progress/" + jobId);
    const p = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(p.detail || "Progress check failed");
    showProgress(p);
    if (p.status === "done") return p;
    if (p.status === "error") throw new Error(p.error || "Download failed");
    await new Promise(res => setTimeout(res, 500));
  }
}
let segments = [];
let videoDuration = null;
let playerType = null;
let ytPlayer = null;
let ytApiReady = false;
function onYouTubeIframeAPIReady() { ytApiReady = true; }
function parseTime(str) {
  str = (str || "").trim();
  if (!str) return null;
  if (/^\\d+(\\.\\d+)?$/.test(str)) return parseFloat(str);
  const parts = str.split(":").map(Number);
  if (parts.some(isNaN) || parts.length > 3) return null;
  return parts.reduce((acc, p) => acc * 60 + p, 0);
}
function fmtTime(sec) {
  sec = Math.round(sec);
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60),
        s = sec % 60;
  const mm = h ? String(m).padStart(2, "0") : m;
  return (h ? h + ":" : "") + mm + ":" + String(s).padStart(2, "0");
}
function setupPreview(preview) {
  playerType = preview ? preview.type : "none";
  const wrap = $("playerWrap"), yt = $("ytPlayer"), hv = $("htmlPlayer");
  ytPlayer = null;
  if (playerType === "youtube") {
    wrap.style.display = "block";
    hv.style.display = "none"; hv.removeAttribute("src");
    yt.style.display = "block";
    yt.src = preview.embed_url;
    $("thumb").style.display = "none";
    $("previewNote").textContent = "";
    const make = () => { try { ytPlayer = new YT.Player("ytPlayer"); }
                         catch (e) {} };
    if (ytApiReady && window.YT) make();
    else {
      const t = setInterval(() => {
        if (ytApiReady && window.YT) { clearInterval(t); make(); }
      }, 300);
      setTimeout(() => clearInterval(t), 10000);
    }
  } else if (playerType === "video") {
    wrap.style.display = "block";
    yt.style.display = "none"; yt.removeAttribute("src");
    hv.style.display = "block";
    hv.src = preview.stream_url;
    $("thumb").style.display = "none";
    $("previewNote").textContent = "";
  } else {
    wrap.style.display = "block";
    yt.style.display = "none"; hv.style.display = "none";
    $("previewNote").textContent =
      "এই সাইটের preview পাওয়া যাচ্ছে না, সময় হাতে লিখুন। / " +
      "No preview for this site — type the times manually.";
  }
}
function playerTime() {
  if (playerType === "video") return $("htmlPlayer").currentTime;
  if (playerType === "youtube" && ytPlayer && ytPlayer.getCurrentTime)
    return ytPlayer.getCurrentTime();
  return null;
}
function setFromPlayer(inputId) {
  const t = playerTime();
  if (t == null || isNaN(t)) {
    setStatus("Player থেকে সময় পাওয়া যাচ্ছে না, হাতে লিখুন। / " +
              "Could not read player time — type it manually.", "error");
    return;
  }
  $(inputId).value = fmtTime(t);
}
function renderSegments() {
  const ul = $("segmentList");
  ul.innerHTML = "";
  segments.forEach((s, i) => {
    const li = document.createElement("li");
    const span = document.createElement("span");
    span.textContent = "✂️ অংশ " + (i + 1) + " / Clip " + (i + 1) + ": " +
      fmtTime(s.start) + " → " + fmtTime(s.end) +
      " (" + fmtTime(s.end - s.start) + ")";
    const btn = document.createElement("button");
    btn.textContent = "✕";
    btn.onclick = () => { segments.splice(i, 1); renderSegments(); };
    li.appendChild(span); li.appendChild(btn);
    ul.appendChild(li);
  });
}
function addSegment() {
  const start = parseTime($("segStart").value);
  const end = parseTime($("segEnd").value);
  if (start == null || end == null) {
    setStatus("সময় ঠিকমতো দিন, যেমন 1:30 / Enter times like 1:30", "error");
    return;
  }
  if (end <= start) {
    setStatus("শেষের সময় শুরুর চেয়ে বড় হতে হবে / " +
              "End time must be after start time", "error");
    return;
  }
  if (videoDuration && end > videoDuration + 1) {
    setStatus("শেষের সময় ভিডিওর দৈর্ঘ্যের চেয়ে বেশি / " +
              "End time is beyond the video duration", "error");
    return;
  }
  segments.push({start, end});
  renderSegments();
  $("segStart").value = ""; $("segEnd").value = "";
  setStatus("অংশ যোগ হয়েছে / Segment added: " +
            fmtTime(start) + " → " + fmtTime(end), "ok");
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
      o.value = x.value; o.textContent = x.label; q.appendChild(o);
    });
    videoDuration = data.duration || null;
    segments = []; renderSegments();
    setupPreview(data.preview);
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
  busy(true, false);
  setStatus("");
  $("clipLinks").innerHTML = "";
  $("progressWrap").style.display = "block";
  $("progressBar").style.width = "0%";
  $("progressText").textContent = "শুরু হচ্ছে… / Starting…";
  try {
    const r = await fetch("/api/download", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({url, quality, segments})
    });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.detail || "Download failed");
    const p = await pollJob(data.job_id);
    if (segments.length) {
      const box = $("clipLinks");
      (p.files || []).forEach(f => {
        const a = document.createElement("a");
        a.href = "/api/file/" + data.job_id + "/" + f.index;
        a.download = f.filename;
        a.textContent = "⬇️ " + f.filename + " (" +
          fmtMB(f.size_bytes) + " MB)";
        box.appendChild(a);
      });
      setStatus("✅ তৈরি! প্রতিটি অংশের link-এ click করে নামান। / " +
                "Ready — click each clip link to download.", "ok");
      return;
    }
    $("progressText").textContent =
      "📤 ফাইল পাঠানো হচ্ছে… / Sending file to your browser…";
    const fr = await fetch("/api/file/" + data.job_id);
    if (!fr.ok) {
      const fd = await fr.json().catch(() => ({}));
      throw new Error(fd.detail || "Download failed");
    }
    const blob = await fr.blob();
    const disp = fr.headers.get("Content-Disposition") || "";
    const m = disp.match(/filename\\*=UTF-8''([^;]+)/) ||
              disp.match(/filename="?([^";]+)"?/);
    const name = m ? decodeURIComponent(m[1]) : (p.filename || "video.mp4");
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
<script src="https://www.youtube.com/iframe_api"></script>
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
