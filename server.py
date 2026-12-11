import asyncio
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import time
import uuid
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Literal, Optional
from urllib.parse import quote, urlparse

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

try:
    import yt_dlp
except ImportError:
    yt_dlp = None

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DOWNLOADS_DIR = BASE_DIR / "downloads"
HISTORY_FILE = DOWNLOADS_DIR / "history.json"
DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)

MAX_HISTORY_ITEMS = 50
FILE_TTL_SECONDS = 48 * 3600  # 48 hours
MAX_CONCURRENT_JOBS = 6
MAX_FILESIZE_BYTES = 250 * 1024 * 1024  # 250 MB
MAX_DURATION_SECONDS = 2 * 3600  # 2 hours
RATE_LIMIT_WINDOW_SEC = 600  # 10 minutes
RATE_LIMIT_EXTRACT_MAX = 15
RATE_LIMIT_PROBE_MAX = 60

IS_CLOUD = bool(os.environ.get("RENDER") or os.environ.get("RAILWAY_ENVIRONMENT") or os.environ.get("FLY_APP_NAME"))
API_KEY = (os.environ.get("API_KEY") or "").strip()

DEFAULT_ORIGINS = [
    "https://audioextractor-pwa.pages.dev",
    "http://127.0.0.1:8000",
    "http://localhost:8000",
]
_env_origins = os.environ.get("ALLOWED_ORIGINS", "").strip()
ALLOWED_ORIGINS = (
    [o.strip().rstrip("/") for o in _env_origins.split(",") if o.strip()]
    if _env_origins
    else DEFAULT_ORIGINS
)

app = FastAPI(
    title="AudioExtractor Engine",
    version="1.1.0",
    docs_url=None if IS_CLOUD else "/docs",
    redoc_url=None,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_origin_regex=r"^https://[a-z0-9-]+\.audioextractor-pwa\.pages\.dev$",
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "X-API-Key"],
)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    if request.url.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


executor = ThreadPoolExecutor(max_workers=3)
jobs: dict[str, dict] = {}
rate_buckets: dict[str, deque] = defaultdict(deque)


def get_client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def check_rate_limit(request: Request, bucket: str, max_hits: int) -> None:
    key = f"{bucket}:{get_client_ip(request)}"
    now = time.time()
    q = rate_buckets[key]
    while q and now - q[0] > RATE_LIMIT_WINDOW_SEC:
        q.popleft()
    if len(q) >= max_hits:
        raise HTTPException(
            status_code=429,
            detail="Too many requests. Please wait a few minutes and try again.",
        )
    q.append(now)


def require_api_key(
    x_api_key: Optional[str] = Header(default=None),
    key: Optional[str] = Query(default=None),
) -> None:
    if not API_KEY:
        return
    provided = (x_api_key or key or "").strip()
    if not provided or not secrets.compare_digest(provided, API_KEY):
        raise HTTPException(status_code=401, detail="Invalid or missing Access PIN.")


def find_ffmpeg() -> Optional[str]:
    """Locate ffmpeg executable in PATH or common Windows install directories."""
    found = shutil.which("ffmpeg")
    if found:
        return found

    home = Path.home()
    candidates = [
        home / "AppData/Local/Microsoft/WinGet/Links/ffmpeg.exe",
        Path("C:/ffmpeg/bin/ffmpeg.exe"),
        Path("C:/Program Files/ffmpeg/bin/ffmpeg.exe"),
    ]
    for path in candidates:
        if path.is_file():
            return str(path)

    winget_pkgs = home / "AppData/Local/Microsoft/WinGet/Packages"
    if winget_pkgs.is_dir():
        for exe in winget_pkgs.glob("*FFmpeg*/**/bin/ffmpeg.exe"):
            if exe.is_file():
                return str(exe)

    return None


def get_lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def sanitize_filename(name: str, max_len: int = 80) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", name or "audio")
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        cleaned = "extracted-audio"
    return cleaned[:max_len].strip()


def sanitize_error(msg: str) -> str:
    msg = re.sub(r"\x1b\[[0-9;]*m", "", msg or "")
    # Strip internal filesystem paths if any appear in error output
    msg = re.sub(r"(/[a-zA-Z0-9._-]+){2,}", "[path]", msg)
    msg = re.sub(r"[A-Za-z]:\\[^\s]+", "[path]", msg)
    return msg[:300] or "Extraction failed. Please check the link and try again."


