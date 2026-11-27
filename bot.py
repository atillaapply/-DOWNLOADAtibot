#!/usr/bin/env python3
"""
Telegram downloader bot.

Send it a link (Instagram, YouTube, TikTok, X/Twitter, Pinterest, Facebook,
Reddit, SoundCloud, ...) and it sends the media back.

  * yt-dlp      -> videos and audio (YouTube, TikTok, X, Facebook, ...)
  * gallery-dl  -> photos, carousels, Instagram stories and highlights

All settings come from environment variables (see README.md and .env.example).
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import ipaddress
import json
import logging
import os
import re
import shutil
import signal
import sys
import tempfile
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import urlparse

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputFile,
    InputMediaPhoto,
    InputMediaVideo,
    Message,
    MessageEntity,
    Update,
)
from telegram.constants import ChatAction, ChatMemberStatus
from telegram.error import BadRequest, RetryAfter, TelegramError
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

log = logging.getLogger("downloader-bot")


# ───────────────────────────── settings ─────────────────────────────

def _load_dotenv(path: str = ".env") -> None:
    """Tiny .env loader for running on a PC (on Railway, variables come from the dashboard)."""
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_dotenv()


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "").strip() or default)
    except ValueError:
        return default


def _bool(name: str, default: bool) -> bool:
    value = os.getenv(name, "").strip().lower()
    return default if not value else value not in {"0", "false", "no", "off"}


def _ids(name: str) -> set[int]:
    return {int(x) for x in re.findall(r"\d+", os.getenv(name, ""))}


def _channel(value: str) -> str:
    """'@name', 'name' or 't.me/name' -> '@name'; numeric chat IDs are kept as they are."""
    value = value.strip()
    if re.fullmatch(r"-?\d+", value):
        return value
    match = re.search(r"(?:t\.me/|@)?([A-Za-z][A-Za-z0-9_]{3,})/?$", value)
    return "@" + match.group(1) if match else ""


BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_IDS = _ids("ADMIN_ID")             # your numeric Telegram ID(s), comma-separated
ALLOWED_USERS = _ids("ALLOWED_USERS")    # empty = everyone can use the bot
FORCE_JOIN = _channel(os.getenv("FORCE_JOIN", ""))  # users must join this channel first
CAPTION = os.getenv("CAPTION", "").strip()          # added under the first file
PROXY = os.getenv("PROXY", "").strip()
ALL_STORIES = _bool("ALL_STORIES", True)  # one story link -> all current stories of that page
MAX_RES = _int("MAX_RES", 720)
MAX_ITEMS = max(1, _int("MAX_ITEMS", 25))
MAX_JOBS = max(1, _int("MAX_JOBS", 3))
DOWNLOAD_TIMEOUT = max(30, _int("DOWNLOAD_TIMEOUT", 600))

MAX_BYTES = 50 * 1000 * 1000        # Telegram: a bot can upload at most 50 MB per file
PHOTO_MAX_BYTES = 10 * 1000 * 1000  # ... and at most 10 MB per photo

DATA_DIR = Path(os.getenv("DATA_DIR") or ("/data" if os.path.isdir("/data") else "data"))
COOKIES_FILE = DATA_DIR / "cookies.txt"
WORK_DIR = Path(os.getenv("WORK_DIR") or Path(tempfile.gettempdir()) / "dlbot")

UPLOAD_TIMEOUTS = {"read_timeout": 300, "write_timeout": 300, "connect_timeout": 30, "pool_timeout": 60}

PHOTO_EXT = {".jpg", ".jpeg", ".png", ".webp"}
VIDEO_EXT = {".mp4", ".m4v", ".mov", ".webm", ".mkv"}
AUDIO_EXT = {".mp3", ".m4a", ".aac", ".ogg", ".opus", ".flac", ".wav"}
MEDIA_EXT = PHOTO_EXT | VIDEO_EXT | AUDIO_EXT | {".gif"}
# yt-dlp leftovers if a merge was interrupted: "title [id].f137.mp4", "title [id].temp.mp4"
TEMP_NAME = re.compile(r"\]\.(?:temp|f[^.\s]+)\.[^.]+$|\.(?:part|ytdl)$", re.IGNORECASE)

JOBS = asyncio.Semaphore(MAX_JOBS)  # downloads running at the same time
ACTIVE: set[int] = set()            # users who already have a download running

MEMBER_STATUSES = {ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.MEMBER}


# ───────────────────────────── texts ─────────────────────────────

def fa(number: int | str) -> str:
    """Latin digits -> Persian digits."""
    return str(number).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))


LIMIT_MB = fa(MAX_BYTES // 1_000_000)

TXT_START = (
    "سلام 👋\n"
    "لینک هر پست، ریلز، استوری یا ویدیویی رو بفرست تا برات دانلودش کنم.\n\n"
    "✅ اینستاگرام • یوتیوب • تیک‌تاک • ایکس (توییتر) • پینترست • فیسبوک • ردیت • ساندکلاد و کلی سایت دیگه\n\n"
    "🎵 فقط صدا (MP3) می‌خوای؟ بنویس:\n/mp3 لینک"
)
TXT_NO_LINK = "یه لینک بفرست 🙂\nمثلاً لینک یه پست اینستاگرام یا ویدیوی یوتیوب."
TXT_MP3_USAGE = "لینک رو جلوی دستور بنویس، مثلاً:\n/mp3 https://youtu.be/xxxx"
TXT_BAD_LINK = "❌ این لینک معتبر نیست."
TXT_BUSY = "⏳ یه لحظه صبر کن دانلود قبلی‌ات تموم بشه، بعد لینک بعدی رو بفرست."
TXT_QUEUED = "🕐 توی صفی، چند لحظه صبر کن…"
TXT_DOWNLOADING = "⏳ در حال دانلود…"
TXT_UPLOADING = "📤 در حال ارسال…"
TXT_PRIVATE = "⛔️ این ربات خصوصیه."
TXT_JOIN = "🙏 برای استفاده از ربات اول عضو کانال شو، بعد لینک رو دوباره بفرست."
TXT_SKIPPED = "⚠️ {n} فایل چون از {mb} مگابایت بزرگ‌تر بود ارسال نشد."

ERR_GENERIC = "❌ دانلود نشد. لینک رو چک کن و دوباره امتحان کن."
ERR_TOO_BIG = f"😕 حجم فایل بیشتر از {LIMIT_MB} مگابایته و تلگرام اجازه نمی‌ده ربات فایل بزرگ‌تر بفرسته."
ERR_TIMEOUT = "⏱ دانلود بیش از حد طول کشید و متوقف شد."
ERR_LOGIN = "🔒 این محتوا خصوصیه یا سایت برای دانلودش ورود به حساب می‌خواد."
ERR_UNSUPPORTED = "🤷‍♂️ این لینک پشتیبانی نمی‌شه یا فایلی توش پیدا نکردم."
ERR_LIVE = "🔴 پخش زنده رو نمی‌شه دانلود کرد."
HINT_ADMIN_COOKIES = "\n\n👑 ادمین: فایل cookies.txt یه اکانت فرعی رو برای ربات بفرست تا درست بشه."

TXT_COOKIE_SAVED = "✅ کوکی ذخیره شد ({count} مورد)\n🌐 سایت‌ها: {sites}\n🧹 پیام فایل رو پاک کردم که امن بمونه."
TXT_COOKIE_BAD = "❌ این فایل کوکی معتبر نیست. باید cookies.txt با فرمت Netscape باشه."
TXT_COOKIE_LIST = "🍪 کوکی دارم برای: {sites}"
TXT_COOKIE_NONE = "🍪 هنوز کوکی‌ای ذخیره نشده. فایل cookies.txt رو همین‌جا بفرست."
TXT_COOKIE_CLEARED = "🗑 همه‌ی کوکی‌ها پاک شد."


# ───────────────────────────── links ─────────────────────────────

URL_RE = re.compile(r"https?://[^\s<>\"'«»]+", re.IGNORECASE)
_TRAILING = ".,;:!?)]}'\"،؛»…"
STORY_RE = re.compile(
    r"^(https?://(?:www\.)?instagram\.com/stories/(?!highlights/)[^/?#]+)/\d+", re.IGNORECASE
)


def clean_url(url: str) -> str:
    url = url.strip().rstrip(_TRAILING)
    if not re.match(r"(?i)https?://", url):
        url = "https://" + url
    return url


def find_url(message: Message) -> str | None:
    # Telegram already detects links in the text (also ones written without https://)
    entities = message.parse_entities([MessageEntity.URL, MessageEntity.TEXT_LINK])
    for entity, text in entities.items():
        url = entity.url if entity.type == MessageEntity.TEXT_LINK else text
        if url:
            return clean_url(url)
    match = URL_RE.search(message.text or message.caption or "")
    return clean_url(match.group(0)) if match else None


def host_of(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def is_safe_url(url: str) -> bool:
    """Only public http(s) links: never localhost or private-network addresses."""
    try:
        parts = urlparse(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or "." not in host:
        return False
    if host.endswith((".local", ".localhost", ".internal")):
        return False
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        # Not a normal IP. Refuse numeric tricks like "127.1"; allow ordinary domain names.
        return not re.fullmatch(r"[\d.]+", host)


def is_instagram(url: str) -> bool:
    host = host_of(url)
    return host == "instagram.com" or host.endswith(".instagram.com")


def gallery_url(url: str) -> str:
    """With ALL_STORIES, a link to one story fetches all current stories of that account."""
    match = STORY_RE.match(url) if ALL_STORIES else None
    return match.group(1) + "/" if match else url


# ───────────────────────────── downloading ─────────────────────────────

async def run(cmd: list[str], timeout: float, merge_stderr: bool = True) -> tuple[int | None, str]:
    """Run a command and return (exit code, output). Exit code None means it timed out."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT if merge_stderr else asyncio.subprocess.DEVNULL,
            start_new_session=True,  # lets us stop ffmpeg & co. together with the tool
        )
    except OSError as exc:
        return 127, f"cannot start {cmd[0]}: {exc}"
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            if hasattr(os, "killpg"):
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        await proc.wait()
        if isinstance(exc, asyncio.CancelledError):
            raise
        return None, "TIMEOUT"
    return proc.returncode, out.decode("utf-8", "replace")


