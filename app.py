import asyncio
import hashlib
import html
import io
import ipaddress
import json
import mimetypes
import os
import re
import time
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import qrcode
from qrcode.image.pure import PyPNGImage

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               StreamingResponse)
from fastapi.staticfiles import StaticFiles
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.types import InputMessagesFilterMusic

from cover_art import read_embedded_cover, thumbnail_edge
from lyrics import find_lyrics
from media_duration import read_duration

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
SESSION = os.environ["TG_SESSION"]
LEGACY_CHANNEL = (os.getenv("CHANNEL", "").strip().lstrip("@") or "tirok_words").lower()
CHANNELS = tuple(dict.fromkeys(
    part.strip().lstrip("@").lower()
    for part in (os.getenv("CHANNELS") or LEGACY_CHANNEL).split(",") if part.strip()
))
if not CHANNELS or any(not re.fullmatch(r"[a-z0-9_]+", channel) for channel in CHANNELS):
    raise ValueError("CHANNELS must contain Telegram channel usernames")
SITE_NAME = os.getenv("SITE_NAME", "").strip()
if not SITE_NAME or SITE_NAME.casefold() == "tirok music":
    SITE_NAME = "TT Music"
DEFAULT_THEME = os.getenv("DEFAULT_THEME", "terminal").strip().lower()
if DEFAULT_THEME not in ("terminal", "spotify", "cyberpunk", "study", "arcade", "minecraft", "omarchy", "windows11", "vicecity"):
    DEFAULT_THEME = "terminal"
FOOTER_TEXT = os.getenv("FOOTER_TEXT", "").strip()
FOOTER_LINKS = os.getenv("FOOTER_LINKS", "")  # "Label|https://url,Label 2|https://url2"
BASE = Path(__file__).resolve().parent
PAGE = (BASE / "templates" / "index.html").read_text(encoding="utf-8")
ASSET_VERSION = hashlib.sha256(
    PAGE.encode() + b"".join(
        (BASE / "static" / name).read_bytes()
        for name in ("style.css", "app.js", "sw.js", "icon.svg", "icon.png")
    )
).hexdigest()[:12]
channel_titles: dict[str, str] = {}
SYNC_SECONDS = int(os.getenv("SYNC_SECONDS", "900"))
PREFETCH = os.getenv("PREFETCH", "1") == "1"
MAX_USERS = int(os.getenv("MAX_USERS_PER_HOUR", "20"))
DATA = Path(os.getenv("DATA_DIR", "/data"))
channel_dirs = {
    channel: DATA if channel == LEGACY_CHANNEL else DATA / "channels" / channel
    for channel in CHANNELS
}
for directory in channel_dirs.values():
    (directory / "audio").mkdir(parents=True, exist_ok=True)

tg = TelegramClient(StringSession(SESSION), API_ID, API_HASH)


def parse_links(raw: str) -> list[dict]:
    out = []
    for part in raw.split(","):
        label, _, url = part.partition("|")
        label, url = label.strip(), url.strip()
        if label and url.lower().startswith(("http://", "https://")):
            out.append({"label": label, "url": url})
    return out


tracks: dict[str, dict[int, dict]] = {channel: {} for channel in CHANNELS}
locks: dict[tuple[str, int], asyncio.Lock] = {}
sem = asyncio.Semaphore(2)


def safe(s: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "_", s).strip() or "track"


def label(t: dict) -> str:
    return (f'{t["artist"]} - {t["title"]}' if t["artist"] else t["title"]) + t["ext"]


def resolve_channel(channel: str | None) -> str:
    if channel is None:
        return CHANNELS[0]
    if channel not in tracks:
        raise HTTPException(404, "unknown channel")
    return channel


def save_index(channel: str):
    directory = channel_dirs[channel]
    tmp = directory / "index.tmp"
    tmp.write_text(json.dumps(list(tracks[channel].values())))
    tmp.replace(directory / "index.json")


def audio_path(channel: str, track: dict) -> Path:
    return channel_dirs[channel] / "audio" / f"{track['id']}{track['ext']}"


def artwork_path(channel: str, track: dict) -> Path:
    return channel_dirs[channel] / "audio" / f"{track['id']}-{track.get('document_id') or 0}-cover-v2.jpg"


