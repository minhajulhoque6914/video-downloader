#!/usr/bin/env python3
"""
Video Downloader — web version (cloud hosted, works on Mac/Windows/mobile).

Paste a URL from YouTube, Facebook, Instagram, TikTok, X, or any site
yt-dlp supports, pick a quality, download. No install needed for users.

Run:  uvicorn app:app --host 0.0.0.0 --port $PORT   (default 7860)
"""

import json
import os
import subprocess
import urllib.request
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
from fastapi.responses import (FileResponse, HTMLResponse,
                               JSONResponse, Response)
from urllib.parse import quote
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
    vertical: bool = False
    output_format: str = "mp4"
    subtitle_lang: str = ""
    embed_subtitles: bool = False
    embed_metadata: bool = True
    make_gif: bool = False
    gif_fps: int = 12
    gif_width: int = 480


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
# Feature helpers: subtitles, chapters, thumbnail, transcript, ffmpeg FX
# --------------------------------------------------------------------------

def subtitle_options(info):
    out, seen = [], set()
    for auto, tracks in ((False, info.get("subtitles") or {}),
                         (True, info.get("automatic_captions") or {})):
        for code, fmts in tracks.items():
            if code in seen or code == "live_chat":
                continue
            seen.add(code)
            name = (fmts[0].get("name") if fmts else None) or code
            out.append({"code": code,
                        "name": name + (" (auto)" if auto else ""),
                        "auto": auto})
    # Bengali/English first, then alphabetical
    out.sort(key=lambda s: (0 if s["code"].startswith("bn") else
                            1 if s["code"].startswith("en") else 2,
                            s["code"]))
    return out


def best_thumbnail(info):
    thumbs = [t for t in (info.get("thumbnails") or []) if t.get("url")]
    if thumbs:
        return max(thumbs, key=lambda t: t.get("width") or 0)["url"]
    return info.get("thumbnail")


def chapter_list(info):
    return [{"title": c.get("title") or "",
             "start": c.get("start_time") or 0,
             "end": c.get("end_time") or 0}
            for c in (info.get("chapters") or [])]


def is_playlist_url(url):
    parsed = urlparse(url)
    q = parsed.query
    return ("/playlist" in parsed.path
            or ("list=" in q and "v=" not in q))


def playlist_payload(url):
    opts = base_opts()
    opts["extract_flat"] = "in_playlist"
    opts["skip_download"] = True
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    entries = []
    for e in (info.get("entries") or []):
        if not e:
            continue
        eurl = e.get("url") or e.get("webpage_url") or ""
        if not eurl.startswith("http") and e.get("id"):
            eurl = f"https://www.youtube.com/watch?v={e['id']}"
        if not eurl.startswith("http"):
            continue
        entries.append({"title": e.get("title") or "(untitled)",
                        "duration": e.get("duration"),
                        "url": eurl,
                        "thumbnail": e.get("thumbnail")})
    return {"is_playlist": True,
            "title": info.get("title") or "Playlist",
            "count": len(entries),
            "entries": entries[:100]}


def fetch_bytes(url):
    req = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0 (VideoDownloader)"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read(), resp.headers.get("Content-Type", "")