def ytdlp_cmd(url: str, out_dir: Path, audio: bool, cookies: Path | None) -> list[str]:
    cmd = [
        sys.executable, "-m", "yt_dlp",
        "--no-playlist", "--playlist-items", f"1-{MAX_ITEMS}",
        "--match-filters", "!is_live",
        "--max-filesize", str(MAX_BYTES),
        "--no-mtime", "--no-progress",
        "--socket-timeout", "30", "--retries", "3",
        "-P", str(out_dir), "-o", "%(title).70s [%(id)s].%(ext)s",
    ]
    if audio:
        cmd += ["-f", "ba/b", "-x", "--audio-format", "mp3", "--audio-quality", "192K", "--embed-metadata"]
    else:
        # Best quality up to MAX_RES that still fits in Telegram's limit; H.264 plays everywhere.
        video_max = MAX_BYTES * 7 // 10  # leave room for the audio track
        fits_v = f"[filesize<?{video_max}][filesize_approx<?{video_max}]"
        fits = f"[filesize<?{MAX_BYTES}][filesize_approx<?{MAX_BYTES}]"
        cmd += [
            "-f", f"bv*[ext=mp4]{fits_v}+ba[ext=m4a]/b[ext=mp4]{fits}/bv*{fits_v}+ba/b{fits}/b",
            "-S", f"res:{MAX_RES},vcodec:h264",
            "--merge-output-format", "mp4",
        ]
    if cookies:
        cmd += ["--cookies", str(cookies)]
    if PROXY:
        cmd += ["--proxy", PROXY]
    return cmd + ["--", url]


