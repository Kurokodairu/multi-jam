from __future__ import annotations

import asyncio
import logging
import mimetypes
import re
import time
from collections import OrderedDict, deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import quote, urljoin, urlparse

import httpx
from fastapi import Cookie, FastAPI, Header, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.datastructures import Headers

from app.config import settings
from app.models import (
    LyricsResponse,
    PlaylistDetail,
    PlaylistSummary,
    ResolveResult,
    RoomSessionResponse,
    RoomState,
    Track,
    TrackSource,
)
from app.audio.engine import cleanup_orphaned_part_files
from app.providers.lyrics import lyrics_provider
from app.providers.matcher import close_matcher_http, resolve_any_input, resolve_spotify_track_strict
from app.providers.soundcloud import soundcloud_provider, validate_soundcloud_url
from app.providers.spotify import spotify_provider
from app.providers.ytmusic import validate_video_id, ytmusic_provider
from app.rooms import PartyRoom, room_manager

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
logger = logging.getLogger(__name__)

_HLS_FILE_RE = re.compile(r"^[A-Za-z0-9_.-]+\.(?:m3u8|mp4|m4s|ts)$")
_WHEP_SESSION_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
_SPOTIFY_ART_PATH_RE = re.compile(r"^/api/spotify/art/([A-Za-z0-9]{22})$")
_PREVIEW_SEMAPHORE = asyncio.Semaphore(4)

_ALLOWED_ART_HOSTS = frozenset(
    {
        "lh3.googleusercontent.com",
        "i.ytimg.com",
        "i9.ytimg.com",
        "yt3.ggpht.com",
        "yt3.googleusercontent.com",
        "i.scdn.co",
        "mosaic.scdn.co",
        "image-cdn-ak.spotifycdn.com",
        "image-cdn-fa.spotifycdn.com",
        "wrapped-images.spotifycdn.com",
        "seed-mix-image.spotifycdn.com",
        "lineup-images.scdn.co",
        "charts-images.scdn.co",
        "daily-mix.scdn.co",
        "newjams-images.scdn.co",
        "thisis-images.spotifycdn.com",
        "i1.sndcdn.com",
        "i2.sndcdn.com",
        "i3.sndcdn.com",
        "i4.sndcdn.com",
        "a1.sndcdn.com",
    }
)
_ART_CACHE: OrderedDict[str, tuple[float, str, bytes]] = OrderedDict()
_ART_CACHE_TTL = 3600.0
_ART_CACHE_MAX = 80
_ART_MAX_BYTES = 1_500_000
_ALLOWED_ART_MIMES = frozenset({"image/jpeg", "image/png", "image/webp", "image/gif", "image/avif"})
_WHEP_MAX_BODY_BYTES = 65_536
_PREVIEW_MAX_SECONDS = 25.0

# Lightweight in-memory per-IP sliding-window rate limiter (bypasses "testclient")
_RATE_BUCKETS: dict[tuple[str, str], deque[float]] = {}
_RATE_LAST_PRUNE = 0.0


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        first = forwarded.split(",", 1)[0].strip()
        if first:
            return first
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def _rate_limit(request: Request, bucket: str, limit: int, window_sec: float) -> None:
    global _RATE_LAST_PRUNE
    ip = _client_ip(request)
    if ip == "testclient":
        return
    now = time.monotonic()
    if now - _RATE_LAST_PRUNE > 120.0:
        _RATE_LAST_PRUNE = now
        for k in list(_RATE_BUCKETS.keys()):
            dq = _RATE_BUCKETS[k]
            while dq and now - dq[0] > 300.0:
                dq.popleft()
            if not dq:
                _RATE_BUCKETS.pop(k, None)
    key = (bucket, ip)
    dq = _RATE_BUCKETS.get(key)
    if dq is None:
        dq = deque()
        _RATE_BUCKETS[key] = dq
    while dq and now - dq[0] > window_sec:
        dq.popleft()
    if len(dq) >= limit:
        raise HTTPException(status_code=429, detail="Too many requests — please slow down")
    dq.append(now)


def _validate_art_url(raw: str) -> str:
    parsed = urlparse(raw.strip())
    if parsed.scheme != "https":
        raise HTTPException(status_code=400, detail="Only HTTPS artwork URLs are allowed")
    if parsed.port is not None or parsed.username or parsed.password:
        raise HTTPException(status_code=400, detail="Invalid artwork URL")
    host = (parsed.hostname or "").lower()
    if host not in _ALLOWED_ART_HOSTS:
        raise HTTPException(status_code=400, detail="Artwork host is not allowlisted")
    return raw.strip()

# Separate HTTP pools so slow external artwork fetches can NEVER starve live MediaMTX LL-HLS/WHEP audio
_MTX_HTTP: httpx.AsyncClient | None = None
_ART_HTTP: httpx.AsyncClient | None = None
_WARMUP_TASKS: set[asyncio.Task[object]] = set()


def _mtx_http() -> httpx.AsyncClient:
    global _MTX_HTTP
    if _MTX_HTTP is None or _MTX_HTTP.is_closed:
        _MTX_HTTP = httpx.AsyncClient(
            timeout=15.0,
            follow_redirects=False,
            limits=httpx.Limits(max_keepalive_connections=32, max_connections=64),
        )
    return _MTX_HTTP


def _art_http() -> httpx.AsyncClient:
    global _ART_HTTP
    if _ART_HTTP is None or _ART_HTTP.is_closed:
        _ART_HTTP = httpx.AsyncClient(
            timeout=8.0,
            follow_redirects=False,
            limits=httpx.Limits(max_keepalive_connections=16, max_connections=32),
        )
    return _ART_HTTP

# Fast in-memory TTL LRU cache for search queries (5 min TTL, 500 entries)
_SEARCH_CACHE: OrderedDict[tuple[str, str], tuple[float, list[dict[str, object]]]] = OrderedDict()
_SEARCH_CACHE_TTL = 300.0
_SEARCH_CACHE_MAX = 500