def cache_artwork(audio: Path, artwork: Path, minimum_edge: int) -> bool:
    if artwork.is_file():
        return True
    cover = read_embedded_cover(audio, minimum_edge)
    if not cover:
        return False
    tmp = artwork.with_suffix(".tmp")
    try:
        tmp.write_bytes(cover)
        tmp.replace(artwork)
    finally:
        tmp.unlink(missing_ok=True)
    return True


async def sync(channel: str):
    out = {}
    async for m in tg.iter_messages(channel, filter=InputMessagesFilterMusic):
        f = m.file
        if not f:
            continue
        ext = f.ext or ".mp3"
        duration = f.duration or 0
        if not duration:
            previous = tracks[channel].get(m.id, {})
            if previous.get("document_id") == getattr(m.document, "id", None):
                duration = previous.get("duration", 0)
            if not duration:
                duration = await asyncio.to_thread(read_duration, channel_dirs[channel] / "audio" / f"{m.id}{ext}")
        thumbs = getattr(m.document, "thumbs", None)
        out[m.id] = {
            "id": m.id,
            "title": f.title or (Path(f.name).stem if f.name else f"Track {m.id}"),
            "artist": f.performer or "",
            "duration": duration,
            "document_id": getattr(m.document, "id", None),
            "size": f.size or 0,
            "ext": ext,
            "date": m.date.isoformat(),
            "cover": bool(thumbs),
            "thumb_edge": thumbnail_edge(thumbs),
        }
    current = tracks[channel]
    for tid, track in out.items():
        previous = current.get(tid)
        if previous and previous.get("document_id") == track["document_id"]:
            if not track["duration"]:
                track["duration"] = previous["duration"]
            if previous.get("cover_checked"):
                track["cover_checked"] = True
                track["cover"] = track["cover"] or artwork_path(channel, track).is_file()
    tracks[channel] = out
    save_index(channel)


async def ensure(channel: str, tid: int) -> Path:
    track = tracks[channel].get(tid)
    if track is None:
        raise HTTPException(404, "unknown track")
    p = audio_path(channel, track)
    if p.exists() and track.get("cover_checked"):
        return p
    async with locks.setdefault((channel, tid), asyncio.Lock()):
        track = tracks[channel].get(tid)
        if track is None:
            raise HTTPException(404, "unknown track")
        p = audio_path(channel, track)
        if not p.exists():
            async with sem:
                m = await tg.get_messages(channel, ids=tid)
                if not m or not m.file:
                    raise HTTPException(404, "message gone")
                tmp = p.with_suffix(".part")
                await tg.download_media(m, file=str(tmp))
                tmp.rename(p)
        changes = {}
        if not track["duration"]:
            duration = await asyncio.to_thread(read_duration, p)
            if duration:
                changes["duration"] = duration
        if not track.get("cover_checked"):
            try:
                has_artwork = await asyncio.to_thread(
                    cache_artwork, p, artwork_path(channel, track), track.get("thumb_edge", 0),
                )
            except OSError as error:
                print(f"cover cache error for @{channel}/{tid}:", repr(error))
            else:
                changes["cover_checked"] = True
                if has_artwork:
                    changes["cover"] = True
        current = tracks[channel].get(tid)
        if changes and current and current.get("document_id") == track.get("document_id"):
            current.update(changes)
            save_index(channel)
    return p


async def worker():
    while True:
        for channel in CHANNELS:
            try:
                if channel not in channel_titles:
                    entity = await tg.get_entity(channel)
                    channel_titles[channel] = getattr(entity, "title", "") or ""
                await sync(channel)
            except Exception as error:
                print(f"sync error for @{channel}:", repr(error))
        for channel in CHANNELS:
            for tid in sorted(tracks[channel], reverse=True):
                track = tracks[channel].get(tid)
                if track is None or (not PREFETCH and not audio_path(channel, track).is_file()):
                    continue
                try:
                    await ensure(channel, tid)
                except Exception as error:
                    print(f"prefetch error for @{channel}/{tid}:", repr(error))
        await asyncio.sleep(SYNC_SECONDS)


@asynccontextmanager
async def lifespan(app: FastAPI):
    for channel, directory in channel_dirs.items():
        idx = directory / "index.json"
        if idx.exists():
            tracks[channel] = {t["id"]: t for t in json.loads(idx.read_text())}
    await tg.connect()
    if not await tg.is_user_authorized():
        raise RuntimeError("TG_SESSION is invalid or expired")
    task = asyncio.create_task(worker())
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            app.state.http = client
            yield
    finally:
        task.cancel()
        await tg.disconnect()