def _is_ip_public(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return ip.is_global and not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_url(url: str) -> str:
    """Validate URL syntax and block SSRF to private/loopback/link-local addresses."""
    url = (url or "").strip()
    if len(url) > 2048:
        raise HTTPException(status_code=400, detail="URL is too long.")

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(
            status_code=400,
            detail="Please enter a valid http:// or https:// video link.",
        )

    if parsed.username or parsed.password:
        raise HTTPException(
            status_code=400,
            detail="URLs with embedded credentials are not allowed.",
        )

    host = parsed.hostname.lower().rstrip(".")
    if host in ("localhost", "ip6-localhost", "ip6-loopback") or host.endswith((".local", ".internal", ".localhost")):
        raise HTTPException(
            status_code=400,
            detail="Local or private network URLs are not permitted.",
        )

    # Direct IP literal check
    try:
        ipaddress.ip_address(host)
        if not _is_ip_public(host):
            raise HTTPException(
                status_code=400,
                detail="Private or reserved IP addresses are not permitted.",
            )
        return url
    except ValueError:
        pass

    # DNS resolution check to prevent SSRF via private-IP hostnames
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise HTTPException(
            status_code=400,
            detail="Could not resolve that domain name.",
        )

    if not infos:
        raise HTTPException(status_code=400, detail="Could not resolve that domain name.")

    for family, _, _, _, sockaddr in infos:
        ip_str = sockaddr[0]
        if not _is_ip_public(ip_str):
            raise HTTPException(
                status_code=400,
                detail="Private or internal network destinations are not permitted.",
            )

    return url


def _duration_filter(info: dict, *, incomplete: bool = False) -> Optional[str]:
    if info.get("is_live"):
        return "Live streams are not supported for audio extraction."
    dur = info.get("duration")
    if dur and dur > MAX_DURATION_SECONDS:
        return f"Video exceeds the {MAX_DURATION_SECONDS // 3600}-hour maximum duration."
    return None


def load_history() -> None:
    if not HISTORY_FILE.is_file():
        return
    try:
        data = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
        for item in data:
            file_path = item.get("file_path")
            if item.get("status") == "ready" and file_path and Path(file_path).is_file():
                jobs[item["id"]] = item
    except Exception:
        pass


def save_history() -> None:
    ready_items = [
        j for j in jobs.values()
        if j.get("status") == "ready" and j.get("file_path") and Path(j["file_path"]).is_file()
    ]
    ready_items.sort(key=lambda x: x.get("created_at", 0), reverse=True)
    ready_items = ready_items[:MAX_HISTORY_ITEMS]
    try:
        HISTORY_FILE.write_text(json.dumps(ready_items, indent=2), encoding="utf-8")
    except Exception:
        pass


def cleanup_old_files() -> None:
    now = time.time()
    to_remove = []
    for job_id, job in list(jobs.items()):
        if job.get("status") == "ready" and now - job.get("created_at", now) > FILE_TTL_SECONDS:
            fp = job.get("file_path")
            if fp and Path(fp).is_file():
                try:
                    Path(fp).unlink()
                except OSError:
                    pass
            to_remove.append(job_id)
    for job_id in to_remove:
        jobs.pop(job_id, None)
    if to_remove:
        save_history()


def public_job(job: dict) -> dict:
    return {
        "id": job["id"],
        "url": job["url"],
        "format": job["format"],
        "bitrate": job["bitrate"],
        "status": job["status"],
        "stage": job.get("stage", ""),
        "progress": job.get("progress", 0),
        "title": job.get("title", ""),
        "uploader": job.get("uploader", ""),
        "platform": job.get("platform", ""),
        "duration": job.get("duration"),
        "thumbnail": job.get("thumbnail", ""),
        "filename": job.get("filename", ""),
        "file_size": job.get("file_size", 0),
        "error": job.get("error"),
        "created_at": job.get("created_at"),
        "stream_url": f"/api/jobs/{job['id']}/stream" if job["status"] == "ready" else None,
        "download_url": f"/api/jobs/{job['id']}/download" if job["status"] == "ready" else None,
    }


class ProbeRequest(BaseModel):
    url: str = Field(..., max_length=2048)


class ExtractRequest(BaseModel):
    url: str = Field(..., max_length=2048)
    format: Literal["mp3", "m4a"] = "mp3"
    bitrate: Literal["128", "192", "320"] = Field(default="192")


def _probe_sync(url: str) -> dict:
    if yt_dlp is None:
        raise RuntimeError("yt-dlp is not installed on the server.")
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "extract_flat": False,
        "socket_timeout": 20,
        "allowed_extractors": ["default", "-generic:impersonate"],
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)
        if not info:
            raise RuntimeError("Could not read metadata from that link.")
        if "entries" in info and info["entries"]:
            info = info["entries"][0]
        return {
            "title": info.get("title") or "Untitled Video",
            "uploader": info.get("uploader") or info.get("channel") or info.get("extractor_key") or "",
            "platform": info.get("extractor_key") or urlparse(url).netloc,
            "duration": info.get("duration"),
            "thumbnail": info.get("thumbnail") or "",
            "webpage_url": info.get("webpage_url") or url,
        }