def _cache_get(key: tuple[str, str]) -> list[dict[str, object]] | None:
    entry = _SEARCH_CACHE.get(key)
    if not entry:
        return None
    ts, val = entry
    if time.monotonic() - ts > _SEARCH_CACHE_TTL:
        _SEARCH_CACHE.pop(key, None)
        return None
    _SEARCH_CACHE.move_to_end(key)
    return val


def _cache_put(key: tuple[str, str], val: list[dict[str, object]]) -> None:
    _SEARCH_CACHE[key] = (time.monotonic(), val)
    _SEARCH_CACHE.move_to_end(key)
    while len(_SEARCH_CACHE) > _SEARCH_CACHE_MAX:
        _SEARCH_CACHE.popitem(last=False)


def _sanitize_return_to(raw: str | None) -> str:
    if not raw or not raw.startswith("/") or raw.startswith("//") or "\\" in raw:
        return "/"
    return raw


def _is_https_public() -> bool:
    return settings.public_url.strip().lower().startswith("https://")


def _require_room(code: str) -> PartyRoom:
    room = room_manager.get(code)
    if not room:
        raise HTTPException(status_code=404, detail="Room not found")
    return room


def _require_member(room: PartyRoom, member_token: str | None) -> str:
    member_id = room.authenticate_token(member_token)
    if not member_id:
        raise HTTPException(status_code=401, detail="Invalid or missing room member token")
    return member_id


@asynccontextmanager
async def lifespan(_app: FastAPI):
    settings.ensure_dirs()
    cleanup_orphaned_part_files()
    room_manager.start_reaper()
    # Pre-warm SoundCloud v2 client_id & YTMusic client in background so first search is instant
    for coro in (soundcloud_provider.warm_up(), ytmusic_provider.warm_up()):
        t = asyncio.create_task(coro)
        _WARMUP_TASKS.add(t)
        t.add_done_callback(_WARMUP_TASKS.discard)
    yield
    for t in list(_WARMUP_TASKS):
        if not t.done():
            t.cancel()
    await room_manager.shutdown()
    await soundcloud_provider.close()
    await spotify_provider.close()
    await lyrics_provider.close()
    await close_matcher_http()
    if _MTX_HTTP and not _MTX_HTTP.is_closed:
        await _MTX_HTTP.aclose()
    if _ART_HTTP and not _ART_HTTP.is_closed:
        await _ART_HTTP.aclose()


app = FastAPI(title="Multi-Jam — Cross-Platform Party Queue", lifespan=lifespan)


# ---- Request Schemas ----


class CreateRoomRequest(BaseModel):
    host_name: str = Field(default="Host", min_length=1, max_length=40)
    room_code: str | None = Field(default=None, max_length=6)


class JoinRoomRequest(BaseModel):
    name: str = Field(default="Guest", min_length=1, max_length=40)


class ResolveRequest(BaseModel):
    url: str | None = Field(default=None, max_length=1024)
    track: Track | None = None


class AddQueueRequest(BaseModel):
    track: Track | None = None
    url: str | None = Field(default=None, max_length=1024)
    play_next: bool = False


class ReorderRequest(BaseModel):
    ordered_ids: list[str] = Field(..., max_length=200)


class ControlRequest(BaseModel):
    action: Literal[
        "play",
        "pause",
        "skip",
        "seek",
        "crossfade",
        "volume",
        "fair_queue",
        "open_controls",
        "transfer_host",
        "claim_host",
    ]
    value: float | str | bool | None = None


class PlaylistImportRequest(BaseModel):
    url: str = Field(..., min_length=5, max_length=1024)


class SetFallbackRequest(BaseModel):
    url: str | None = Field(default=None, max_length=1024)
    source: Literal["spotify", "ytmusic", "soundcloud"] | None = None
    playlist_id: str | None = Field(default=None, max_length=512)
    shuffle: bool = True


class UpdateFallbackRequest(BaseModel):
    shuffle: bool


# ---- Health ----


@app.get("/api/health")
async def health() -> dict[str, object]:
    return {
        "status": "ok",
        "mediamtx_enabled": settings.enable_mediamtx,
        "spotify_oauth_enabled": spotify_provider.oauth_enabled,
        "rooms": len(room_manager.list_codes()),
    }


# ---- Rooms & WebSocket ----


@app.post("/api/rooms", response_model=RoomSessionResponse)
async def create_room(req: CreateRoomRequest, request: Request) -> RoomSessionResponse:
    _rate_limit(request, "create_room", limit=5, window_sec=300.0)
    try:
        room, member_id, token = await room_manager.create_room(req.host_name, req.room_code)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    return RoomSessionResponse(room=room.to_state(), member_id=member_id, member_token=token)


@app.post("/api/rooms/{code}/join", response_model=RoomSessionResponse)
async def join_room(code: str, req: JoinRoomRequest, request: Request) -> RoomSessionResponse:
    _rate_limit(request, "room_access", limit=40, window_sec=60.0)
    room = _require_room(code)
    try:
        member_id, token = room.register_member(req.name, is_host=False)
    except RuntimeError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    room.schedule_broadcast()
    return RoomSessionResponse(room=room.to_state(), member_id=member_id, member_token=token)


@app.get("/api/rooms/{code}", response_model=RoomState)
async def get_room(code: str, request: Request) -> RoomState:
    _rate_limit(request, "room_access", limit=40, window_sec=60.0)
    return _require_room(code).to_state()