def extract_transcript(info, lang=None):
    """Plain-text transcript from subtitles (bn/en preferred)."""
    manual = info.get("subtitles") or {}
    auto = info.get("automatic_captions") or {}
    prefs = [lang] if lang else []
    prefs += ["bn", "en", "bn-orig", "en-orig"]
    chosen = None
    for code in prefs:
        if code and code in manual:
            chosen = (code, manual[code]); break
    if not chosen:
        for code in prefs:
            if code and code in auto:
                chosen = (code, auto[code]); break
    if not chosen and manual:
        code = next(iter(manual)); chosen = (code, manual[code])
    if not chosen and auto:
        code = next(iter(auto)); chosen = (code, auto[code])
    if not chosen:
        return None, None
    code, fmts = chosen
    fmt = None
    for ext in ("json3", "vtt", "srt", "srv3", "ttml"):
        fmt = next((f for f in fmts if f.get("ext") == ext and f.get("url")),
                   None)
        if fmt:
            break
    if not fmt:
        fmt = next((f for f in fmts if f.get("url")), None)
    if not fmt:
        return code, None
    raw, _ = fetch_bytes(fmt["url"])
    text = raw.decode("utf-8", "replace")
    if text.lstrip().startswith("#EXTM3U"):
        # HLS subtitle playlist (e.g. TED): fetch the .vtt chunks.
        from urllib.parse import urljoin
        chunks = []
        for line in text.splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                try:
                    craw, _ = fetch_bytes(urljoin(fmt["url"], line))
                    chunks.append(craw.decode("utf-8", "replace"))
                except Exception:
                    pass
            if len(chunks) >= 300:
                break
        text = "\n".join(chunks)
    lines = []
    if fmt.get("ext") == "json3":
        try:
            data = json.loads(text)
            for ev in data.get("events", []):
                seg = "".join(s.get("utf8", "")
                              for s in ev.get("segs", [])).strip()
                if seg:
                    lines.append(seg)
        except ValueError:
            pass
    if not lines:  # vtt / srt / srv3: strip timestamps and tags
        for line in text.splitlines():
            line = line.strip()
            if (not line or "-->" in line or line.isdigit()
                    or line.startswith(("WEBVTT", "Kind:", "Language:"))):
                continue
            line = re.sub(r"<[^>]+>", "", line).strip()
            if line and (not lines or lines[-1] != line):
                lines.append(line)
    return code, "\n".join(lines)


def run_ffmpeg(args):
    result = subprocess.run(args, capture_output=True, text=True,
                            timeout=1800)
    if result.returncode != 0:
        print(f"[ffmpeg] {result.stderr[-1500:]}", flush=True)
        raise RuntimeError("ffmpeg failed")


def make_vertical(ffmpeg, src, dst):
    """1080x1920 (9:16) with blurred background fill."""
    # Blur at half size then upscale: far less RAM/CPU (cloud free tier
    # OOM-restarted with full-size gblur + medium preset).
    vf = ("split[a][b];"
          "[a]scale=540:960:force_original_aspect_ratio=increase,"
          "crop=540:960,gblur=sigma=25,scale=1080:1920[bg];"
          "[b]scale=1080:-2[fg];"
          "[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1")
    run_ffmpeg([ffmpeg, "-y", "-i", str(src), "-filter_complex", vf,
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
                "-threads", "2",
                "-c:a", "aac", "-b:a", "160k", str(dst)])


def make_gif(ffmpeg, src, dst, fps, width):
    vf = (f"fps={fps},scale={width}:-1:flags=lanczos,split[a][b];"
          "[a]palettegen[p];[b][p]paletteuse")
    run_ffmpeg([ffmpeg, "-y", "-i", str(src), "-filter_complex", vf,
                str(dst)])


# --------------------------------------------------------------------------
# API
# --------------------------------------------------------------------------

@app.post("/api/info")
def api_info(req: UrlRequest):
    url = validate_url(req.url)
    if is_playlist_url(url):
        try:
            return playlist_payload(url)
        except Exception as exc:
            raise HTTPException(status_code=400,
                                detail=friendly_error(exc))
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
        "subtitles": subtitle_options(info),
        "chapters": chapter_list(info),
        "thumbnail_best": best_thumbnail(info),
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
                     args=(job, url, quality, segments, req),
                     daemon=True).start()
    return {"job_id": job_id}


