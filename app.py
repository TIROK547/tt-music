import asyncio
import io
import json
import mimetypes
import os
import re
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.types import InputMessagesFilterMusic

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
SESSION = os.environ["TG_SESSION"]
CHANNEL = os.getenv("CHANNEL", "tirok_words")
SYNC_SECONDS = int(os.getenv("SYNC_SECONDS", "900"))
PREFETCH = os.getenv("PREFETCH", "1") == "1"
DATA = Path(os.getenv("DATA_DIR", "/data"))
AUDIO = DATA / "audio"
AUDIO.mkdir(parents=True, exist_ok=True)

tg = TelegramClient(StringSession(SESSION), API_ID, API_HASH)
tracks: dict[int, dict] = {}
locks: dict[int, asyncio.Lock] = {}
sem = asyncio.Semaphore(2)


def safe(s: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "_", s).strip() or "track"


def label(t: dict) -> str:
    return (f'{t["artist"]} - {t["title"]}' if t["artist"] else t["title"]) + t["ext"]


async def sync():
    out = {}
    async for m in tg.iter_messages(CHANNEL, filter=InputMessagesFilterMusic):
        f = m.file
        if not f:
            continue
        ext = f.ext or ".mp3"
        out[m.id] = {
            "id": m.id,
            "title": f.title or (Path(f.name).stem if f.name else f"Track {m.id}"),
            "artist": f.performer or "",
            "duration": f.duration or 0,
            "size": f.size or 0,
            "ext": ext,
            "date": m.date.isoformat(),
            "cover": bool(getattr(m.document, "thumbs", None)),
        }
    if out:
        tracks.clear()
        tracks.update(out)
        (DATA / "index.json").write_text(json.dumps(list(out.values())))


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
    task = asyncio.create_task(worker())
    yield
    task.cancel()
    await tg.disconnect()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)


@app.get("/api/tracks")
async def list_tracks():
    return sorted(tracks.values(), key=lambda t: t["id"], reverse=True)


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


@app.get("/api/download-all")
async def download_all():
    items = sorted(tracks.values(), key=lambda t: t["id"])

    async def gen():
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


app.mount("/", StaticFiles(directory="static", html=True), name="static")