@app.websocket("/ws/{code}")
async def room_websocket(
    ws: WebSocket,
    code: str,
    token: str | None = Query(default=None),
    viewer: bool = Query(default=False),
    name: str | None = Query(default=None, max_length=40),
    ticks: bool = Query(default=False),
) -> None:
    room = room_manager.get(code)
    if not room:
        await ws.close(code=4404, reason="Room not found")
        return
    if viewer:
        cs = await room.add_viewer_socket(ws, ticks=ticks)
        try:
            while True:
                msg = await ws.receive_text()
                if msg == "ping":
                    cs.send_pong()
        except WebSocketDisconnect:
            pass
        finally:
            room.remove_viewer_socket(ws)
        return
    member_id = room.authenticate_token(token)
    if not member_id:
        await ws.close(code=4401, reason="Unauthorized")
        return
    cs = await room.add_socket(ws, member_id=member_id, name=name, ticks=ticks)
    try:
        while True:
            msg = await ws.receive_text()
            if msg == "ping":
                cs.send_pong()
    except WebSocketDisconnect:
        pass
    finally:
        room.remove_socket(ws)


@app.get("/api/rooms/{code}/recommendations")
async def room_recommendations(code: str) -> dict[str, object]:
    """Return instant 'Vibe Picks' based on what's currently playing (or last played)."""
    room = _require_room(code)
    seed_vid: str | None = None
    seed_title: str | None = None

    candidates_seed: list[Track] = []
    cur = room.engine.status().current_item
    if cur:
        candidates_seed.append(cur.track)
    candidates_seed.extend(item.track for item in room.queue[:3])
    candidates_seed.extend(item.track for item in list(room.history)[:3])

    for t in candidates_seed:
        if t.playback_source == "ytmusic" and t.playback_id:
            seed_vid = t.playback_id
            seed_title = t.title
            break

    if not seed_vid:
        return {"seed_title": None, "results": []}

    cache_key = ("rec", seed_vid)
    cached = _cache_get(cache_key)
    if cached is None:
        recs = await ytmusic_provider.get_recommendations(seed_vid, limit=14)
        cached = [t.model_dump() for t in recs]
        if cached:
            _cache_put(cache_key, cached)

    # Filter out songs already playing or already queued
    existing_ids: set[str] = set()
    if cur:
        existing_ids |= room._track_identity(cur.track)
    for q_item in room.queue:
        existing_ids |= room._track_identity(q_item.track)

    filtered = [
        r for r in cached
        if f"ytmusic:{r.get('id')}" not in existing_ids
    ]
    return {"seed_title": seed_title, "results": filtered[:12]}


# ---- Search, Resolve & Audio Preview ----


@app.get("/api/search")
async def search_tracks(
    request: Request,
    q: str = Query(..., min_length=1, max_length=300),
    source: Literal["all", "ytmusic", "soundcloud"] = "all",
    dj_spotify_session: str | None = Cookie(default=None),
) -> dict[str, object]:
    _rate_limit(request, "search", limit=60, window_sec=60.0)
    query = q.strip()
    if query.startswith(("http://", "https://", "spotify:")):
        res = await resolve_any_input(query, session_id=dj_spotify_session)
        return {"mode": "url", "resolve": res.model_dump(), "results": []}

    norm_q = query.casefold()
    cache_key = (source, norm_q)
    cached = _cache_get(cache_key)
    if cached is not None:
        return {"mode": "search", "results": cached, "cached": True}

    tasks: list[tuple[str, asyncio.Task[list[Track]]]] = []
    if source in ("all", "ytmusic"):
        yt_cached = _cache_get(("ytmusic", norm_q))
        if yt_cached is None:
            tasks.append(("ytmusic", asyncio.create_task(ytmusic_provider.search(query, limit=10))))
    if source in ("all", "soundcloud"):
        sc_cached = _cache_get(("soundcloud", norm_q))
        if sc_cached is None:
            tasks.append(("soundcloud", asyncio.create_task(soundcloud_provider.search(query, limit=6))))

    if tasks:
        done = await asyncio.gather(*(t for _, t in tasks), return_exceptions=True)
        for (src_name, _), res in zip(tasks, done):
            if isinstance(res, list):
                _cache_put((src_name, norm_q), [t.model_dump() for t in res])

    results: list[dict[str, object]] = []
    if source in ("all", "ytmusic"):
        results.extend(_cache_get(("ytmusic", norm_q)) or [])
    if source in ("all", "soundcloud"):
        results.extend(_cache_get(("soundcloud", norm_q)) or [])
    if source == "all" and results:
        _cache_put(cache_key, results)
    return {"mode": "search", "results": results}


def _sanitize_artwork_url(raw: str | None) -> str | None:
    if not raw:
        return None
    s = raw.strip()
    if _SPOTIFY_ART_PATH_RE.match(s):
        return s
    try:
        return _validate_art_url(s)
    except HTTPException:
        return None