def run_download_job(job, url, quality, segments, req):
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
        if req.make_gif and not segments:
            segments = [(0, min(10, info.get("duration") or 10))]
        units = segments or [(None, None)]
        job["segment_total"] = len(units)
        ffmpeg = shutil.which("ffmpeg")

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
            postprocessors = []
            if req.subtitle_lang:
                opts["writesubtitles"] = True
                opts["writeautomaticsub"] = True
                opts["subtitleslangs"] = [req.subtitle_lang]
                opts["subtitlesformat"] = "srt/best"
                postprocessors.append(
                    {"key": "FFmpegSubtitlesConvertor", "format": "srt"})
            if quality == "Audio MP3":
                opts["format"] = "ba/b"
                opts["writethumbnail"] = True
                postprocessors += [
                    {"key": "FFmpegExtractAudio",
                     "preferredcodec": "mp3", "preferredquality": "0"},
                    {"key": "FFmpegThumbnailsConvertor", "format": "jpg"},
                    {"key": "FFmpegMetadata"},
                    {"key": "EmbedThumbnail"},
                ]
            else:
                opts["format"] = format_selector(quality)
                opts["merge_output_format"] = (
                    "mkv" if req.output_format == "mkv" else "mp4")
                if req.embed_subtitles and req.subtitle_lang:
                    postprocessors.append({"key": "FFmpegEmbedSubtitle"})
                if req.embed_metadata:
                    postprocessors.append({"key": "FFmpegMetadata"})
            if postprocessors:
                opts["postprocessors"] = postprocessors

            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.extract_info(url, download=True)

            produced = [p for p in Path(tmp_dir).glob(f"video{i}.*")
                        if p.is_file()]
            mains = [p for p in produced
                     if p.suffix.lower() not in
                     (".srt", ".jpg", ".jpeg", ".png", ".webp")]
            if not mains:
                raise RuntimeError("no file produced")
            file_path = max(mains, key=lambda p: p.stat().st_size)
            ext = file_path.suffix.lstrip(".") or "mp4"

            if quality != "Audio MP3" and (req.vertical or req.make_gif):
                if not ffmpeg:
                    raise RuntimeError("ffmpeg not found")
                job.update(status="merging")
                if req.vertical:
                    vpath = Path(tmp_dir) / f"video{i}_vertical.mp4"
                    make_vertical(ffmpeg, file_path, vpath)
                    file_path, ext = vpath, "mp4"
                if req.make_gif:
                    gpath = Path(tmp_dir) / f"video{i}.gif"
                    make_gif(ffmpeg, file_path, gpath,
                             max(1, min(30, req.gif_fps or 12)),
                             max(120, min(1080, req.gif_width or 480)))
                    file_path, ext = gpath, "gif"

            suffix = ""
            if req.vertical and quality != "Audio MP3" and not req.make_gif:
                suffix += "_vertical"
            name = (clip_filename(title + suffix, ext, i, start, end)
                    if start is not None
                    else safe_filename(title + suffix, ext))
            size = file_path.stat().st_size
            completed += size
            media = {"mp3": "audio/mpeg", "gif": "image/gif",
                     "mkv": "video/x-matroska"}.get(ext, "video/mp4")
            out_files.append({"filename": name, "size_bytes": size,
                              "index": len(out_files) + 1})
            internal.append({"file_path": str(file_path), "filename": name,
                             "media_type": media})
            for sub in produced:
                if sub.suffix.lower() == ".srt" and sub.exists():
                    sname = f"{Path(name).stem}.{req.subtitle_lang}.srt"
                    out_files.append(
                        {"filename": sname,
                         "size_bytes": sub.stat().st_size,
                         "index": len(out_files) + 1})
                    internal.append({"file_path": str(sub),
                                     "filename": sname,
                                     "media_type": "text/plain"})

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



@app.post("/api/thumbnail")
def api_thumbnail(req: UrlRequest):
    url = validate_url(req.url)
    try:
        with yt_dlp.YoutubeDL(base_opts()) as ydl:
            info = ydl.extract_info(url, download=False)
        thumb = best_thumbnail(info)
        if not thumb:
            raise SegmentError("Thumbnail পাওয়া যায়নি / No thumbnail found")
        data, ctype = fetch_bytes(thumb)
    except SegmentError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=friendly_error(exc))
    ext = "png" if "png" in ctype else "webp" if "webp" in ctype else "jpg"
    name = safe_filename((info.get("title") or "video") + "_thumbnail", ext)
    return Response(
        content=data,
        media_type=ctype or "image/jpeg",
        headers={"Content-Disposition":
                 f"attachment; filename*=utf-8''{quote(name)}"})


@app.post("/api/transcript")
def api_transcript(req: UrlRequest):
    url = validate_url(req.url)
    try:
        with yt_dlp.YoutubeDL(base_opts()) as ydl:
            info = ydl.extract_info(url, download=False)
        lang, text = extract_transcript(info)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=friendly_error(exc))
    if not text:
        raise HTTPException(
            status_code=400,
            detail="এই ভিডিওতে subtitle/transcript নেই। / "
                   "No subtitles/transcript available for this video.")
    return {"title": info.get("title"), "lang": lang, "text": text}
@app.get("/manifest.webmanifest")
def manifest():
    return JSONResponse({
        "name": "Video Downloader",
        "short_name": "Downloader",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#0f172a",
        "theme_color": "#0f172a",
        "icons": [{"src": "/icon.svg", "sizes": "any",
                   "type": "image/svg+xml", "purpose": "any"}],
    })