def gallerydl_cmd(url: str, out_dir: Path, cookies: Path | None) -> list[str]:
    cmd = [
        sys.executable, "-m", "gallery_dl",
        "-D", str(out_dir), "--no-mtime",
        "--range", f"1-{MAX_ITEMS}", "--filesize-max", str(MAX_BYTES),
        "--sleep-request", "1.0-2.0",
    ]
    if cookies:
        cmd += ["--cookies", str(cookies)]
    if PROXY:
        cmd += ["--proxy", PROXY]
    return cmd + ["--", url]


def collect_files(folder: Path) -> list[Path]:
    """Finished media files, oldest first (= the order they were downloaded in)."""
    files = [
        p for p in folder.rglob("*")
        if p.is_file() and p.suffix.lower() in MEDIA_EXT and not TEMP_NAME.search(p.name)
    ]
    files.sort(key=lambda p: (p.stat().st_mtime_ns, p.name))
    return files


def explain_error(output: str) -> str:
    text = output.lower()
    if "max-filesize" in text or "file is larger than" in text:
        return ERR_TOO_BIG
    if "is_live" in text or "live event" in text:
        return ERR_LIVE
    login_words = ("login", "log in", "sign in", "cookies", "private", "http error 401", "rate-limit", "rate limit")
    if any(word in text for word in login_words):
        return ERR_LOGIN
    if any(word in text for word in ("unsupported url", "no suitable extractor", "no video")):
        return ERR_UNSUPPORTED
    return ERR_GENERIC