async def _validate_and_resolve_client_track(
    track: Track, session_id: str | None
) -> ResolveResult:
    """Never trust client-supplied playback_url, forged durations, tracking pixels, or unverified Spotify IDs."""
    safe_art = _sanitize_artwork_url(track.artwork_url)

    if track.source == TrackSource.SPOTIFY:
        if not re.fullmatch(r"[A-Za-z0-9]{22}", track.id.strip()):
            return ResolveResult(status="unavailable", reason="Invalid Spotify track ID")
        sp_id = track.id.strip()
        clean_spotify = track.model_copy(
            update={
                "id": sp_id,
                "artwork_url": safe_art,
                "source_url": f"https://open.spotify.com/track/{sp_id}",
                "playback_source": None,
                "playback_id": None,
                "playback_url": None,
            }
        )
        return await resolve_spotify_track_strict(clean_spotify, session_id=session_id)

    if track.source == TrackSource.YTMUSIC:
        try:
            vid = validate_video_id(track.playback_id or track.id)
        except ValueError:
            return ResolveResult(status="unavailable", reason="Invalid YouTube Music track ID")
        if track.duration_sec < 5:
            fetched = await ytmusic_provider.get_track(vid)
            if fetched:
                return ResolveResult(status="matched", track=fetched)
        verified = track.model_copy(
            update={
                "id": vid,
                "artwork_url": safe_art,
                "playback_source": "ytmusic",
                "playback_id": vid,
                "playback_url": f"https://music.youtube.com/watch?v={vid}",
                "source_url": f"https://music.youtube.com/watch?v={vid}",
            }
        )
        return ResolveResult(status="matched", track=verified)

    if track.source == TrackSource.SOUNDCLOUD:
        raw_url = track.playback_id or track.source_url or ""
        try:
            clean_url = validate_soundcloud_url(raw_url)
        except ValueError:
            return ResolveResult(status="unavailable", reason="Invalid SoundCloud track URL")
        # Re-check metadata to ensure Go+ previews are always blocked
        full = await soundcloud_provider.get_track_from_url(clean_url)
        if not full:
            return ResolveResult(status="unavailable", reason="Could not verify SoundCloud track")
        if full.is_preview_only:
            return ResolveResult(
                status="unavailable",
                track=full,
                reason="SoundCloud Go+ 30-second preview tracks cannot be played in full.",
            )
        return ResolveResult(status="matched", track=full)

    return ResolveResult(status="unavailable", reason="Unsupported track source")


@app.post("/api/resolve", response_model=ResolveResult)
async def resolve_track(
    req: ResolveRequest,
    request: Request,
    dj_spotify_session: str | None = Cookie(default=None),
) -> ResolveResult:
    _rate_limit(request, "search", limit=60, window_sec=60.0)
    if req.url:
        return await resolve_any_input(req.url, session_id=dj_spotify_session)
    if req.track:
        return await _validate_and_resolve_client_track(req.track, dj_spotify_session)
    raise HTTPException(status_code=400, detail="Provide either url or track")