@app.get("/icon.svg")
def icon():
    svg = ("<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'>"
           "<rect width='100' height='100' rx='20' fill='#2563eb'/>"
           "<text x='50' y='68' font-size='52' text-anchor='middle'>"
           "🎬</text></svg>")
    return Response(content=svg, media_type="image/svg+xml")


@app.get("/sw.js")
def service_worker():
    js = ("self.addEventListener('fetch',e=>{"
          "if(e.request.method==='GET'&&"
          "new URL(e.request.url).pathname==='/')"
          "e.respondWith(fetch(e.request).catch(()=>caches.match('/')))});"
          "self.addEventListener('install',e=>{e.waitUntil("
          "caches.open('vdl-v1').then(c=>c.add('/')))});")
    return Response(content=js, media_type="application/javascript")


# --------------------------------------------------------------------------
# Frontend (single page, Bengali + English, mobile-friendly)
# --------------------------------------------------------------------------

PAGE = """<!DOCTYPE html>
<html lang="bn">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#0f172a">
<link rel="manifest" href="/manifest.webmanifest">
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
  textarea { width: 100%; padding: 12px; font-size: 15px;
    border-radius: 10px; border: 1px solid #334155;
    background: #0f172a; color: #e2e8f0; min-height: 84px; }
  details { margin-top: 18px; border-top: 1px solid #334155;
    padding-top: 12px; }
  summary { cursor: pointer; font-weight: 600; font-size: 15px; }
  .optRow { display: flex; align-items: center; gap: 10px;
    margin-top: 12px; font-size: 14px; }
  .optRow input[type=checkbox] { width: 20px; height: 20px; }
  .optRow input[type=number] { width: 80px; padding: 8px;
    border-radius: 8px; border: 1px solid #334155;
    background: #0f172a; color: #e2e8f0; }
  .optRow select { width: auto; flex: 1; }
  #themeBtn { width: auto; margin: 0; padding: 8px 14px; font-size: 14px;
    background: #334155; color: #e2e8f0; }
  .headRow { display: flex; justify-content: space-between;
    align-items: center; gap: 10px; }
  #playlistEntries, #queueList, #historyList { list-style: none;
    padding: 0; margin: 12px 0 0; max-height: 320px; overflow-y: auto; }
  #playlistEntries li, #queueList li, #historyList li {
    background: #0f172a; border: 1px solid #334155; border-radius: 10px;
    padding: 10px 12px; margin-top: 8px; font-size: 14px;
    line-height: 1.5; word-break: break-word; }
  #playlistEntries label { display: flex; gap: 10px; margin: 0;
    align-items: flex-start; cursor: pointer; }
  #playlistEntries input { width: 20px; height: 20px; flex-shrink: 0; }
  #transcriptText { white-space: pre-wrap; word-break: break-word;
    background: #0f172a; border: 1px solid #334155; border-radius: 10px;
    padding: 14px; max-height: 360px; overflow-y: auto; font-size: 14px;
    line-height: 1.7; }
  #filenamePreview { color: #94a3b8; font-size: 13px; margin-top: 10px;
    word-break: break-all; }
  .chapterBtn { width: auto; margin: 6px 6px 0 0; padding: 8px 12px;
    font-size: 13px; background: #334155; color: #e2e8f0; }
  body.light { background: #f1f5f9; color: #0f172a; }
  body.light .card { background: #ffffff;
    box-shadow: 0 10px 40px rgba(15,23,42,.12); }
  body.light input[type=text], body.light select, body.light textarea,
  body.light .optRow input[type=number] { background: #ffffff;
    color: #0f172a; border-color: #cbd5e1; }
  body.light .sub, body.light #meta, body.light .hint,
  body.light #previewNote, body.light #filenamePreview,
  body.light #saveLoc { color: #64748b; }
  body.light #segmentList li, body.light #playlistEntries li,
  body.light #queueList li, body.light #historyList li,
  body.light #transcriptText { background: #f8fafc;
    border-color: #e2e8f0; }
  body.light details, body.light #segmentBox { border-color: #e2e8f0; }
  body.light #fetchBtn, body.light #addSegBtn, body.light .smallBtn,
  body.light #themeBtn, body.light .chapterBtn { background: #e2e8f0;
    color: #0f172a; }
  body.light #progressBarOuter { background: #e2e8f0;
    border-color: #cbd5e1; }
  body.light #progressText { color: #334155; }
  .foot { color: #64748b; font-size: 12px; margin-top: 22px;
          text-align: center; }
</style>
</head>
<body>
<div class="card">
  <div class="headRow"><h1>🎬 Video Downloader</h1>
    <button type="button" id="themeBtn" onclick="toggleTheme()">☀️ Light</button></div>
  <div class="sub">ভিডিও ডাউনলোডার — YouTube, Facebook, Instagram,
    TikTok, X সহ প্রায় সব সাইট থেকে ডাউনলোড করুন। Install লাগবে না।</div>

  <label for="url">ভিডিওর লিংক / Video URL</label>
  <input type="text" id="url" placeholder="https://www.youtube.com/watch?v=..."
         autocomplete="off">
  <button id="fetchBtn" onclick="fetchInfo()">🔍 ভিডিও খুঁজুন / Fetch</button>

  <div id="playlistBox" style="display:none">
    <div id="playlistTitle" style="margin-top:18px;font-weight:600"></div>
    <label for="playlistQuality">কোয়ালিটি / Quality</label>
    <select id="playlistQuality">
      <option>Best</option><option>1080p</option><option>720p</option>
      <option>480p</option><option>360p</option><option>Audio MP3</option>
    </select>
    <ul id="playlistEntries"></ul>
    <button id="playlistBtn" onclick="downloadPlaylist()">
      ⬇️ নির্বাচিতগুলো নামান / Download selected</button>
  </div>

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
    <select id="quality" onchange="updateFilenamePreview()"></select>
    <details id="advancedBox">
      <summary>⚙️ বাড়তি অপশন / More options</summary>
      <div class="optRow">
        <input type="checkbox" id="optVertical"
               onchange="updateFilenamePreview()">
        <label for="optVertical" style="margin:0">
          📱 Reel/Shorts 9:16 vertical (1080×1920, blurred background)
        </label>
      </div>
      <div class="optRow">
        <input type="checkbox" id="optGif" onchange="updateFilenamePreview()">
        <label for="optGif" style="margin:0">🎞️ GIF বানান / Make GIF</label>
        <label style="margin:0">fps</label>
        <input type="number" id="gifFps" value="12" min="1" max="30">
        <label style="margin:0">width</label>
        <input type="number" id="gifWidth" value="480" min="120" max="1080">
      </div>
      <div class="hint">GIF: অংশ বেছে দিলে সেই অংশ, না হলে প্রথম ১০ সেকেন্ড /
        GIF uses your segment, or the first 10 seconds.</div>
      <div class="optRow">
        <label for="optFormat" style="margin:0">Format</label>
        <select id="optFormat" onchange="updateFilenamePreview()">
          <option value="mp4">MP4</option>
          <option value="mkv">MKV</option>
        </select>
      </div>
      <div class="optRow">
        <label for="subtitleLang" style="margin:0">
          Subtitle (.srt)</label>
        <select id="subtitleLang">
          <option value="">নেই / None</option>
        </select>
      </div>
      <div class="optRow">
        <input type="checkbox" id="optEmbedSubs">
        <label for="optEmbedSubs" style="margin:0">
          Subtitle ভিডিওতে embed করুন / Embed subtitles in video</label>
      </div>
      <div class="optRow">
        <input type="checkbox" id="optMetadata" checked>
        <label for="optMetadata" style="margin:0">
          Title/artist metadata embed করুন (MP3-তে cover art-ও) /
          Embed metadata (MP3 gets cover art too)</label>
      </div>
      <button type="button" id="thumbBtn" onclick="downloadThumbnail()"
        style="background:#334155;color:#e2e8f0">
        🖼️ HD Thumbnail নামান / Download thumbnail</button>
      <button type="button" id="transcriptBtn" onclick="fetchTranscript()"
        style="background:#334155;color:#e2e8f0">
        📝 Transcript দেখুন / Get transcript</button>
      <div id="filenamePreview"></div>
    </details>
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
      <div id="chaptersBox"></div>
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

  <details id="queueBox">
    <summary>📋 একাধিক লিংক Queue / Multi-link queue</summary>
    <label for="queueUrls">প্রতি লাইনে একটি লিংক / One link per line</label>
    <textarea id="queueUrls"
      placeholder="https://...&#10;https://..."></textarea>
    <button type="button" id="queueBtn" onclick="addQueueFromTextarea()"
      style="background:#334155;color:#e2e8f0">
      ➕ Queue-তে যোগ করে শুরু করুন / Add to queue &amp; start</button>
    <ul id="queueList"></ul>
  </details>
  <details id="transcriptBox" style="display:none">
    <summary>📝 Transcript</summary>
    <pre id="transcriptText"></pre>
    <button type="button" onclick="downloadTranscript()"
      style="background:#334155;color:#e2e8f0">
      ⬇️ Transcript .txt নামান / Download transcript .txt</button>
  </details>
  <details id="historyBox">
    <summary>🕘 ইতিহাস / Download history</summary>
    <ul id="historyList"></ul>
    <div class="hint" id="historyNote"></div>
  </details>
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
async function pollJob(jobId, onProgress) {
  while (true) {
    const r = await fetch("/api/progress/" + jobId);
    const p = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(p.detail || "Progress check failed");
    if (onProgress) onProgress(p); else showProgress(p);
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
  updateFilenamePreview();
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
const IS_LOCAL = false;
let currentTitle = "";
let currentUrl = "";
let transcriptData = null;
function toggleTheme() {
  const light = document.body.classList.toggle("light");
  try { localStorage.setItem("vdl_theme", light ? "light" : "dark"); }
  catch (e) {}
  $("themeBtn").textContent = light ? "🌙 Dark" : "☀️ Light";
}
(function initTheme() {
  try {
    if (localStorage.getItem("vdl_theme") === "light") {
      document.body.classList.add("light");
      document.addEventListener("DOMContentLoaded", () => {
        $("themeBtn").textContent = "🌙 Dark";
      });
    }
  } catch (e) {}
  if ("serviceWorker" in navigator &&
      (location.protocol === "https:" ||
       location.hostname === "127.0.0.1" ||
       location.hostname === "localhost")) {
    navigator.serviceWorker.register("/sw.js").catch(() => {});
  }
})();
function currentOptions() {
  return {
    vertical: $("optVertical").checked,
    make_gif: $("optGif").checked,
    gif_fps: parseInt($("gifFps").value) || 12,
    gif_width: parseInt($("gifWidth").value) || 480,
    output_format: $("optFormat").value,
    subtitle_lang: $("subtitleLang").value,
    embed_subtitles: $("optEmbedSubs").checked,
    embed_metadata: $("optMetadata").checked
  };
}
function updateFilenamePreview() {
  const el = $("filenamePreview");
  if (!el || !currentTitle) return;
  const quality = $("quality").value;
  let ext = quality === "Audio MP3" ? "mp3"
    : $("optGif").checked ? "gif" : $("optFormat").value;
  let name = currentTitle.replace(/[\\/:*?"<>|]+/g, " ").slice(0, 60).trim();
  if ($("optVertical").checked && !$("optGif").checked &&
      quality !== "Audio MP3") name += "_vertical";
  if (segments.length)
    name += "_clip1_" + fmtTime(segments[0].start).replace(/:/g, "-") +
            "_" + fmtTime(segments[0].end).replace(/:/g, "-") +
            (segments.length > 1 ? " … (+" + (segments.length - 1) + ")" : "");
  el.textContent = "📄 ফাইলের নাম হবে / File name: " + name + "." + ext;
}
function populateSubtitles(subs) {
  const sel = $("subtitleLang");
  sel.innerHTML = '<option value="">নেই / None</option>';
  (subs || []).forEach(s => {
    const o = document.createElement("option");
    o.value = s.code;
    o.textContent = s.name + " (" + s.code + ")";
    sel.appendChild(o);
  });
}
function renderChapters(chapters) {
  const box = $("chaptersBox");
  box.innerHTML = "";
  if (!chapters || !chapters.length) return;
  const label = document.createElement("label");
  label.textContent = "📑 Chapter থেকে অংশ / Chapters";
  box.appendChild(label);
  chapters.forEach(c => {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "chapterBtn";
    b.textContent = fmtTime(c.start) + " " + c.title;
    b.onclick = () => {
      if (c.end > c.start) {
        segments.push({start: c.start, end: c.end});
        renderSegments();
        setStatus("Chapter অংশ যোগ হয়েছে / Chapter added: " +
                  c.title, "ok");
      }
    };
    box.appendChild(b);
  });
}
async function downloadThumbnail() {
  const url = $("url").value.trim();
  if (!url) return;
  setStatus("Thumbnail নামছে… / Downloading thumbnail…");
  try {
    const r = await fetch("/api/thumbnail", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({url})
    });
    if (IS_LOCAL) {
      const data = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(data.detail || "Failed");
      setStatus("✅ Thumbnail সেভ হয়েছে / Saved: " + data.path, "ok");
    } else {
      if (!r.ok) {
        const data = await r.json().catch(() => ({}));
        throw new Error(data.detail || "Failed");
      }
      const blob = await r.blob();
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = (currentTitle || "thumbnail") + "_thumbnail.jpg";
      document.body.appendChild(a); a.click(); a.remove();
      setStatus("✅ Thumbnail নামানো হয়েছে / Thumbnail downloaded", "ok");
    }
  } catch (e) { setStatus(e.message, "error"); }
}
async function fetchTranscript() {
  const url = $("url").value.trim();
  if (!url) return;
  setStatus("Transcript খুঁজছি… / Fetching transcript…");
  try {
    const r = await fetch("/api/transcript", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({url})
    });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.detail || "Failed");
    transcriptData = data;
    $("transcriptBox").style.display = "block";
    $("transcriptBox").open = true;
    $("transcriptText").textContent = data.text;
    setStatus("✅ Transcript পাওয়া গেছে (" + data.lang + ") / " +
              "Transcript ready (" + data.lang + ")", "ok");
  } catch (e) { setStatus(e.message, "error"); }
}
function downloadTranscript() {
  if (!transcriptData) return;
  const blob = new Blob([transcriptData.text],
                        {type: "text/plain;charset=utf-8"});
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = (transcriptData.title || "transcript") + "_transcript.txt";
  document.body.appendChild(a); a.click(); a.remove();
}
// ---- Playlist ----
let playlistEntries = [];
function showPlaylist(data) {
  playlistEntries = data.entries || [];
  $("preview").style.display = "none";
  $("playerWrap").style.display = "none";
  $("playlistBox").style.display = "block";
  $("playlistTitle").textContent = "📃 " + data.title + " — " +
    data.count + "টি ভিডিও / videos" +
    (data.count > 50 ? " (সর্বোচ্চ ৫০টি নামবে / max 50)" : "");
  const ul = $("playlistEntries");
  ul.innerHTML = "";
  playlistEntries.forEach((e, i) => {
    const li = document.createElement("li");
    const label = document.createElement("label");
    const cb = document.createElement("input");
    cb.type = "checkbox"; cb.checked = i < 50; cb.dataset.index = i;
    const span = document.createElement("span");
    span.textContent = (i + 1) + ". " + e.title +
      (e.duration ? " • " + fmtDuration(e.duration) : "");
    label.appendChild(cb); label.appendChild(span);
    li.appendChild(label);
    ul.appendChild(li);
  });
  setStatus("Playlist পাওয়া গেছে — বেছে নামান / " +
            "Playlist found, pick videos to download.", "ok");
}
function downloadPlaylist() {
  const boxes = $("playlistEntries").querySelectorAll("input:checked");
  const urls = Array.from(boxes).slice(0, 50)
    .map(cb => playlistEntries[cb.dataset.index].url);
  if (!urls.length) {
    setStatus("আগে ভিডিও বাছুন / Select at least one video", "error");
    return;
  }
  addToQueue(urls, $("playlistQuality").value);
}
// ---- Multi-link queue ----
let queue = [];
let queueRunning = false;
function addQueueFromTextarea() {
  const urls = $("queueUrls").value.split("\\n")
    .map(s => s.trim()).filter(Boolean);
  if (!urls.length) {
    setStatus("আগে লিংক দিন / Paste links first", "error");
    return;
  }
  $("queueUrls").value = "";
  addToQueue(urls, $("quality").value || "Best");
}
function addToQueue(urls, quality) {
  const opts = currentOptions();
  urls.forEach(url => queue.push({
    url, quality, options: opts, status: "waiting",
    percent: 0, filename: "", jobId: null
  }));
  $("queueBox").open = true;
  renderQueue();
  processQueue();
}
function renderQueue() {
  const ul = $("queueList");
  ul.innerHTML = "";
  queue.forEach((item, i) => {
    const li = document.createElement("li");
    let txt = (i + 1) + ". " + item.url + "\\n";
    if (item.status === "waiting") txt += "⏳ অপেক্ষায় / Waiting";
    else if (item.status === "downloading")
      txt += "⬇️ " + Math.round(item.percent || 0) + "%";
    else if (item.status === "done")
      txt += "✅ " + (item.filename || "Done");
    else if (item.status === "error") txt += "❌ " + item.error;
    li.textContent = txt;
    if (!IS_LOCAL && item.status === "done" && item.jobId) {
      const a = document.createElement("a");
      a.href = "/api/file/" + item.jobId + "/1";
      a.download = item.filename || "video.mp4";
      a.textContent = " ⬇️ নামান / Download file";
      li.appendChild(a);
    }
    ul.appendChild(li);
  });
}
async function processQueue() {
  if (queueRunning) return;
  queueRunning = true;
  try {
    for (const item of queue) {
      if (item.status !== "waiting") continue;
      item.status = "downloading"; renderQueue();
      try {
        const r = await fetch("/api/download", {
          method: "POST", headers: {"Content-Type": "application/json"},
          body: JSON.stringify({url: item.url, quality: item.quality,
                                segments: [], ...item.options})
        });
        const data = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(data.detail || "Download failed");
        item.jobId = data.job_id;
        const p = await pollJob(data.job_id, prog => {
          item.percent = prog.percent || 0;
          renderQueue();
        });
        item.status = "done";
        item.filename = (p.files && p.files[0] &&
                         (p.files[0].path || p.files[0].filename)) ||
                        p.filename || "";
        if (!IS_LOCAL) recordCloudHistory(item.url, item.quality,
                                          p.filename);
      } catch (e) {
        item.status = "error"; item.error = e.message;
      }
      renderQueue();
    }
  } finally {
    queueRunning = false;
    if (IS_LOCAL) loadHistory();
  }
}
// ---- History ----
function recordCloudHistory(url, quality, filename) {
  try {
    const h = JSON.parse(localStorage.getItem("vdl_history") || "[]");
    h.unshift({title: currentTitle, url, quality, filename,
               date: new Date().toLocaleString()});
    localStorage.setItem("vdl_history", JSON.stringify(h.slice(0, 100)));
  } catch (e) {}
  loadHistory();
}
async function loadHistory() {
  const ul = $("historyList");
  if (!ul) return;
  let items = [];
  if (IS_LOCAL) {
    try {
      const r = await fetch("/api/history");
      items = (await r.json()).history || [];
    } catch (e) {}
    $("historyNote").textContent =
      "ফাইল Downloads ফোল্ডারে আছে / Files are in your Downloads folder.";
  } else {
    try {
      items = JSON.parse(localStorage.getItem("vdl_history") || "[]");
    } catch (e) {}
    $("historyNote").textContent =
      "এই browser-এর ইতিহাস / History stored in this browser only.";
  }
  ul.innerHTML = "";
  if (!items.length) {
    ul.innerHTML = "<li>এখনো কিছু নামানো হয়নি / Nothing downloaded yet</li>";
    return;
  }
  items.slice(0, 50).forEach(h => {
    const li = document.createElement("li");
    li.textContent = (h.title || h.filename || "") + "\\n" +
      (h.filename || "") + " • " + (h.quality || "") + " • " +
      (h.date || "") + (h.path ? "\\n" + h.path : "");
    const btn = document.createElement("button");
    btn.type = "button"; btn.className = "chapterBtn";
    btn.textContent = "🔁 আবার নামান / Re-download";
    btn.onclick = () => { $("url").value = h.url; fetchInfo(); };
    li.appendChild(document.createElement("br"));
    li.appendChild(btn);
    ul.appendChild(li);
  });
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
    if (data.is_playlist) { showPlaylist(data); return; }
    $("playlistBox").style.display = "none";
    currentTitle = data.title || "";
    currentUrl = url;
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
    populateSubtitles(data.subtitles);
    renderChapters(data.chapters);
    updateFilenamePreview();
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
      body: JSON.stringify({url, quality, segments, ...currentOptions()})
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
      recordCloudHistory(url, quality, p.filename);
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
    recordCloudHistory(url, quality, name);
  } catch (e) {
    setStatus(e.message, "error");
  } finally { busy(false); }
}
$("url").addEventListener("keydown", e => {
  if (e.key === "Enter") fetchInfo();
});
try { loadHistory().catch(() => {}); } catch (e) {}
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