# ---- visitor limit: at most MAX_USERS distinct IPs active within the last hour ----
WINDOW = 3600
seen: dict[str, float] = {}  # ip -> last activity (memory only, never persisted)

BUSY_PAGE = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>busy</title><body style="background:#0b0905;color:#ffb000;font:16px/1.6 ui-monospace,Menlo,Consolas,monospace;padding:12vh 8vw">
<p>tirok@words:~$ connect</p><p>error: the server is at its hourly listener limit.</p>
<p>try again in about {m} minute(s).</p>"""


def client_ip(peer: str, xff: str) -> str:
    try:
        a = ipaddress.ip_address(peer)
        if (a.is_private or a.is_loopback) and xff:
            return xff.split(",")[0].strip()
    except ValueError:
        pass
    return peer


class UserLimit:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        h = dict(scope["headers"])
        ip = client_ip(
            scope["client"][0] if scope.get("client") else "",
            h.get(b"x-forwarded-for", b"").decode(),
        )
        poll = h.get(b"x-poll") == b"1"  # background refreshes don't keep a slot alive
        now = time.time()
        for k in [k for k, v in seen.items() if now - v > WINDOW]:
            del seen[k]
        if ip in seen:
            if not poll:
                seen[ip] = now
        elif len(seen) >= MAX_USERS:
            wait = int(min(seen.values()) + WINDOW - now) + 1
            hdr = {"Retry-After": str(wait)}
            if scope["path"].startswith("/api/"):
                r = JSONResponse({"error": "busy", "retry_after": wait}, 503, hdr)
            else:
                r = HTMLResponse(
                    BUSY_PAGE.replace("{m}", str(max(1, wait // 60))), 503, hdr
                )
            return await r(scope, receive, send)
        elif not poll:
            seen[ip] = now
        await self.app(scope, receive, send)


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)
app.add_middleware(UserLimit)


@app.get("/api/share-qr/{tid}")
async def share_qr(request: Request, tid: int, channel: str):
    if tid not in tracks[resolve_channel(channel)]:
        raise HTTPException(404, "unknown track")
    link = request.base_url.include_query_params(track=f"{channel}:{tid}")
    image = qrcode.make(str(link), image_factory=PyPNGImage, box_size=8)
    buffer = io.BytesIO()
    image.save(buffer)
    return Response(buffer.getvalue(), media_type="image/png")


@app.get("/api/lyrics/{tid}")
async def track_lyrics(
    request: Request, response: Response, tid: int, channel: str,
    duration: float = Query(0, ge=0, le=86400),
):
    track = tracks[resolve_channel(channel)].get(tid)
    if track is None:
        raise HTTPException(404, "unknown track")
    try:
        async with asyncio.timeout(18):
            result = await find_lyrics(request.app.state.http, track["title"], track["artist"], track.get("duration") or duration)
    except (TimeoutError, httpx.HTTPError, ValueError) as error:
        retry = error.response.headers.get("Retry-After") if isinstance(error, httpx.HTTPStatusError) else None
        headers = {"Retry-After": retry} if retry else None
        raise HTTPException(503, "Lyrics service temporarily unavailable", headers=headers) from error
    lifetime = 300 if result["status"] == "missing" else 3600
    response.headers["Cache-Control"] = f"private, max-age={lifetime}"
    return result


@app.get("/api/tracks")
async def list_tracks(channel: str | None = None):
    channels = [resolve_channel(channel)] if channel is not None else CHANNELS
    items = [
        {**{k: v for k, v in t.items() if k not in {"document_id", "cover_checked", "thumb_edge"}}, "channel": name}
        for name in channels for t in tracks[name].values()
    ]
    return sorted(items, key=lambda t: t["date"], reverse=True)


@app.get("/api/stream/{tid}")
async def stream(tid: int, channel: str | None = None):
    p = await ensure(resolve_channel(channel), tid)
    return FileResponse(p, media_type=mimetypes.guess_type(p.name)[0] or "audio/mpeg")


@app.get("/api/download/{tid}")
async def download(tid: int, channel: str | None = None):
    name = resolve_channel(channel)
    track = tracks[name].get(tid)
    p = await ensure(name, tid)
    return FileResponse(p, filename=safe(label(track)))


cover_locks: dict[tuple[str, int], asyncio.Lock] = {}


@app.get("/api/cover/{tid}")
async def cover(tid: int, channel: str | None = None):
    name = resolve_channel(channel)
    track = tracks[name].get(tid)
    if track is None:
        raise HTTPException(404)
    artwork = artwork_path(name, track)
    if artwork.is_file():
        return FileResponse(artwork, media_type="image/jpeg", headers={"Cache-Control": "no-cache"})
    p = channel_dirs[name] / "audio" / f"{tid}.jpg"
    if not p.exists():
        if track.get("cover_checked") and not track["cover"]:
            raise HTTPException(404)
        async with cover_locks.setdefault((name, tid), asyncio.Lock()):
            if not p.exists():
                m = await tg.get_messages(name, ids=tid)
                thumbnail = await tg.download_media(m, file=bytes, thumb=-1) if m else None
                if not thumbnail:
                    raise HTTPException(404)
                tmp = p.with_suffix(".thumb.tmp")
                tmp.write_bytes(thumbnail)
                tmp.replace(p)
    return FileResponse(p, media_type="image/jpeg", headers={"Cache-Control": "no-cache"})


class Sink(io.RawIOBase):
    def __init__(self):
        self.buf, self.pos = bytearray(), 0

    def writable(self):
        return True

    def write(self, b):
        self.buf += b
        self.pos += len(b)
        return len(b)

    def tell(self):
        return self.pos

    def drain(self):
        d = bytes(self.buf)
        self.buf.clear()
        return d


zip_sem = asyncio.Semaphore(2)


@app.get("/api/download-all")
async def download_all(channel: str | None = None):
    channel_name = resolve_channel(channel)
    if zip_sem.locked():
        raise HTTPException(
            429, "Too many bulk downloads running, try again in a few minutes"
        )
    items = sorted(tracks[channel_name].values(), key=lambda t: t["id"])

    async def gen():
        async with zip_sem:
            sink = Sink()
            zf = zipfile.ZipFile(sink, "w", zipfile.ZIP_STORED)
            used = set()
            for t in items:
                try:
                    p = await ensure(channel_name, t["id"])
                except Exception:
                    continue
                name = safe(label(t))
                if name in used:
                    name = f'{t["id"]}_{name}'
                used.add(name)
                zi = zipfile.ZipInfo(name)
                zi.compress_type = zipfile.ZIP_STORED
                with zf.open(zi, "w", force_zip64=True) as e, open(p, "rb") as f:
                    while chunk := f.read(1 << 20):
                        e.write(chunk)
                        if d := sink.drain():
                            yield d
                yield sink.drain()
            zf.close()
            yield sink.drain()

    return StreamingResponse(
        gen(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{channel_name}.zip"'},
    )


@app.get("/", include_in_schema=False)
async def index():
    cfg = {
        "name": SITE_NAME,
        "channels": [{"id": name, "title": channel_titles.get(name, "")} for name in CHANNELS],
        "legacyChannel": LEGACY_CHANNEL,
        "theme": DEFAULT_THEME,
        "footerText": FOOTER_TEXT,
        "footerLinks": parse_links(FOOTER_LINKS),
    }
    page = (
        PAGE.replace("{{SITE_NAME}}", html.escape(SITE_NAME))
        .replace("{{THEME}}", DEFAULT_THEME)
        .replace("{{V}}", ASSET_VERSION)
        .replace("{{CONFIG}}", json.dumps(cfg).replace("<", "\\u003c"))
    )
    return HTMLResponse(page, headers={"Cache-Control": "no-cache"})


@app.get("/sw.js", include_in_schema=False)
async def service_worker():
    return FileResponse(BASE / "static" / "sw.js", media_type="text/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/manifest.webmanifest", include_in_schema=False)
async def web_manifest():
    return JSONResponse({
        "name": SITE_NAME,
        "short_name": SITE_NAME,
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#15130f",
        "theme_color": "#15130f",
        "icons": [
            {"src": "/static/icon.svg", "sizes": "any", "type": "image/svg+xml"},
            {"src": "/static/icon.png", "sizes": "1024x1024", "type": "image/png"},
        ],
    }, media_type="application/manifest+json")


app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
