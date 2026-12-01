import asyncio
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

from fastapi import FastAPI, HTTPException
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               StreamingResponse)
from fastapi.staticfiles import StaticFiles
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.types import InputMessagesFilterMusic

from media_duration import read_duration

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
SESSION = os.environ["TG_SESSION"]
CHANNEL = os.getenv("CHANNEL", "tirok_words").strip().lstrip("@")
SITE_NAME = os.getenv("SITE_NAME", "TIROK Music").strip() or "TIROK Music"
DEFAULT_THEME = os.getenv("DEFAULT_THEME", "terminal").strip().lower()
if DEFAULT_THEME not in ("terminal", "spotify", "cyberpunk", "study"):
    DEFAULT_THEME = "terminal"
FOOTER_TEXT = os.getenv("FOOTER_TEXT", "").strip()
FOOTER_LINKS = os.getenv("FOOTER_LINKS", "")  # "Label|https://url,Label 2|https://url2"
BASE = Path(__file__).resolve().parent
channel_title = ""
SYNC_SECONDS = int(os.getenv("SYNC_SECONDS", "900"))
PREFETCH = os.getenv("PREFETCH", "1") == "1"
MAX_USERS = int(os.getenv("MAX_USERS_PER_HOUR", "20"))
DATA = Path(os.getenv("DATA_DIR", "/data"))
AUDIO = DATA / "audio"
AUDIO.mkdir(parents=True, exist_ok=True)

tg = TelegramClient(StringSession(SESSION), API_ID, API_HASH)


def parse_links(raw: str) -> list[dict]:
    out = []
    for part in raw.split(","):
        label, _, url = part.partition("|")
        label, url = label.strip(), url.strip()
        if label and url.lower().startswith(("http://", "https://")):
            out.append({"label": label, "url": url})
    return out


tracks: dict[int, dict] = {}
locks: dict[int, asyncio.Lock] = {}
sem = asyncio.Semaphore(2)


def safe(s: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "_", s).strip() or "track"


def label(t: dict) -> str:
    return (f'{t["artist"]} - {t["title"]}' if t["artist"] else t["title"]) + t["ext"]


def save_index():
    tmp = DATA / "index.tmp"
    tmp.write_text(json.dumps(list(tracks.values())))
    tmp.replace(DATA / "index.json")


async def sync():
    out = {}
    async for m in tg.iter_messages(CHANNEL, filter=InputMessagesFilterMusic):
        f = m.file
        if not f:
            continue
        ext = f.ext or ".mp3"
        duration = f.duration or 0
        if not duration:
            previous = tracks.get(m.id, {})
            if previous.get("document_id") == getattr(m.document, "id", None):
                duration = previous.get("duration", 0)
            if not duration:
                duration = await asyncio.to_thread(read_duration, AUDIO / f"{m.id}{ext}")
        out[m.id] = {
            "id": m.id,
            "title": f.title or (Path(f.name).stem if f.name else f"Track {m.id}"),
            "artist": f.performer or "",
            "duration": duration,
            "document_id": getattr(m.document, "id", None),
            "size": f.size or 0,
            "ext": ext,
            "date": m.date.isoformat(),
            "cover": bool(getattr(m.document, "thumbs", None)),
        }
    if out:
        tracks.clear()
        tracks.update(out)
        save_index()


async def ensure(tid: int) -> Path:
    if tid not in tracks:
        raise HTTPException(404, "unknown track")
    p = AUDIO / f"{tid}{tracks[tid]['ext']}"
    if p.exists():
        return p
    async with locks.setdefault(tid, asyncio.Lock()):
        if p.exists():
            return p
        async with sem:
            m = await tg.get_messages(CHANNEL, ids=tid)
            if not m or not m.file:
                raise HTTPException(404, "message gone")
            tmp = p.with_suffix(".part")
            await tg.download_media(m, file=str(tmp))
            tmp.rename(p)
            if not tracks.get(tid, {}).get("duration"):
                duration = await asyncio.to_thread(read_duration, p)
                if duration and tid in tracks:
                    tracks[tid]["duration"] = duration
                    save_index()
    return p


async def worker():
    while True:
        try:
            await sync()
            if PREFETCH:
                for tid in sorted(tracks, reverse=True):
                    await ensure(tid)
        except Exception as e:
            print("sync error:", repr(e))
        await asyncio.sleep(SYNC_SECONDS)


@asynccontextmanager
async def lifespan(_):
    idx = DATA / "index.json"
    if idx.exists():
        for t in json.loads(idx.read_text()):
            tracks[t["id"]] = t
    await tg.connect()
    if not await tg.is_user_authorized():
        raise RuntimeError("TG_SESSION is invalid or expired")
    global channel_title
    try:
        ent = await tg.get_entity(CHANNEL)
        channel_title = getattr(ent, "title", "") or ""
    except Exception as e:
        print("could not resolve channel:", repr(e))
    task = asyncio.create_task(worker())
    yield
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


@app.get("/api/tracks")
async def list_tracks():
    return [{k: v for k, v in t.items() if k != "document_id"}
            for t in sorted(tracks.values(), key=lambda t: t["id"], reverse=True)]


@app.get("/api/stream/{tid}")
async def stream(tid: int):
    p = await ensure(tid)
    return FileResponse(p, media_type=mimetypes.guess_type(p.name)[0] or "audio/mpeg")


@app.get("/api/download/{tid}")
async def download(tid: int):
    p = await ensure(tid)
    return FileResponse(p, filename=safe(label(tracks[tid])))


cover_locks: dict[int, asyncio.Lock] = {}


@app.get("/api/cover/{tid}")
async def cover(tid: int):
    if tid not in tracks:
        raise HTTPException(404)
    p = AUDIO / f"{tid}.jpg"
    if not p.exists():
        async with cover_locks.setdefault(tid, asyncio.Lock()):
            if not p.exists():
                m = await tg.get_messages(CHANNEL, ids=tid)
                r = await tg.download_media(m, file=str(p), thumb=-1) if m else None
                if not r:
                    raise HTTPException(404)
    return FileResponse(
        p, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=604800"}
    )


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
async def download_all():
    if zip_sem.locked():
        raise HTTPException(
            429, "Too many bulk downloads running, try again in a few minutes"
        )
    items = sorted(tracks.values(), key=lambda t: t["id"])

    async def gen():
        async with zip_sem:
            sink = Sink()
            zf = zipfile.ZipFile(sink, "w", zipfile.ZIP_STORED)
            used = set()
            for t in items:
                try:
                    p = await ensure(t["id"])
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
        headers={"Content-Disposition": 'attachment; filename="tirok_words.zip"'},
    )


@app.get("/", include_in_schema=False)
async def index():
    cfg = {
        "name": SITE_NAME,
        "channel": CHANNEL,
        "channelTitle": channel_title,
        "theme": DEFAULT_THEME,
        "footerText": FOOTER_TEXT,
        "footerLinks": parse_links(FOOTER_LINKS),
    }
    ver = int(
        max((BASE / "static" / f).stat().st_mtime for f in ("style.css", "app.js"))
    )
    page = (BASE / "templates" / "index.html").read_text(encoding="utf-8")
    page = (
        page.replace("{{SITE_NAME}}", html.escape(SITE_NAME))
        .replace("{{THEME}}", DEFAULT_THEME)
        .replace("{{V}}", str(ver))
        .replace("{{CONFIG}}", json.dumps(cfg).replace("<", "\\u003c"))
    )
    return HTMLResponse(page, headers={"Cache-Control": "no-cache"})


app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
