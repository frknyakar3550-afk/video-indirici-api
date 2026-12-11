import asyncio
import logging
import os
import re
import shutil
import tempfile
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

logger = logging.getLogger("uvicorn.error")
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*m")
BASE_DIR = Path(__file__).resolve().parent
COOKIE_CANDIDATES = (
    Path("/etc/secrets/cookies.txt"),
    BASE_DIR / "cookies.txt",
)

app = FastAPI(
    title="Video Indirme API",
    description="YouTube, Instagram ve TikTok videolarını MP4 olarak indiren FastAPI servisi.",
    version="1.0.0",
)

SUPPORTED_DOMAINS = (
    "youtube.com",
    "youtu.be",
    "instagram.com",
    "instagr.am",
    "tiktok.com",
)
INSTAGRAM_DOMAINS = ("instagram.com", "instagr.am")


class DownloadRequest(BaseModel):
    url: str = Field(..., min_length=1, description="YouTube, Instagram veya TikTok video bağlantısı")


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={
            "error": "Geçersiz istek gövdesi",
            "detail": "İstek JSON formatında geçerli bir 'url' alanı içermelidir. Örnek: {\"url\": \"https://...\"}",
        },
    )


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "error": "İstek işlenemedi",
            "detail": exc.detail,
        },
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    return JSONResponse(
        status_code=500,
        content={
            "error": "Sunucu hatası",
            "detail": f"Beklenmeyen bir hata oluştu: {str(exc)}",
        },
    )


def validate_video_url(raw_url: str) -> str:
    url = raw_url.strip()
    parsed = urlparse(url)

    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(
            status_code=400,
            detail="Geçersiz URL formatı. Bağlantı 'http://' veya 'https://' ile başlamalıdır.",
        )

    host = (parsed.hostname or "").lower()
    if not any(host == domain or host.endswith(f".{domain}") for domain in SUPPORTED_DOMAINS):
        raise HTTPException(
            status_code=400,
            detail="Desteklenmeyen platform. Yalnızca YouTube, Instagram ve TikTok bağlantıları desteklenir.",
        )

    return url


def sanitize_filename(title: str, fallback: str = "video") -> str:
    cleaned = re.sub(r'[\\/*?:"<>|\r\n\t]+', "_", title).strip(" ._")
    if not cleaned:
        cleaned = fallback
    return cleaned[:120]


def strip_ansi(text: str) -> str:
    return ANSI_ESCAPE_RE.sub("", text).strip()


class YtdlpLogger:
    def __init__(self) -> None:
        self.errors: list[str] = []

    def debug(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        logger.warning("[yt-dlp] %s", strip_ansi(msg))

    def error(self, msg: str) -> None:
        cleaned = strip_ansi(msg)
        self.errors.append(cleaned)
        logger.error("[yt-dlp] %s", cleaned)


def is_instagram_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == domain or host.endswith(f".{domain}") for domain in INSTAGRAM_DOMAINS)


def cleanup_temp_dir(temp_dir: str) -> None:
    shutil.rmtree(temp_dir, ignore_errors=True)


def clear_temp_dir_contents(temp_dir: str) -> None:
    for entry in Path(temp_dir).iterdir():
        if entry.is_dir():
            shutil.rmtree(entry, ignore_errors=True)
        else:
            try:
                entry.unlink()
            except OSError:
                pass


def get_cookies_file() -> Path | None:
    for candidate in COOKIE_CANDIDATES:
        if candidate.is_file():
            return candidate
    return None