def _extract_sync(job_id: str) -> None:
    job = jobs[job_id]
    try:
        if yt_dlp is None:
            raise RuntimeError("yt-dlp is not installed on the server.")

        ffmpeg_path = find_ffmpeg()
        if not ffmpeg_path:
            raise RuntimeError("FFmpeg was not found on the server.")

        ffmpeg_dir = str(Path(ffmpeg_path).parent)
        job["status"] = "processing"
        job["stage"] = "Fetching video info..."
        job["progress"] = 5

        out_template = str(DOWNLOADS_DIR / f"{job_id}.%(ext)s")

        def progress_hook(d: dict) -> None:
            status = d.get("status")
            if status == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                downloaded = d.get("downloaded_bytes") or 0
                if total > 0:
                    pct = min(82, int(10 + (downloaded / total) * 72))
                    job["progress"] = pct
                job["stage"] = "Downloading audio stream..."
            elif status == "finished":
                job["progress"] = 85
                job["stage"] = f"Converting to {job['format'].upper()} ({job['bitrate']} kbps)..."

        def postprocessor_hook(d: dict) -> None:
            if d.get("status") == "started":
                job["progress"] = 90
                job["stage"] = f"Encoding {job['format'].upper()}..."
            elif d.get("status") == "finished":
                job["progress"] = 98
                job["stage"] = "Finalizing file..."

        ydl_opts = {
            "format": "bestaudio/best",
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "outtmpl": out_template,
            "ffmpeg_location": ffmpeg_dir,
            "max_filesize": MAX_FILESIZE_BYTES,
            "match_filter": _duration_filter,
            "progress_hooks": [progress_hook],
            "postprocessor_hooks": [postprocessor_hook],
            "socket_timeout": 30,
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": job["format"],
                    "preferredquality": job["bitrate"],
                },
                {
                    "key": "FFmpegMetadata",
                    "add_metadata": True,
                },
            ],
        }

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(job["url"], download=True)
            if info and "entries" in info and info["entries"]:
                info = info["entries"][0]

        expected_file = DOWNLOADS_DIR / f"{job_id}.{job['format']}"
        if not expected_file.is_file():
            matches = [
                p for p in DOWNLOADS_DIR.glob(f"{job_id}.*")
                if p.suffix.lower() in (".mp3", ".m4a", ".aac", ".opus", ".wav")
            ]
            if not matches:
                raise RuntimeError("Audio conversion finished, but output file was not created.")
            expected_file = matches[0]

        title = (info or {}).get("title") or "Extracted Audio"
        safe_title = sanitize_filename(title)
        ext = expected_file.suffix.lstrip(".")

        job["title"] = title
        job["uploader"] = (info or {}).get("uploader") or (info or {}).get("channel") or ""
        job["platform"] = (info or {}).get("extractor_key") or urlparse(job["url"]).netloc
        job["duration"] = (info or {}).get("duration")
        job["thumbnail"] = (info or {}).get("thumbnail") or ""
        job["file_path"] = str(expected_file)
        job["filename"] = f"{safe_title}.{ext}"
        job["file_size"] = expected_file.stat().st_size
        job["progress"] = 100
        job["stage"] = "Ready"
        job["status"] = "ready"
        save_history()

    except Exception as exc:
        job["status"] = "error"
        job["stage"] = "Failed"
        job["error"] = sanitize_error(str(exc))


@app.on_event("startup")
def on_startup() -> None:
    load_history()
    cleanup_old_files()


@app.get("/api/health")
async def health():
    ffmpeg_path = find_ffmpeg()
    payload = {
        "ok": bool(yt_dlp and ffmpeg_path),
        "yt_dlp": bool(yt_dlp),
        "ffmpeg": bool(ffmpeg_path),
        "auth_required": bool(API_KEY),
    }
    if not IS_CLOUD:
        lan_ip = get_lan_ip()
        port = int(os.environ.get("PORT", "8000"))
        payload["lan_ip"] = lan_ip
        payload["lan_url"] = f"http://{lan_ip}:{port}"
    return payload


@app.post("/api/probe", dependencies=[Depends(require_api_key)])
async def probe(req: ProbeRequest, request: Request):
    check_rate_limit(request, "probe", RATE_LIMIT_PROBE_MAX)
    url = validate_url(req.url)
    loop = asyncio.get_running_loop()
    try:
        data = await loop.run_in_executor(executor, _probe_sync, url)
        return data
    except Exception as exc:
        raise HTTPException(status_code=422, detail=sanitize_error(str(exc)))