async def download(url: str, job_dir: Path, audio: bool) -> tuple[list[Path], str]:
    """Download into job_dir/files. Returns (files, error message)."""
    out_dir = job_dir / "files"
    out_dir.mkdir(parents=True, exist_ok=True)

    cookies = None
    if COOKIES_FILE.is_file():
        cookies = job_dir / "cookies.txt"  # private copy: the tools rewrite their cookie file
        shutil.copyfile(COOKIES_FILE, cookies)

    if audio:
        tools = ["yt-dlp"]
    elif is_instagram(url):
        tools = ["gallery-dl", "yt-dlp"]  # gallery-dl also gets photos, carousels and stories
    else:
        tools = ["yt-dlp", "gallery-dl"]  # gallery-dl as a fallback for photo-only posts

    outputs = []
    for tool in tools:
        if tool == "yt-dlp":
            cmd = ytdlp_cmd(url, out_dir, audio, cookies)
        else:
            cmd = gallerydl_cmd(gallery_url(url), out_dir, cookies)
        code, output = await run(cmd, DOWNLOAD_TIMEOUT)
        files = collect_files(out_dir)
        if code is None:
            log.warning("%s timed out after %ss: %s", tool, DOWNLOAD_TIMEOUT, url)
            return (files, "") if files else ([], ERR_TIMEOUT)
        if files:
            log.info("%s: %d file(s) for %s", tool, len(files), url)
            return files, ""
        log.warning("%s failed (exit %s) for %s\n%s", tool, code, url, output[-1500:])
        outputs.append(output)
    return [], explain_error("\n".join(outputs))


# ───────────────────────────── sending ─────────────────────────────

@dataclass
class Meta:
    width: int | None = None
    height: int | None = None
    duration: int | None = None
    title: str | None = None
    artist: str | None = None


def _rotation(stream: dict) -> int:
    values = [(stream.get("tags") or {}).get("rotate")]
    values += [side.get("rotation") for side in stream.get("side_data_list") or []]
    for value in values:
        with contextlib.suppress(TypeError, ValueError):
            if value is not None:
                return int(float(value))
    return 0


async def probe(path: Path) -> Meta:
    """Read size, duration and tags, so Telegram shows videos with the right shape."""
    code, out = await run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
        timeout=60,
        merge_stderr=False,
    )
    try:
        data = json.loads(out) if code == 0 else {}
    except json.JSONDecodeError:
        data = {}
    fmt = data.get("format") or {}
    tags = {str(k).lower(): v for k, v in (fmt.get("tags") or {}).items()}
    meta = Meta(title=tags.get("title") or None, artist=tags.get("artist") or None)
    with contextlib.suppress(KeyError, TypeError, ValueError):
        meta.duration = round(float(fmt["duration"]))
    for stream in data.get("streams") or []:
        if stream.get("codec_type") != "video" or (stream.get("disposition") or {}).get("attached_pic"):
            continue
        width, height = stream.get("width"), stream.get("height")
        if _rotation(stream) % 180 == 90:
            width, height = height, width
        meta.width, meta.height = width, height
        break
    return meta