def _run_yt_dlp(
    url: str,
    temp_dir: str,
    ydl_logger: YtdlpLogger,
    cookie_file: Path | None = None,
) -> tuple[str, str]:
    output_template = os.path.join(temp_dir, "%(id)s.%(ext)s")

    ydl_opts = {
        "extractor_args": {"youtube": {"player_client": ["tv", "web_safari", "default"]}},
        "format": (
        "bestvideo[vcodec^=avc1][ext=mp4]+bestaudio[ext=m4a]/"
        "best[vcodec^=avc1][ext=mp4]/"
        "bv*[ext=mp4]+ba[ext=m4a]/"
        "b[ext=mp4]/"
        "bv*+ba/b"
    ),
        
        "merge_output_format": "mp4",
        "outtmpl": output_template,
        "noplaylist": True,
        "restrictfilenames": True,
        "logger": ydl_logger,
        "postprocessors": [
            {
                "key": "FFmpegVideoRemuxer",
                "preferedformat": "mp4",
            }
        ],
    }

    temp_cookie_name = "_cookies.txt"
    if cookie_file and cookie_file.is_file():
        temp_cookie_path = Path(temp_dir) / temp_cookie_name
        shutil.copyfile(cookie_file, temp_cookie_path)
        ydl_opts["cookiefile"] = str(temp_cookie_path)

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        if not info:
            raise ValueError("Video bilgisi alınamadı.")

        if "entries" in info and info["entries"]:
            info = next((entry for entry in info["entries"] if entry), None)
            if not info:
                raise ValueError("Bağlantıda indirilebilir video bulunamadı.")

        file_path = None
        requested_downloads = info.get("requested_downloads") or []
        if requested_downloads:
            candidate = requested_downloads[0].get("filepath")
            if candidate and os.path.isfile(candidate):
                file_path = candidate

        if not file_path:
            mp4_files = list(Path(temp_dir).glob("*.mp4"))
            if mp4_files:
                file_path = str(mp4_files[0])

        if not file_path:
            all_files = [
                p for p in Path(temp_dir).iterdir()
                if p.is_file() and p.name != temp_cookie_name
            ]
            if all_files:
                file_path = str(all_files[0])

        if not file_path or not os.path.isfile(file_path):
            raise FileNotFoundError("İndirilen video dosyası diskte bulunamadı.")

        title = info.get("title") or info.get("id") or "video"
        download_name = f"{sanitize_filename(str(title))}.mp4"
        return file_path, download_name


def download_video_to_temp(url: str, temp_dir: str, ydl_logger: YtdlpLogger) -> tuple[str, str]:
    cookie_file = get_cookies_file()
    try:
        return _run_yt_dlp(url, temp_dir, ydl_logger, cookie_file=cookie_file)
    except Exception as exc:
        if cookie_file is not None and is_instagram_url(url):
            logger.warning(
                "Instagram için cookies.txt (%s) ile indirme başarısız oldu (%s). Çerezsiz (fallback) tekrar deneniyor...",
                cookie_file,
                strip_ansi(str(exc)),
            )
            clear_temp_dir_contents(temp_dir)
            ydl_logger.errors.clear()
            return _run_yt_dlp(url, temp_dir, ydl_logger, cookie_file=None)
        raise


@app.get("/")
async def root() -> dict[str, str]:
    return {
        "status": "ok",
        "message": "Video İndirme API çalışıyor. Video indirmek için POST /download uç noktasını kullanın.",
    }


@app.post("/download")
async def download_video(payload: DownloadRequest, background_tasks: BackgroundTasks) -> Response:
    url = validate_video_url(payload.url)
    temp_dir = tempfile.mkdtemp(prefix="video_dl_")
    ydl_logger = YtdlpLogger()

    try:
        file_path, download_name = await asyncio.to_thread(download_video_to_temp, url, temp_dir, ydl_logger)
    except yt_dlp.utils.YoutubeDLError as exc:
        cleanup_temp_dir(temp_dir)
        raw_detail = strip_ansi(str(exc)) or (" | ".join(ydl_logger.errors) if ydl_logger.errors else "Bilinmeyen yt-dlp hatası")
        logger.error("yt-dlp indirme hatası (URL: %s): %s", url, raw_detail, exc_info=True)
        return JSONResponse(
            status_code=400,
            content={
                "error": "yt-dlp hatası",
                "detail": raw_detail,
                "url": url,
            },
        )
    except HTTPException:
        cleanup_temp_dir(temp_dir)
        raise
    except Exception as exc:
        cleanup_temp_dir(temp_dir)
        raw_detail = strip_ansi(str(exc))
        if ydl_logger.errors:
            raw_detail = f"{raw_detail} ({' | '.join(ydl_logger.errors)})"
        logger.error("Video indirme sırasında beklenmeyen hata (URL: %s): %s", url, raw_detail, exc_info=True)
        return JSONResponse(
            status_code=500,
            content={
                "error": "Video işleme hatası",
                "detail": raw_detail,
                "url": url,
            },
        )

    background_tasks.add_task(cleanup_temp_dir, temp_dir)

    return FileResponse(
        path=file_path,
        media_type="video/mp4",
        filename=download_name,
        background=background_tasks,
    )