@app.post("/api/extract", dependencies=[Depends(require_api_key)])
async def extract(req: ExtractRequest, request: Request):
    check_rate_limit(request, "extract", RATE_LIMIT_EXTRACT_MAX)
    url = validate_url(req.url)
    cleanup_old_files()

    active_count = sum(1 for j in jobs.values() if j.get("status") in ("queued", "processing"))
    if active_count >= MAX_CONCURRENT_JOBS:
        raise HTTPException(
            status_code=429,
            detail="Server is busy with other extractions. Please try again in a moment.",
        )

    job_id = uuid.uuid4().hex[:12]
    jobs[job_id] = {
        "id": job_id,
        "url": url,
        "format": req.format,
        "bitrate": req.bitrate,
        "status": "queued",
        "stage": "Starting extraction...",
        "progress": 2,
        "title": "",
        "uploader": "",
        "platform": "",
        "duration": None,
        "thumbnail": "",
        "filename": "",
        "file_size": 0,
        "file_path": "",
        "error": None,
        "created_at": time.time(),
    }

    loop = asyncio.get_running_loop()
    loop.run_in_executor(executor, _extract_sync, job_id)
    return public_job(jobs[job_id])


@app.get("/api/jobs/{job_id}", dependencies=[Depends(require_api_key)])
async def get_job(job_id: str):
    if not re.fullmatch(r"[a-f0-9]{12}", job_id):
        raise HTTPException(status_code=400, detail="Invalid job ID.")
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found.")
    return public_job(job)


def _get_ready_file(job_id: str) -> tuple[dict, Path]:
    if not re.fullmatch(r"[a-f0-9]{12}", job_id):
        raise HTTPException(status_code=400, detail="Invalid job ID.")
    job = jobs.get(job_id)
    if not job or job.get("status") != "ready":
        raise HTTPException(status_code=404, detail="Audio file is not ready.")
    path = Path(job["file_path"]).resolve()
    if DOWNLOADS_DIR.resolve() not in path.parents or not path.is_file():
        raise HTTPException(status_code=404, detail="Audio file no longer exists on server.")
    return job, path


@app.get("/api/jobs/{job_id}/stream", dependencies=[Depends(require_api_key)])
async def stream_audio(job_id: str):
    job, path = _get_ready_file(job_id)
    media_type = "audio/mpeg" if path.suffix.lower() == ".mp3" else "audio/mp4"
    return FileResponse(path, media_type=media_type)


@app.get("/api/jobs/{job_id}/download", dependencies=[Depends(require_api_key)])
async def download_audio(job_id: str):
    job, path = _get_ready_file(job_id)
    media_type = "audio/mpeg" if path.suffix.lower() == ".mp3" else "audio/mp4"
    filename = job.get("filename") or path.name
    ascii_name = filename.encode("ascii", "ignore").decode("ascii") or f"audio{path.suffix}"
    encoded_name = quote(filename)
    headers = {
        "Content-Disposition": f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{encoded_name}"
    }
    return FileResponse(path, media_type=media_type, headers=headers)


@app.get("/api/history", dependencies=[Depends(require_api_key)])
async def get_history():
    cleanup_old_files()
    items = [
        public_job(j)
        for j in jobs.values()
        if j.get("status") == "ready" and j.get("file_path") and Path(j["file_path"]).is_file()
    ]
    items.sort(key=lambda x: x.get("created_at") or 0, reverse=True)
    return {"items": items}


@app.delete("/api/jobs/{job_id}", dependencies=[Depends(require_api_key)])
async def delete_job(job_id: str):
    if not re.fullmatch(r"[a-f0-9]{12}", job_id):
        raise HTTPException(status_code=400, detail="Invalid job ID.")
    job = jobs.pop(job_id, None)
    if not job:
        raise HTTPException(status_code=404, detail="Track not found.")
    fp = job.get("file_path")
    if fp:
        path = Path(fp).resolve()
        if DOWNLOADS_DIR.resolve() in path.parents and path.is_file():
            try:
                path.unlink()
            except OSError:
                pass
    save_history()
    return JSONResponse({"deleted": True, "id": job_id})


# Serve PWA static files when present (optional for API-only cloud engine deploys)
if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/manifest.webmanifest")
    async def manifest():
        return FileResponse(
            STATIC_DIR / "manifest.webmanifest",
            media_type="application/manifest+json",
        )

    @app.get("/sw.js")
    async def service_worker():
        return FileResponse(
            STATIC_DIR / "sw.js",
            media_type="application/javascript",
        )

    @app.get("/")
    async def index():
        return FileResponse(STATIC_DIR / "index.html")
else:
    @app.get("/")
    async def root_status():
        return {"service": "AudioExtractor Engine", "status": "ok", "health": "/api/health"}


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", "8000"))
    lan = get_lan_ip()
    print(f"\n  AudioExtractor running!")
    print(f"  Local:  http://127.0.0.1:{port}")
    print(f"  iPhone: http://{lan}:{port}\n")
    uvicorn.run("server:app", host="0.0.0.0", port=port, reload=False)