@app.get("/api/preview")
async def preview_track(
    request: Request,
    source: Literal["ytmusic", "soundcloud"],
    track_id: str = Query(..., alias="id", max_length=512),
) -> StreamingResponse:
    """Stream a bounded 15-second MP3 preview via yt-dlp -> FFmpeg so guests can confirm an uncertain match."""
    _rate_limit(request, "preview", limit=12, window_sec=60.0)
    try:
        if source == "ytmusic":
            vid = validate_video_id(track_id)
            target_url = f"https://music.youtube.com/watch?v={vid}"
            fmt = "251/bestaudio[ext=webm]/bestaudio/best"
        else:
            target_url = validate_soundcloud_url(track_id)
            fmt = "bestaudio/best"
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    ytdlp_cmd = ["yt-dlp", "--quiet", "--no-warnings", "--no-playlist", "--max-filesize", "50M", "-f", fmt, "-o", "-"]
    if source == "ytmusic" and settings.pot_provider_url:
        ytdlp_cmd += ["--extractor-args", f"youtubepot-bgutilhttp:base_url={settings.pot_provider_url}"]
    ytdlp_cmd.append(target_url)

    ffmpeg_cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-i", "pipe:0",
        "-t", "15",
        "-vn",
        "-c:a", "libmp3lame",
        "-b:a", "128k",
        "-f", "mp3",
        "pipe:1",
    ]

    async def _gen():
        async with _PREVIEW_SEMAPHORE:
            yt_proc = await asyncio.create_subprocess_exec(
                *ytdlp_cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            ff_proc = await asyncio.create_subprocess_exec(
                *ffmpeg_cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            assert yt_proc.stdout is not None and ff_proc.stdin is not None and ff_proc.stdout is not None

            async def _pump_in():
                try:
                    while True:
                        data = await yt_proc.stdout.read(32768)
                        if not data:
                            break
                        ff_proc.stdin.write(data)
                        await ff_proc.stdin.drain()
                except Exception:
                    pass
                finally:
                    try:
                        ff_proc.stdin.close()
                    except Exception:
                        pass

            pump_task = asyncio.create_task(_pump_in())
            deadline = time.monotonic() + _PREVIEW_MAX_SECONDS
            try:
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    chunk = await asyncio.wait_for(ff_proc.stdout.read(8192), timeout=min(15.0, remaining))
                    if not chunk:
                        break
                    yield chunk
            except asyncio.TimeoutError:
                pass
            finally:
                pump_task.cancel()
                for proc in (yt_proc, ff_proc):
                    if proc.returncode is None:
                        try:
                            proc.kill()
                        except ProcessLookupError:
                            pass
                        try:
                            await asyncio.wait_for(proc.wait(), timeout=2.0)
                        except Exception:
                            pass

    return StreamingResponse(_gen(), media_type="audio/mpeg")


# ---- Queue & Playback Controls (Authenticated via X-Member-Token) ----


@app.post("/api/rooms/{code}/queue")
async def add_to_queue(
    code: str,
    req: AddQueueRequest,
    x_member_token: str | None = Header(default=None),
    dj_spotify_session: str | None = Cookie(default=None),
) -> dict[str, object]:
    room = _require_room(code)
    member_id = _require_member(room, x_member_token)

    if req.url:
        res = await resolve_any_input(req.url, session_id=dj_spotify_session)
    elif req.track:
        res = await _validate_and_resolve_client_track(req.track, dj_spotify_session)
    else:
        raise HTTPException(status_code=400, detail="Provide track or url")

    if res.status != "matched" or not res.track:
        return {"queued": False, "resolve": res.model_dump()}

    play_next = req.play_next and room.can_control_playback(member_id)
    try:
        item = await room.add_track(res.track, member_id, play_next=play_next)
    except ValueError as exc:
        return {
            "queued": False,
            "duplicate": "already" in str(exc).lower(),
            "resolve": ResolveResult(status="unavailable", track=res.track, reason=str(exc)).model_dump(),
        }
    return {"queued": True, "item": item.model_dump(), "resolve": res.model_dump()}


@app.delete("/api/rooms/{code}/queue/{item_id}")
async def remove_from_queue(
    code: str,
    item_id: str,
    x_member_token: str | None = Header(default=None),
) -> dict[str, bool]:
    room = _require_room(code)
    member_id = _require_member(room, x_member_token)
    try:
        removed = await room.remove_item(item_id, member_id)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {"removed": removed}


@app.post("/api/rooms/{code}/queue/reorder")
async def reorder_queue(
    code: str,
    req: ReorderRequest,
    x_member_token: str | None = Header(default=None),
) -> dict[str, bool]:
    room = _require_room(code)
    member_id = _require_member(room, x_member_token)
    try:
        await room.reorder_queue(req.ordered_ids, member_id)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {"ok": True}


@app.post("/api/rooms/{code}/control")
async def control_room(
    code: str,
    req: ControlRequest,
    x_member_token: str | None = Header(default=None),
) -> dict[str, bool]:
    room = _require_room(code)
    member_id = _require_member(room, x_member_token)

    if req.action == "claim_host":
        try:
            await room.transfer_host(member_id, member_id, claim=True)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        return {"ok": True}

    # Host-only room settings & host transfer
    if req.action in ("fair_queue", "open_controls", "transfer_host"):
        if member_id != room.host_id:
            raise HTTPException(status_code=403, detail="Only the host can change room permissions")
        if req.action == "fair_queue" and isinstance(req.value, bool):
            await room.set_fair_queue(req.value)
        elif req.action == "open_controls" and isinstance(req.value, bool):
            await room.set_open_controls(req.value)
        elif req.action == "transfer_host" and isinstance(req.value, str):
            try:
                await room.transfer_host(req.value, member_id, claim=False)
            except ValueError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
        else:
            raise HTTPException(status_code=400, detail="Invalid setting value")
        return {"ok": True}

    # Playback controls (Host OR anyone when Open Party Controls is enabled)
    if not room.can_control_playback(member_id):
        raise HTTPException(status_code=403, detail="Only the host can control playback")

    if req.action == "play":
        await room.engine.set_paused(False)
    elif req.action == "pause":
        await room.engine.set_paused(True)
    elif req.action == "skip":
        await room.engine.skip()
    elif req.action == "seek" and isinstance(req.value, (int, float)):
        await room.engine.seek(float(req.value))
    elif req.action == "crossfade" and isinstance(req.value, (int, float)):
        await room.engine.set_crossfade(float(req.value))
    elif req.action == "volume" and isinstance(req.value, (int, float)):
        await room.engine.set_volume(float(req.value))
    else:
        raise HTTPException(status_code=400, detail="Invalid control action or value")
    return {"ok": True}


@app.post("/api/rooms/{code}/vote-skip")
async def vote_skip(
    code: str,
    x_member_token: str | None = Header(default=None),
) -> dict[str, bool]:
    room = _require_room(code)
    member_id = _require_member(room, x_member_token)
    skipped = await room.vote_skip(member_id)
    return {"skipped": skipped}


# ---- Host Fallback / Auto-DJ Playlist ----


@app.post("/api/rooms/{code}/fallback")
async def set_fallback_playlist(
    code: str,
    req: SetFallbackRequest,
    x_member_token: str | None = Header(default=None),
    dj_spotify_session: str | None = Cookie(default=None),
) -> dict[str, object]:
    room = _require_room(code)
    member_id = _require_member(room, x_member_token)
    if member_id != room.host_id:
        raise HTTPException(status_code=403, detail="Only the host can set the fallback playlist")

    detail: PlaylistDetail | None = None
    if req.url:
        url = req.url.strip()
        if sp_pl := spotify_provider.extract_playlist_id(url):
            detail = await spotify_provider.get_playlist(sp_pl, session_id=dj_spotify_session)
        elif yt_pl := ytmusic_provider.extract_playlist_id(url):
            detail = await ytmusic_provider.get_playlist(yt_pl)
        elif soundcloud_provider.is_soundcloud_url(url):
            detail = await soundcloud_provider.get_playlist(url)
        else:
            raise HTTPException(status_code=400, detail="Paste a valid Spotify, YouTube Music, or SoundCloud playlist URL")
    elif req.source and req.playlist_id:
        if req.source == "spotify":
            detail = await spotify_provider.get_playlist(req.playlist_id, session_id=dj_spotify_session)
        elif req.source == "ytmusic":
            detail = await ytmusic_provider.get_playlist(req.playlist_id)
        elif req.source == "soundcloud":
            try:
                clean = validate_soundcloud_url(req.playlist_id)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            detail = await soundcloud_provider.get_playlist(clean)
    else:
        raise HTTPException(status_code=400, detail="Provide either url or source + playlist_id")

    if not detail or not detail.tracks:
        raise HTTPException(status_code=404, detail="Could not load tracks from that playlist")

    try:
        await room.set_fallback_playlist(
            name=detail.playlist.name,
            source=detail.playlist.source,
            tracks=detail.tracks,
            shuffle=req.shuffle,
            session_id=dj_spotify_session,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return {"ok": True, "name": detail.playlist.name, "track_count": len(detail.tracks)}


@app.patch("/api/rooms/{code}/fallback")
async def update_fallback_playlist(
    code: str,
    req: UpdateFallbackRequest,
    x_member_token: str | None = Header(default=None),
) -> dict[str, bool]:
    room = _require_room(code)
    member_id = _require_member(room, x_member_token)
    if member_id != room.host_id:
        raise HTTPException(status_code=403, detail="Only the host can update fallback settings")
    await room.set_fallback_shuffle(req.shuffle)
    return {"ok": True}


@app.delete("/api/rooms/{code}/fallback")
async def clear_fallback_playlist(
    code: str,
    x_member_token: str | None = Header(default=None),
) -> dict[str, bool]:
    room = _require_room(code)
    member_id = _require_member(room, x_member_token)
    if member_id != room.host_id:
        raise HTTPException(status_code=403, detail="Only the host can clear the fallback playlist")
    await room.clear_fallback_playlist()
    return {"ok": True}


# ---- Spotify OAuth (Browser-bound PKCE state + HTTPS Secure cookie) ----


@app.get("/api/spotify/login")
async def spotify_login(request: Request, return_to: str = "/") -> RedirectResponse:
    if not spotify_provider.oauth_enabled:
        raise HTTPException(status_code=400, detail="Spotify OAuth is not configured on this server")
    safe_return = _sanitize_return_to(return_to)
    base = settings.public_url.rstrip("/") if settings.public_url else str(request.base_url).rstrip("/")
    redirect_uri = f"{base}/api/spotify/callback"
    url, state = spotify_provider.create_auth_url(redirect_uri=redirect_uri, return_to=safe_return)
    resp = RedirectResponse(url)
    resp.set_cookie(
        key="dj_spotify_state",
        value=state,
        httponly=True,
        samesite="lax",
        secure=_is_https_public(),
        max_age=600,
    )
    return resp


@app.get("/api/spotify/callback")
async def spotify_callback(
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    dj_spotify_state: str | None = Cookie(default=None),
) -> RedirectResponse:
    if error or not code or not state:
        resp = RedirectResponse(f"/?spotify_error={quote(error or 'cancelled')}")
        resp.delete_cookie("dj_spotify_state")
        return resp
    try:
        session_id, _session, return_to = await spotify_provider.exchange_code(code, state, dj_spotify_state)
    except Exception as exc:
        resp = RedirectResponse(f"/?spotify_error={quote(str(exc))}")
        resp.delete_cookie("dj_spotify_state")
        return resp
    safe_return = _sanitize_return_to(return_to)
    resp = RedirectResponse(safe_return)
    resp.delete_cookie("dj_spotify_state")
    resp.set_cookie(
        key="dj_spotify_session",
        value=session_id,
        httponly=True,
        samesite="lax",
        secure=_is_https_public(),
        max_age=60 * 60 * 24 * 14,
    )
    return resp


@app.get("/api/spotify/me")
async def spotify_me(dj_spotify_session: str | None = Cookie(default=None)) -> dict[str, object]:
    profile = spotify_provider.get_session_profile(dj_spotify_session)
    return {
        "oauth_enabled": spotify_provider.oauth_enabled,
        "connected": profile is not None,
        "profile": profile,
    }


@app.post("/api/spotify/logout")
async def spotify_logout(response: Response, dj_spotify_session: str | None = Cookie(default=None)) -> dict[str, bool]:
    spotify_provider.logout_session(dj_spotify_session)
    response.delete_cookie("dj_spotify_session")
    return {"ok": True}


@app.get("/api/spotify/playlists", response_model=list[PlaylistSummary])
async def spotify_my_playlists(dj_spotify_session: str | None = Cookie(default=None)) -> list[PlaylistSummary]:
    if not dj_spotify_session:
        raise HTTPException(status_code=401, detail="Not logged in to Spotify")
    return await spotify_provider.get_my_playlists(dj_spotify_session)


@app.get("/api/spotify/art/{track_id}")
async def spotify_track_artwork(track_id: str) -> Response:
    """Lazy-load and cache individual Spotify track album covers via oEmbed."""
    url = await spotify_provider.get_track_artwork_url(track_id)
    if not url:
        raise HTTPException(status_code=404, detail="Artwork not found")
    return RedirectResponse(
        url,
        status_code=302,
        headers={"Cache-Control": "public, max-age=86400"},
    )


async def _stream_art_response(client: httpx.AsyncClient, target: str) -> tuple[str, bytes]:
    current = target
    for _ in range(2):
        async with client.stream("GET", current, headers={"Accept": "image/*"}) as resp:
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("location", "")
                current = _validate_art_url(urljoin(current, loc))
                continue
            if resp.status_code != 200:
                raise HTTPException(status_code=404, detail="Artwork unavailable")
            ctype = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
            if ctype not in _ALLOWED_ART_MIMES:
                raise HTTPException(status_code=400, detail="Upstream response is not a supported image")
            clen = resp.headers.get("content-length")
            if clen and clen.isdigit() and int(clen) > _ART_MAX_BYTES:
                raise HTTPException(status_code=413, detail="Artwork image too large")
            buf = bytearray()
            async for chunk in resp.aiter_bytes(chunk_size=16384):
                buf.extend(chunk)
                if len(buf) > _ART_MAX_BYTES:
                    raise HTTPException(status_code=413, detail="Artwork image too large")
            if not buf:
                raise HTTPException(status_code=404, detail="Artwork unavailable")
            return ctype, bytes(buf)
    raise HTTPException(status_code=502, detail="Too many artwork redirects")


@app.get("/api/art")
async def proxy_artwork(url: str = Query(..., min_length=1, max_length=2048)) -> Response:
    """Same-origin cached proxy for allowlisted album-art CDNs so client canvas color extraction never hits CORS."""
    target = url.strip()
    sp_match = _SPOTIFY_ART_PATH_RE.match(target)
    if sp_match:
        resolved = await spotify_provider.get_track_artwork_url(sp_match.group(1))
        if not resolved:
            raise HTTPException(status_code=404, detail="Artwork not found")
        target = resolved
    target = _validate_art_url(target)

    headers_out = {"Cache-Control": "public, max-age=86400", "X-Content-Type-Options": "nosniff"}
    cached = _ART_CACHE.get(target)
    if cached:
        ts, media_type, body = cached
        if time.monotonic() - ts <= _ART_CACHE_TTL:
            _ART_CACHE.move_to_end(target)
            return Response(content=body, media_type=media_type, headers=headers_out)
        _ART_CACHE.pop(target, None)

    try:
        ctype, body = await _stream_art_response(_art_http(), target)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail="Could not fetch artwork") from exc

    _ART_CACHE[target] = (time.monotonic(), ctype, body)
    _ART_CACHE.move_to_end(target)
    while len(_ART_CACHE) > _ART_CACHE_MAX:
        _ART_CACHE.popitem(last=False)

    return Response(content=body, media_type=ctype, headers=headers_out)


# ---- Unlimited Guest Playlist Import (Spotify, YT Music, SoundCloud) ----


@app.post("/api/playlists/import")
async def import_playlist_or_profile(
    req: PlaylistImportRequest,
    request: Request,
    dj_spotify_session: str | None = Cookie(default=None),
) -> dict[str, object]:
    _rate_limit(request, "search", limit=60, window_sec=60.0)
    url = req.url.strip()

    sp_pl = spotify_provider.extract_playlist_id(url)
    if sp_pl:
        detail = await spotify_provider.get_playlist(sp_pl, session_id=dj_spotify_session)
        if not detail:
            raise HTTPException(status_code=404, detail="Could not load Spotify playlist (make sure it is public or log in)")
        return {"kind": "playlist", "detail": detail.model_dump()}

    if spotify_provider.extract_user_id(url):
        raise HTTPException(
            status_code=400,
            detail="Spotify blocks reading user profile playlists on Personal Tier — paste a specific public playlist link instead",
        )

    yt_pl = ytmusic_provider.extract_playlist_id(url)
    if yt_pl:
        detail = await ytmusic_provider.get_playlist(yt_pl)
        if not detail:
            raise HTTPException(status_code=404, detail="Could not load YouTube Music playlist")
        return {"kind": "playlist", "detail": detail.model_dump()}

    if soundcloud_provider.is_soundcloud_url(url):
        detail = await soundcloud_provider.get_playlist(url)
        if not detail:
            raise HTTPException(status_code=404, detail="Could not load SoundCloud playlist")
        return {"kind": "playlist", "detail": detail.model_dump()}

    raise HTTPException(status_code=400, detail="Paste a valid Spotify, YouTube Music, or HTTPS SoundCloud playlist URL")


@app.get("/api/playlists/{source}/{playlist_id:path}", response_model=PlaylistDetail)
async def get_playlist_detail(
    source: Literal["spotify", "ytmusic", "soundcloud"],
    playlist_id: str,
    request: Request,
    dj_spotify_session: str | None = Cookie(default=None),
) -> PlaylistDetail:
    _rate_limit(request, "search", limit=60, window_sec=60.0)
    detail: PlaylistDetail | None = None
    if source == "spotify":
        detail = await spotify_provider.get_playlist(playlist_id, session_id=dj_spotify_session)
    elif source == "ytmusic":
        detail = await ytmusic_provider.get_playlist(playlist_id)
    elif source == "soundcloud":
        try:
            clean = validate_soundcloud_url(playlist_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        detail = await soundcloud_provider.get_playlist(clean)
    if not detail:
        raise HTTPException(status_code=404, detail="Playlist not found")
    return detail


@app.get("/api/lyrics", response_model=LyricsResponse)
async def get_lyrics(
    request: Request,
    title: str = Query(..., min_length=1, max_length=200),
    artist: str = Query(default="", max_length=200),
    duration: float = Query(default=0.0, ge=0.0, le=7200.0),
    video_id: str | None = Query(default=None, max_length=32),
) -> LyricsResponse:
    _rate_limit(request, "search", limit=60, window_sec=60.0)
    return await lyrics_provider.get_lyrics(
        title=title,
        artist=artist,
        duration_sec=duration,
        video_id=video_id,
    )


# ---- Audio Streams (Built-in MP3 + MediaMTX WebRTC/WHEP & LL-HLS Proxy) ----


@app.get("/api/rooms/{code}/stream.mp3")
async def stream_room_mp3(code: str) -> StreamingResponse:
    room = _require_room(code)
    try:
        q = room.engine.broadcaster.subscribe_mp3()
    except RuntimeError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc

    async def _gen():
        try:
            while True:
                chunk = await q.get()
                if chunk is None:
                    break
                yield chunk
        finally:
            room.engine.broadcaster.unsubscribe_mp3(q)

    return StreamingResponse(
        _gen(),
        media_type="audio/mpeg",
        headers={
            "Cache-Control": "no-cache, no-store",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/api/rooms/{code}/whep")
async def proxy_whep_offer(code: str, request: Request) -> Response:
    room = _require_room(code)
    if not settings.enable_mediamtx:
        raise HTTPException(status_code=503, detail="MediaMTX WebRTC is disabled")
    room.engine.broadcaster.ensure_mediamtx_started()

    target = f"{settings.mediamtx_webrtc_url.rstrip('/')}/{room.engine.broadcaster.rtc_path}/whep"
    body = await request.body()
    if len(body) > _WHEP_MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="WHEP request body too large")
    client = _mtx_http()
    try:
        upstream = await client.post(
            target,
            content=body,
            headers={"Content-Type": request.headers.get("content-type", "application/sdp")},
        )
    except Exception as exc:
        logger.warning("MediaMTX WHEP offer error: %s", exc)
        raise HTTPException(status_code=502, detail="Audio stream server unavailable") from exc

    resp_headers: dict[str, str] = {}
    if "location" in upstream.headers:
        loc = upstream.headers["location"]
        session_part = loc.split("/whep/")[-1].strip("/") if "/whep/" in loc else loc.strip("/")
        if _WHEP_SESSION_RE.fullmatch(session_part):
            resp_headers["Location"] = f"/api/rooms/{room.code}/whep/{session_part}"
    for h in ("etag", "link", "accept-patch"):
        if h in upstream.headers:
            resp_headers[h] = upstream.headers[h]

    return Response(
        content=upstream.content,
        status_code=upstream.status_code,
        media_type=upstream.headers.get("content-type", "application/sdp"),
        headers=resp_headers,
    )


@app.api_route("/api/rooms/{code}/whep/{session_id}", methods=["PATCH", "DELETE"])
async def proxy_whep_session(code: str, session_id: str, request: Request) -> Response:
    room = _require_room(code)
    if not settings.enable_mediamtx:
        raise HTTPException(status_code=503, detail="MediaMTX WebRTC is disabled")
    if not _WHEP_SESSION_RE.fullmatch(session_id):
        raise HTTPException(status_code=400, detail="Invalid WHEP session ID")

    target = f"{settings.mediamtx_webrtc_url.rstrip('/')}/{room.engine.broadcaster.rtc_path}/whep/{session_id}"
    body = await request.body()
    if len(body) > _WHEP_MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="WHEP request body too large")
    fwd_headers = {"Content-Type": request.headers.get("content-type", "application/trickle-ice-sdpfrag")}
    if "if-match" in request.headers:
        fwd_headers["If-Match"] = request.headers["if-match"]
    try:
        upstream = await _mtx_http().request(request.method, target, content=body, headers=fwd_headers)
    except Exception as exc:
        logger.warning("MediaMTX WHEP session error: %s", exc)
        raise HTTPException(status_code=502, detail="Audio stream server unavailable") from exc
    return Response(content=upstream.content, status_code=upstream.status_code)


@app.get("/api/rooms/{code}/hls/{file_path:path}")
async def proxy_ll_hls(code: str, file_path: str, request: Request) -> Response:
    room = _require_room(code)
    if not settings.enable_mediamtx:
        raise HTTPException(status_code=503, detail="MediaMTX LL-HLS is disabled")
    if ".." in file_path or "/" in file_path or not _HLS_FILE_RE.fullmatch(file_path):
        raise HTTPException(status_code=400, detail="Invalid HLS asset filename")
    room.engine.broadcaster.ensure_mediamtx_started()

    base = f"{settings.mediamtx_hls_url.rstrip('/')}/{room.engine.broadcaster.hls_path}"
    query = request.url.query
    # MediaMTX v1.23.0 returns 302 -> ?cookieCheck=1 on initial index.m3u8 without session/cookie;
    # passing cookieCheck=1 upstream makes MediaMTX embed ?session=... directly in the playlist URLs.
    if file_path == "index.m3u8" and "session=" not in query and "cookieCheck=" not in query:
        query = f"{query}&cookieCheck=1" if query else "cookieCheck=1"

    target = f"{base}/{file_path}" + (f"?{query}" if query else "")
    fwd_headers: dict[str, str] = {}
    if "range" in request.headers:
        fwd_headers["Range"] = request.headers["range"]

    client = _mtx_http()
    try:
        upstream = await client.get(target, headers=fwd_headers)
    except httpx.TransportError:
        # Retry once on keep-alive socket reset
        try:
            upstream = await client.get(target, headers=fwd_headers)
        except Exception as exc:
            logger.warning("MediaMTX HLS error: %s", exc)
            raise HTTPException(status_code=502, detail="Audio stream server unavailable") from exc
    except Exception as exc:
        logger.warning("MediaMTX HLS error: %s", exc)
        raise HTTPException(status_code=502, detail="Audio stream server unavailable") from exc

    resp_headers = {"Cache-Control": "no-cache"}
    for h in ("content-range", "accept-ranges"):
        if h in upstream.headers:
            resp_headers[h] = upstream.headers[h]

    return Response(
        content=upstream.content,
        status_code=upstream.status_code,
        media_type=upstream.headers.get("content-type", "application/octet-stream"),
        headers=resp_headers,
    )


# ---- Static Frontend (SPA with strict path containment) ----


class PrecompressedStaticFiles(StaticFiles):
    """Serve Vite's content-hashed assets with long-lived caching, using .br/.gz siblings made at build time."""

    async def get_response(self, path: str, scope) -> Response:
        accepted: set[str] = set()
        for part in Headers(scope=scope).get("accept-encoding", "").lower().split(","):
            name, _, params = part.partition(";")
            if not re.fullmatch(r"q=0(?:\.0*)?", params.strip()):
                accepted.add(name.strip())

        resp: Response | None = None
        for encoding, ext in (("br", ".br"), ("gzip", ".gz")):
            if encoding in accepted and self.lookup_path(path + ext)[1] is not None:
                resp = await super().get_response(path + ext, scope)
                if resp.status_code != 304:
                    resp.headers["Content-Encoding"] = encoding
                    resp.headers["Content-Type"] = mimetypes.guess_type(path)[0] or "application/octet-stream"
                break
        if resp is None:
            resp = await super().get_response(path, scope)
        resp.headers["Vary"] = "Accept-Encoding"
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return resp


_static_path = Path(settings.static_dir)
if not _static_path.is_absolute():
    _static_path = (Path(__file__).resolve().parent.parent / settings.static_dir).resolve()
else:
    _static_path = _static_path.resolve()

if _static_path.exists():
    assets_dir = _static_path / "assets"
    if assets_dir.exists():
        app.mount("/assets", PrecompressedStaticFiles(directory=assets_dir), name="assets")

    @app.get("/{full_path:path}")
    async def serve_spa(full_path: str):
        clean_rel = full_path.lstrip("/")
        if clean_rel.startswith("api/"):
            raise HTTPException(status_code=404, detail="Not found")
        if clean_rel:
            candidate = (_static_path / clean_rel).resolve()
            if candidate.is_relative_to(_static_path) and candidate.is_file():
                return FileResponse(candidate)
        # Always revalidate the entry page so new builds are picked up immediately
        return FileResponse(_static_path / "index.html", headers={"Cache-Control": "no-cache"})