def kind_of(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in PHOTO_EXT and path.stat().st_size <= PHOTO_MAX_BYTES:
        return "photo"
    if ext in (".mp4", ".m4v"):
        return "video"
    if ext in (".mp3", ".m4a"):
        return "audio"
    if ext == ".gif":
        return "animation"
    return "document"


def display_name(path: Path) -> str:
    return re.sub(r"\s*\[[^\]]*\]$", "", path.stem).strip() or path.stem


async def with_retry(action: Callable[[], Awaitable[object]], tries: int = 3) -> None:
    for attempt in range(tries):
        try:
            await action()
            return
        except RetryAfter as exc:  # Telegram flood control: wait and try again
            if attempt == tries - 1:
                raise
            wait = exc.retry_after
            seconds = wait.total_seconds() if hasattr(wait, "total_seconds") else float(wait)
            await asyncio.sleep(seconds + 1)


async def send_one(msg: Message, path: Path, kind: str, caption: str | None) -> bool:
    async def upload(as_kind: str) -> None:
        meta = await probe(path) if as_kind in ("video", "audio") else Meta()
        with path.open("rb") as fh:
            media = InputFile(fh, filename=path.name, read_file_handle=False)
            if as_kind == "photo":
                await msg.reply_photo(media, caption=caption, **UPLOAD_TIMEOUTS)
            elif as_kind == "video":
                await msg.reply_video(
                    media, caption=caption, supports_streaming=True,
                    width=meta.width, height=meta.height, duration=meta.duration, **UPLOAD_TIMEOUTS,
                )
            elif as_kind == "audio":
                await msg.reply_audio(
                    media, caption=caption, title=meta.title or display_name(path),
                    performer=meta.artist, duration=meta.duration, **UPLOAD_TIMEOUTS,
                )
            elif as_kind == "animation":
                await msg.reply_animation(media, caption=caption, **UPLOAD_TIMEOUTS)
            else:
                await msg.reply_document(media, caption=caption, **UPLOAD_TIMEOUTS)

    try:
        await with_retry(lambda: upload(kind))
        return True
    except BadRequest as exc:  # Telegram refused it in this form (size, format...)
        if kind == "document":
            log.warning("Could not send %s: %s", path.name, exc)
            return False
        log.info("Sending %s as %s failed (%s), sending it as a file", path.name, kind, exc)
    except TelegramError as exc:  # network trouble: don't resend, it may have arrived
        log.warning("Could not send %s: %s", path.name, exc)
        return False
    try:
        await with_retry(lambda: upload("document"))
        return True
    except TelegramError as exc:
        log.warning("Could not send %s: %s", path.name, exc)
        return False


async def send_album(msg: Message, paths: list[Path], caption: str | None) -> int:
    if len(paths) == 1:
        return int(await send_one(msg, paths[0], kind_of(paths[0]), caption))

    async def upload() -> None:
        metas = {p: await probe(p) for p in paths if kind_of(p) == "video"}
        with ExitStack() as stack:
            media: list[InputMediaPhoto | InputMediaVideo] = []
            for i, path in enumerate(paths):
                fh = stack.enter_context(path.open("rb"))
                file = InputFile(fh, filename=path.name, attach=True, read_file_handle=False)
                cap = caption if i == 0 else None
                if path in metas:
                    meta = metas[path]
                    media.append(InputMediaVideo(
                        file, caption=cap, supports_streaming=True,
                        width=meta.width, height=meta.height, duration=meta.duration,
                    ))
                else:
                    media.append(InputMediaPhoto(file, caption=cap))
            await msg.reply_media_group(media, **UPLOAD_TIMEOUTS)

    try:
        await with_retry(upload)
        return len(paths)
    except BadRequest as exc:
        log.info("Album failed (%s), sending the files one by one", exc)
    except TelegramError as exc:
        log.warning("Album failed: %s", exc)
        return 0
    sent = 0
    for i, path in enumerate(paths):
        sent += await send_one(msg, path, kind_of(path), caption if i == 0 else None)
    return sent


async def send_files(msg: Message, files: list[Path]) -> tuple[int, int]:
    """Send files in order; photos and videos go out as albums of up to 10.
    Returns (sent, skipped because too big)."""
    sent = skipped = 0
    caption: str | None = CAPTION or None
    album: list[Path] = []

    async def flush() -> None:
        nonlocal sent, caption, album
        if album:
            batch, album = album, []
            count = await send_album(msg, batch, caption)
            if count:
                caption = None
            sent += count

    for path in files[:MAX_ITEMS]:
        size = path.stat().st_size
        if size == 0:
            continue
        if size > MAX_BYTES:
            skipped += 1
            continue
        kind = kind_of(path)
        if kind in ("photo", "video"):
            album.append(path)
            if len(album) == 10:
                await flush()
        else:
            await flush()
            if await send_one(msg, path, kind, caption):
                sent += 1
                caption = None
    await flush()
    return sent, skipped


async def safe_edit(msg: Message, text: str) -> None:
    with contextlib.suppress(TelegramError):
        await msg.edit_text(text)


async def safe_delete(msg: Message) -> None:
    with contextlib.suppress(TelegramError):
        await msg.delete()


# ───────────────────────────── cookies (admin) ─────────────────────────────

COOKIE_HEADER = "# Netscape HTTP Cookie File\n# Saved by the downloader bot\n\n"


def parse_cookies(text: str) -> dict[tuple[str, str, str], str]:
    """Netscape cookies.txt -> {(domain, path, name): line}"""
    jar: dict[tuple[str, str, str], str] = {}
    for line in text.splitlines():
        if not line.strip() or (line.startswith("#") and not line.startswith("#HttpOnly_")):
            continue
        fields = line.split("\t")
        if len(fields) != 7:
            continue
        domain = fields[0].removeprefix("#HttpOnly_").lower()
        jar[(domain, fields[2], fields[5])] = line
    return jar


def load_cookie_jar() -> dict[tuple[str, str, str], str]:
    try:
        return parse_cookies(COOKIES_FILE.read_text(encoding="utf-8"))
    except OSError:
        return {}


def save_cookie_jar(jar: dict[tuple[str, str, str], str]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = COOKIES_FILE.with_suffix(".tmp")
    tmp.write_text(COOKIE_HEADER + "\n".join(jar.values()) + "\n", encoding="utf-8")
    with contextlib.suppress(OSError):
        os.chmod(tmp, 0o600)
    os.replace(tmp, COOKIES_FILE)


def cookie_sites(jar: dict[tuple[str, str, str], str]) -> str:
    sites = sorted({".".join(domain.lstrip(".").split(".")[-2:]) for domain, _, _ in jar})
    return "، ".join(sites)


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


async def on_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, user = update.effective_message, update.effective_user
    if not msg or not user or not msg.document:
        return
    if not is_admin(user.id):
        await msg.reply_text(TXT_NO_LINK)
        return
    doc = msg.document
    if not (doc.file_name or "").lower().endswith(".txt") or (doc.file_size or 0) > 1_000_000:
        await msg.reply_text(TXT_COOKIE_BAD)
        return
    data = await (await doc.get_file()).download_as_bytearray()
    new = parse_cookies(bytes(data).decode("utf-8", "replace"))
    if not new:
        await msg.reply_text(TXT_COOKIE_BAD)
        return
    jar = load_cookie_jar()
    jar.update(new)  # merge: Instagram and YouTube cookies can be sent separately
    save_cookie_jar(jar)
    await safe_delete(msg)  # don't leave session cookies lying around in the chat
    await context.bot.send_message(
        msg.chat_id, TXT_COOKIE_SAVED.format(count=fa(len(new)), sites=cookie_sites(new))
    )


async def cmd_cookies(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    jar = load_cookie_jar()
    text = TXT_COOKIE_LIST.format(sites=cookie_sites(jar)) if jar else TXT_COOKIE_NONE
    await update.effective_message.reply_text(text)


async def cmd_clearcookies(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    COOKIES_FILE.unlink(missing_ok=True)
    await update.effective_message.reply_text(TXT_COOKIE_CLEARED)


# ───────────────────────────── handlers ─────────────────────────────

async def is_member(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> bool:
    try:
        member = await context.bot.get_chat_member(FORCE_JOIN, user_id)
    except TelegramError as exc:
        log.warning("Membership check in %s failed (is the bot an admin there?): %s", FORCE_JOIN, exc)
        return True  # a settings problem shouldn't lock everyone out
    return member.status in MEMBER_STATUSES or bool(getattr(member, "is_member", False))


async def allowed(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    msg, user = update.effective_message, update.effective_user
    if is_admin(user.id):
        return True
    if ALLOWED_USERS and user.id not in ALLOWED_USERS:
        await msg.reply_text(TXT_PRIVATE)
        return False
    if FORCE_JOIN and not await is_member(context, user.id):
        markup = None
        if FORCE_JOIN.startswith("@"):
            button = InlineKeyboardButton("📢 عضویت در کانال", url=f"https://t.me/{FORCE_JOIN[1:]}")
            markup = InlineKeyboardMarkup([[button]])
        await msg.reply_text(TXT_JOIN, reply_markup=markup)
        return False
    return True


async def run_job(msg: Message, url: str, audio: bool, admin: bool) -> None:
    log.info("Job from %s (audio=%s): %s", msg.chat_id, audio, url)
    status = await msg.reply_text(TXT_DOWNLOADING)
    job_dir = Path(tempfile.mkdtemp(prefix="job_", dir=WORK_DIR))
    try:
        queued = JOBS.locked()
        if queued:
            await safe_edit(status, TXT_QUEUED)
        async with JOBS:
            if queued:
                await safe_edit(status, TXT_DOWNLOADING)
            files, error = await download(url, job_dir, audio)
        if not files:
            if error == ERR_LOGIN and admin:
                error += HINT_ADMIN_COOKIES
            await safe_edit(status, error)
            return
        await safe_edit(status, TXT_UPLOADING)
        with contextlib.suppress(TelegramError):
            await msg.get_bot().send_chat_action(msg.chat_id, ChatAction.UPLOAD_DOCUMENT)
        sent, skipped = await send_files(msg, files)
        if not sent:
            await safe_edit(status, ERR_TOO_BIG if skipped else ERR_GENERIC)
        elif skipped:
            await safe_edit(status, TXT_SKIPPED.format(n=fa(skipped), mb=LIMIT_MB))
        else:
            await safe_delete(status)
    except Exception:
        log.exception("Job failed: %s", url)
        await safe_edit(status, ERR_GENERIC)
    finally:
        shutil.rmtree(job_dir, ignore_errors=True)


async def handle_link(update: Update, context: ContextTypes.DEFAULT_TYPE, audio: bool) -> None:
    msg, user = update.effective_message, update.effective_user
    if not msg or not user:
        return
    url = find_url(msg)
    if not url and msg.reply_to_message:  # "/mp3" sent as a reply to a message with a link
        url = find_url(msg.reply_to_message)
    if not url:
        await msg.reply_text(TXT_MP3_USAGE if audio else TXT_NO_LINK)
        return
    if not is_safe_url(url):
        await msg.reply_text(TXT_BAD_LINK)
        return
    if not await allowed(update, context):
        return
    if user.id in ACTIVE:
        await msg.reply_text(TXT_BUSY)
        return
    ACTIVE.add(user.id)
    try:
        await run_job(msg, url, audio, admin=is_admin(user.id))
    finally:
        ACTIVE.discard(user.id)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(TXT_START)


async def cmd_mp3(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await handle_link(update, context, audio=True)


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await handle_link(update, context, audio=False)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("Unhandled error", exc_info=context.error)


async def post_init(app: Application) -> None:
    await app.bot.set_my_commands([
        BotCommand("start", "شروع و راهنما"),
        BotCommand("mp3", "دانلود فقط صدا (MP3)"),
    ])
    log.info("Bot started as @%s", app.bot.username)


def main() -> None:
    logging.basicConfig(  # stdout, so Railway doesn't show normal messages as errors
        stream=sys.stdout, format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)

    if not BOT_TOKEN:
        sys.exit("BOT_TOKEN is not set. Get one from @BotFather and add it to the environment variables.")

    WORK_DIR.mkdir(parents=True, exist_ok=True)
    for leftover in WORK_DIR.glob("job_*"):  # left behind by a crash
        shutil.rmtree(leftover, ignore_errors=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    for module in ("yt_dlp", "gallery_dl"):
        if importlib.util.find_spec(module) is None:
            log.warning("Python package %s is missing: pip install -r requirements.txt", module)
    for tool, why in (("ffmpeg", "merging video and audio"), ("ffprobe", "video sizes"),
                      ("deno", "YouTube downloads")):
        if not shutil.which(tool):
            log.warning("%s not found; needed for %s", tool, why)
    log.info(
        "Admins: %d | allowed users: %s | force join: %s | cookies: %s | data dir: %s",
        len(ADMIN_IDS), len(ALLOWED_USERS) or "everyone", FORCE_JOIN or "off",
        "yes" if COOKIES_FILE.is_file() else "no", DATA_DIR,
    )

    app = Application.builder().token(BOT_TOKEN).concurrent_updates(True).post_init(post_init).build()
    private = filters.ChatType.PRIVATE & ~filters.UpdateType.EDITED_MESSAGE  # ignore edited messages
    app.add_handler(CommandHandler(["start", "help"], cmd_start, filters=private))
    app.add_handler(CommandHandler("mp3", cmd_mp3, filters=private))
    if ADMIN_IDS:
        admins = filters.User(user_id=list(ADMIN_IDS))
        app.add_handler(CommandHandler("cookies", cmd_cookies, filters=private & admins))
        app.add_handler(CommandHandler("clearcookies", cmd_clearcookies, filters=private & admins))
    app.add_handler(MessageHandler(private & filters.Document.ALL, on_document))
    app.add_handler(MessageHandler(private & filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)
    app.run_polling()  # links sent while the bot restarts are still answered


if __name__ == "__main__":
    main()
