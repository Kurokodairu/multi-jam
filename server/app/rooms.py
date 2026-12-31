from __future__ import annotations

import asyncio
import hashlib
import json
import random
import re
import secrets
import time
import uuid
from collections import deque
from typing import Literal

from fastapi import WebSocket

from app.audio.engine import CrossfadeAudioEngine
from app.config import settings
from app.models import FallbackPlaylistState, QueueItem, RoomMember, RoomState, Track, TrackSource
from app.providers.matcher import resolve_spotify_track_strict
from app.providers.soundcloud import soundcloud_provider, validate_soundcloud_url
from app.providers.ytmusic import validate_video_id, ytmusic_provider

ROOM_CODE_RE = re.compile(r"^[A-Z0-9]{4,6}$")
MAX_ROOMS = 20
MAX_QUEUE_SIZE = 100
MAX_MEMBERS_PER_ROOM = 80
MAX_SOCKETS_PER_MEMBER = 4
MAX_VIEWERS_PER_ROOM = 16
ROOM_IDLE_TTL_SEC = 45 * 60  # 45 minutes with 0 sockets & 0 audio listeners
ROOM_NO_MUSIC_TTL_SEC = 60 * 60  # 1 hour with no music playing (even if tabs/TV stay open)
HOST_OFFLINE_CLAIM_SEC = 60.0
_CLOSE_TASKS: set[asyncio.Task[None]] = set()


def _gen_room_code() -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alphabet) for _ in range(4))


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class _ClientSocket:
    """Per-WebSocket 1-slot coalescing sender so one sleeping phone can never stall the room."""

    def __init__(self, ws: WebSocket, member_id: str, on_dead, ticks: bool = False) -> None:
        self.ws = ws
        self.ticks = ticks  # client understands lightweight position ticks
        self.member_id = member_id
        self._on_dead = on_dead
        self._latest: str | None = None
        self._tick: str | None = None
        self._visual: str | None = None
        self._pong_pending: bool = False
        self._event = asyncio.Event()
        self._closed = False
        self._task = asyncio.create_task(self._sender())

    def send_latest(self, payload: str) -> None:
        if self._closed:
            return
        self._latest = payload
        self._tick = None  # the full state already carries a newer position
        self._event.set()

    def send_tick(self, payload: str) -> None:
        """Queue a position update without ever replacing a full state that is still waiting."""
        if self._closed:
            return
        self._tick = payload
        self._event.set()

    def send_visual(self, payload: str) -> None:
        """Coalesced low-priority visual telemetry slot for TV reactive lighting."""
        if self._closed:
            return
        self._visual = payload
        self._event.set()

    def send_pong(self) -> None:
        """Route pong frames through the single sender task so ws.send_text is never concurrent."""
        if self._closed:
            return
        self._pong_pending = True
        self._event.set()

    def _take(self) -> str | None:
        # Full state takes priority over pong so ping spam can never starve room updates
        if self._latest is not None:
            msg, self._latest = self._latest, None
            return msg
        if self._pong_pending:
            self._pong_pending = False
            return "pong"
        if self._tick is not None:
            msg, self._tick = self._tick, None
            return msg
        if self._visual is not None:
            msg, self._visual = self._visual, None
            return msg
        return None

    async def _close_ws_safely(self, code: int = 1011, reason: str = "Send timeout") -> None:
        try:
            await asyncio.wait_for(self.ws.close(code=code, reason=reason), timeout=1.0)
        except Exception:
            pass

    async def _sender(self) -> None:
        try:
            while not self._closed:
                await self._event.wait()
                self._event.clear()
                while (msg := self._take()) is not None:
                    try:
                        await asyncio.wait_for(self.ws.send_text(msg), timeout=2.0)
                    except Exception:
                        self._closed = True
                        self._on_dead(self)
                        t = asyncio.create_task(self._close_ws_safely())
                        _CLOSE_TASKS.add(t)
                        t.add_done_callback(_CLOSE_TASKS.discard)
                        return
        except asyncio.CancelledError:
            pass

    def close(self) -> None:
        self._closed = True
        self._event.set()
        if not self._task.done():
            self._task.cancel()


class PartyRoom:
    def __init__(self, code: str, host_name: str, host_offline_claim_sec: float = HOST_OFFLINE_CLAIM_SEC) -> None:
        self.code = code.upper()
        self.created_at = time.time()
        self.last_activity = self.created_at
        self.last_playback_at = self.created_at
        self.host_offline_claim_sec = host_offline_claim_sec

        self.queue: list[QueueItem] = []
        self.history: deque[QueueItem] = deque(maxlen=40)
        self.members: dict[str, RoomMember] = {}
        self._token_hashes: dict[str, str] = {}  # token_hash -> member_id
        self._sockets: dict[WebSocket, _ClientSocket] = {}
        self._viewer_sockets: dict[WebSocket, _ClientSocket] = {}
        self._last_sent_key: str | None = None
        self._host_disconnected_at: float | None = None
        self._disconnected_at: dict[str, float] = {}
        self._registered_at: dict[str, float] = {}
        self.fair_queue: bool = True
        self.open_controls: bool = False

        # Fallback (Auto-DJ) state — plays automatically whenever main queue is empty
        self._fallback_mode: Literal["playlist", "vibe"] | None = None
        self._fallback_name: str | None = None
        self._fallback_source: TrackSource | None = None
        self._fallback_tracks: list[Track] = []
        self._fallback_order: list[int] = []
        self._fallback_pos: int = 0
        self._fallback_shuffle: bool = True
        self._fallback_next_item: QueueItem | None = None
        self._fallback_prep_task: asyncio.Task[None] | None = None
        self._fallback_session_id: str | None = None
        self._vibe_seed_vid: str | None = None
        self._fallback_exhausted_until: float = 0.0

        self.host_id, self.initial_host_token = self.register_member(host_name or "Host", is_host=True)
        self.host_name = self.members[self.host_id].name

        self.engine = CrossfadeAudioEngine(
            room_code=self.code,
            peek_next_item=self._peek_next,
            pop_item_by_id=self._pop_by_id,
            on_track_finished=self._on_track_finished,
            notify_state_change=self.schedule_broadcast,
            notify_tick=self.broadcast_tick,
            notify_idle_check=self.broadcast_if_changed,
            notify_bass=self.broadcast_bass,
            has_visual_viewers=lambda: bool(self._viewer_sockets),
        )

    def register_member(self, name: str, is_host: bool = False) -> tuple[str, str]:
        now = time.time()
        if len(self.members) >= MAX_MEMBERS_PER_ROOM:
            # Prune the offline non-host member who disconnected longest ago (skip fresh pending joins)
            candidates = [
                (self._disconnected_at.get(mid, self._registered_at.get(mid, 0.0)), mid)
                for mid, m in self.members.items()
                if not m.online
                and mid != self.host_id
                and (now - self._registered_at.get(mid, 0.0)) > 15.0
            ]
            if not candidates:
                raise RuntimeError(f"Room member limit ({MAX_MEMBERS_PER_ROOM}) reached")
            candidates.sort()
            evict_id = candidates[0][1]
            self.members.pop(evict_id, None)
            self._disconnected_at.pop(evict_id, None)
            self._registered_at.pop(evict_id, None)
            self._token_hashes = {h: mid for h, mid in self._token_hashes.items() if mid != evict_id}
        member_id = "m_" + uuid.uuid4().hex[:10]
        token = secrets.token_urlsafe(32)
        clean_name = (name or "Guest").strip()[:40] or "Guest"
        self.members[member_id] = RoomMember(
            user_id=member_id,
            name=clean_name,
            is_host=is_host,
            online=False,  # marked online once the WebSocket actually connects
        )
        self._registered_at[member_id] = now
        self._token_hashes[_hash_token(token)] = member_id
        self.touch()
        return member_id, token

    def authenticate_token(self, token: str | None) -> str | None:
        if not token:
            return None
        return self._token_hashes.get(_hash_token(token))

    def touch(self) -> None:
        self.last_activity = time.time()

    def _is_music_active(self) -> bool:
        return self.engine.status().state in ("playing", "loading")

    def is_idle_expired(self, now: float | None = None) -> bool:
        now = now or time.time()
        if self._is_music_active():
            self.last_playback_at = now
            return False
        if (now - self.last_playback_at) > ROOM_NO_MUSIC_TTL_SEC:
            return True
        if self._sockets or self._viewer_sockets or self.engine.broadcaster.listener_count > 0:
            return False
        return (now - self.last_activity) > ROOM_IDLE_TTL_SEC

    @property
    def host_online(self) -> bool:
        if any(cs.member_id == self.host_id for cs in self._sockets.values()):
            return True
        # Give newly created room a grace window before host WS connects
        if self._host_disconnected_at is None:
            return (time.time() - self.created_at) < self.host_offline_claim_sec
        return False

    @property
    def can_claim_host(self) -> bool:
        if self.host_online:
            return False
        if self._host_disconnected_at is None:
            return (time.time() - self.created_at) >= self.host_offline_claim_sec
        return (time.time() - self._host_disconnected_at) >= self.host_offline_claim_sec

    async def start(self) -> None:
        await self.engine.start()

    async def stop(self) -> None:
        if self._fallback_prep_task and not self._fallback_prep_task.done():
            self._fallback_prep_task.cancel()
        sockets = list(self._sockets.values()) + list(self._viewer_sockets.values())
        self._sockets.clear()
        self._viewer_sockets.clear()
        for cs in sockets:
            cs.close()
            try:
                await asyncio.wait_for(cs.ws.close(code=4404, reason="Room closed"), timeout=1.0)
            except Exception:
                pass
        await self.engine.stop()

    def _peek_next(self) -> QueueItem | None:
        # Main party queue ALWAYS goes first!
        if self.queue:
            return self.queue[0]
        # Otherwise play from Host's Fallback Playlist or Endless Vibe Auto-DJ
        if self._fallback_next_item is not None:
            return self._fallback_next_item
        if self._fallback_tracks or self._fallback_mode == "vibe":
            self._schedule_fallback_prep()
        return None

    def _pop_by_id(self, queue_item_id: str) -> QueueItem | None:
        for idx, item in enumerate(self.queue):
            if item.queue_item_id == queue_item_id:
                return self.queue.pop(idx)
        if self._fallback_next_item and self._fallback_next_item.queue_item_id == queue_item_id:
            item = self._fallback_next_item
            self._fallback_next_item = None
            if self._fallback_tracks or self._fallback_mode == "vibe":
                self._schedule_fallback_prep()
            return item
        return None

    def _rebuild_fallback_order(self) -> None:
        n = len(self._fallback_tracks)
        self._fallback_order = list(range(n))
        if self._fallback_shuffle and n > 1:
            random.shuffle(self._fallback_order)
        self._fallback_pos = 0

    def _schedule_fallback_prep(self) -> None:
        if (not self._fallback_tracks and self._fallback_mode != "vibe") or self._fallback_next_item is not None:
            return
        if time.monotonic() < self._fallback_exhausted_until:
            return
        if self._fallback_prep_task and not self._fallback_prep_task.done():
            return
        self._fallback_prep_task = asyncio.create_task(self._prepare_next_fallback_item())

    def _pick_vibe_seed_vid(self) -> str | None:
        candidates: list[Track] = []
        cur = self.engine.status().current_item
        if cur:
            candidates.append(cur.track)
        candidates.extend(item.track for item in self.queue[:3])
        candidates.extend(item.track for item in list(self.history)[:5])
        for t in candidates:
            if t.playback_source == "ytmusic" and t.playback_id:
                try:
                    return validate_video_id(t.playback_id)
                except ValueError:
                    continue
        if self._vibe_seed_vid:
            return self._vibe_seed_vid
        return None

    async def _prepare_vibe_next_item(self) -> None:
        backoff = 3.0
        empty_passes = 0
        while self._fallback_mode == "vibe" and self._fallback_next_item is None:
            seed_vid = self._pick_vibe_seed_vid()
            if not seed_vid:
                return
            recs = await ytmusic_provider.get_recommendations(seed_vid, limit=18)
            excluded: set[str] = set()
            for item in self.engine.active_or_fading_items():
                excluded |= self._track_identity(item.track)
            for item in self.queue:
                excluded |= self._track_identity(item.track)
            for item in list(self.history)[:25]:
                excluded |= self._track_identity(item.track)
            fresh = [
                t for t in recs
                if not (self._track_identity(t) & excluded) and t.playback_source == "ytmusic" and t.playback_id
            ]
            if fresh:
                chosen = random.choice(fresh[: min(5, len(fresh))])
                vid = validate_video_id(chosen.playback_id or chosen.id)
                playable = chosen.model_copy(
                    update={
                        "id": vid,
                        "playback_source": "ytmusic",
                        "playback_id": vid,
                        "playback_url": f"https://music.youtube.com/watch?v={vid}",
                    }
                )
                self._vibe_seed_vid = vid
                self._fallback_next_item = QueueItem(
                    queue_item_id="fb_" + uuid.uuid4().hex[:8],
                    track=playable,
                    added_by="Endless Vibe",
                    added_by_id="__fallback__",
                    added_at=time.time(),
                    is_fallback=True,
                )
                self.engine.notify_queue_updated()
                self.schedule_broadcast()
                return
            empty_passes += 1
            if empty_passes >= 3:
                self._fallback_exhausted_until = time.monotonic() + 60.0
                return
            await asyncio.sleep(backoff)
            backoff = min(30.0, backoff * 1.5)

    async def _prepare_next_fallback_item(self) -> None:
        """Pick & verify the next playable track from the fallback playlist or Endless Vibe."""
        my_task = asyncio.current_task()
        try:
            if self._fallback_mode == "vibe":
                await self._prepare_vibe_next_item()
                return
            backoff = 3.0
            empty_passes = 0
            while self._fallback_tracks and self._fallback_next_item is None:
                total = len(self._fallback_tracks)
                attempts = min(total, 15)
                found = False
                for _ in range(attempts):
                    if not self._fallback_tracks or self._fallback_mode != "playlist":
                        return
                    if self._fallback_pos >= len(self._fallback_order):
                        self._rebuild_fallback_order()
                    idx = self._fallback_order[self._fallback_pos]
                    self._fallback_pos += 1
                    cand = self._fallback_tracks[idx]

                    playable: Track | None = None
                    try:
                        if cand.source == TrackSource.SPOTIFY:
                            res = await resolve_spotify_track_strict(cand, session_id=self._fallback_session_id)
                            if res.status == "matched" and res.track:
                                playable = res.track
                        elif cand.source == TrackSource.YTMUSIC:
                            vid = validate_video_id(cand.playback_id or cand.id)
                            playable = cand.model_copy(
                                update={
                                    "id": vid,
                                    "playback_source": "ytmusic",
                                    "playback_id": vid,
                                    "playback_url": f"https://music.youtube.com/watch?v={vid}",
                                }
                            )
                        elif cand.source == TrackSource.SOUNDCLOUD and not cand.is_preview_only:
                            clean = validate_soundcloud_url(cand.playback_id or cand.source_url or "")
                            # Re-verify SoundCloud tracks with missing or preview-length (<=32s) duration
                            needs_check = cand.duration_sec <= 0 or cand.duration_sec <= 32
                            full = await soundcloud_provider.get_track_from_url(clean) if needs_check else cand
                            if full and not full.is_preview_only:
                                playable = full
                    except Exception:
                        playable = None

                    if playable is not None:
                        self._fallback_next_item = QueueItem(
                            queue_item_id="fb_" + uuid.uuid4().hex[:8],
                            track=playable,
                            added_by=f"Auto-DJ ({self._fallback_name or 'Playlist'})",
                            added_by_id="__fallback__",
                            added_at=time.time(),
                            is_fallback=True,
                        )
                        self.engine.notify_queue_updated()
                        self.schedule_broadcast()
                        found = True
                        return
                if not found:
                    empty_passes += 1
                    if empty_passes >= 3:
                        self._fallback_exhausted_until = time.monotonic() + 60.0
                        return
                    await asyncio.sleep(backoff)
                    backoff = min(30.0, backoff * 1.5)
        except asyncio.CancelledError:
            pass
        finally:
            if self._fallback_prep_task is my_task:
                self._fallback_prep_task = None

    async def set_fallback_playlist(
        self,
        name: str,
        source: TrackSource,
        tracks: list[Track],
        shuffle: bool = True,
        session_id: str | None = None,
    ) -> None:
        self.touch()
        playable_tracks = [t for t in tracks if not t.is_preview_only]
        if not playable_tracks:
            raise ValueError("Playlist has no playable tracks")
        if self._fallback_prep_task and not self._fallback_prep_task.done():
            self._fallback_prep_task.cancel()
        self._fallback_prep_task = None
        self._fallback_mode = "playlist"
        self._fallback_name = name[:120]
        self._fallback_source = source
        self._fallback_tracks = playable_tracks
        self._fallback_shuffle = shuffle
        self._fallback_session_id = session_id
        self._fallback_next_item = None
        self._fallback_exhausted_until = 0.0
        self._rebuild_fallback_order()
        self._schedule_fallback_prep()
        self.engine.notify_queue_updated()
        self.schedule_broadcast()

    async def set_fallback_vibe(self) -> None:
        """Enable zero-config Endless Vibe Auto-DJ seeded from whatever played in the room."""
        self.touch()
        if self._fallback_prep_task and not self._fallback_prep_task.done():
            self._fallback_prep_task.cancel()
        self._fallback_prep_task = None
        self._fallback_mode = "vibe"
        self._fallback_name = "Endless Vibe"
        self._fallback_source = TrackSource.YTMUSIC
        self._fallback_tracks = []
        self._fallback_order = []
        self._fallback_pos = 0
        self._fallback_session_id = None
        self._fallback_next_item = None
        self._fallback_exhausted_until = 0.0
        self._schedule_fallback_prep()
        self.engine.notify_queue_updated()
        self.schedule_broadcast()

    async def set_fallback_shuffle(self, shuffle: bool) -> None:
        self.touch()
        if self._fallback_prep_task and not self._fallback_prep_task.done():
            self._fallback_prep_task.cancel()
        self._fallback_prep_task = None
        self._fallback_shuffle = shuffle
        self._fallback_exhausted_until = 0.0
        if self._fallback_tracks and self._fallback_mode == "playlist":
            self._rebuild_fallback_order()
            self._fallback_next_item = None
            self._schedule_fallback_prep()
            self.engine.notify_queue_updated()
        self.schedule_broadcast()

    async def clear_fallback_playlist(self) -> None:
        self.touch()
        if self._fallback_prep_task and not self._fallback_prep_task.done():
            self._fallback_prep_task.cancel()
        self._fallback_prep_task = None
        self._fallback_mode = None
        self._fallback_name = None
        self._fallback_source = None
        self._fallback_tracks = []
        self._fallback_order = []
        self._fallback_pos = 0
        self._fallback_next_item = None
        self._vibe_seed_vid = None
        self._fallback_exhausted_until = 0.0
        self.engine.notify_queue_updated()
        self.schedule_broadcast()

    def _on_track_finished(self, item: QueueItem) -> None:
        self.last_playback_at = time.time()
        self.history.appendleft(item)
        if item.track.playback_source == "ytmusic" and item.track.playback_id:
            self._vibe_seed_vid = item.track.playback_id
        if self._fallback_mode == "vibe" and self._fallback_next_item is None:
            self._fallback_exhausted_until = 0.0
            self._schedule_fallback_prep()

    def stream_endpoints(self) -> dict[str, str]:
        code = self.code
        endpoints = {"mp3": f"/api/rooms/{code}/stream.mp3"}
        if settings.enable_mediamtx:
            endpoints["whep"] = f"/api/rooms/{code}/whep"
            endpoints["hls"] = f"/api/rooms/{code}/hls/index.m3u8"
        return endpoints

    @property
    def vote_skip_threshold(self) -> int:
        online_count = max(1, sum(1 for m in self.members.values() if m.online))
        if online_count <= 2:
            return 2
        return max(2, (online_count // 2) + 1)

    def to_state(self) -> RoomState:
        fb_state = None
        if self._fallback_mode == "vibe":
            fb_state = FallbackPlaylistState(
                name=self._fallback_name or "Endless Vibe",
                source=TrackSource.YTMUSIC,
                total_tracks=0,
                shuffle=True,
                mode="vibe",
                next_track=self._fallback_next_item.track if self._fallback_next_item else None,
            )
        elif self._fallback_tracks and self._fallback_name and self._fallback_source:
            fb_state = FallbackPlaylistState(
                name=self._fallback_name,
                source=self._fallback_source,
                total_tracks=len(self._fallback_tracks),
                shuffle=self._fallback_shuffle,
                mode="playlist",
                next_track=self._fallback_next_item.track if self._fallback_next_item else None,
            )
        return RoomState(
            room_code=self.code,
            host_id=self.host_id,
            host_name=self.host_name,
            host_online=self.host_online,
            can_claim_host=self.can_claim_host,
            members=list(self.members.values()),
            playback=self.engine.status(),
            queue=list(self.queue),
            history=list(self.history),
            fallback=fb_state,
            fair_queue=self.fair_queue,
            open_controls=self.open_controls,
            vote_skip_threshold=self.vote_skip_threshold,
            stream_endpoints=self.stream_endpoints(),
            spotify_oauth_enabled=bool(settings.spotify_client_id),
        )

    async def add_socket(
        self,
        ws: WebSocket,
        member_id: str,
        name: str | None = None,
        ticks: bool = False,
        already_accepted: bool = False,
    ) -> _ClientSocket | None:
        if not already_accepted:
            await ws.accept()
        if member_id not in self.members:
            try:
                await asyncio.wait_for(ws.close(code=4401, reason="Unauthorized"), timeout=1.0)
            except Exception:
                pass
            return None
        self.touch()
        self.engine.broadcaster.ensure_mediamtx_started()
        member_sockets = [other for other in self._sockets.values() if other.member_id == member_id]
        if len(member_sockets) >= MAX_SOCKETS_PER_MEMBER:
            oldest = member_sockets[0]
            self._sockets.pop(oldest.ws, None)
            oldest.close()
            t = asyncio.create_task(oldest._close_ws_safely(code=1000, reason="Replaced by newer session"))
            _CLOSE_TASKS.add(t)
            t.add_done_callback(_CLOSE_TASKS.discard)
        self.members[member_id].online = True
        self._disconnected_at.pop(member_id, None)
        if name and name.strip():
            self.members[member_id].name = name.strip()[:40]
            if member_id == self.host_id:
                self.host_name = self.members[member_id].name
        if member_id == self.host_id:
            self._host_disconnected_at = None

        cs = _ClientSocket(ws, member_id, self._drop_client_socket, ticks=ticks)
        self._sockets[ws] = cs
        self.schedule_broadcast()
        return cs

    def _drop_client_socket(self, cs: _ClientSocket) -> None:
        self._sockets.pop(cs.ws, None)
        cs.close()
        still_connected = any(other.member_id == cs.member_id for other in self._sockets.values())
        if not still_connected and cs.member_id in self.members:
            now = time.time()
            self.members[cs.member_id].online = False
            self._disconnected_at[cs.member_id] = now
            if cs.member_id == self.host_id:
                self._host_disconnected_at = now
        self.schedule_broadcast()

    def remove_socket(self, ws: WebSocket) -> None:
        cs = self._sockets.get(ws)
        if cs:
            self._drop_client_socket(cs)

    async def add_viewer_socket(
        self,
        ws: WebSocket,
        ticks: bool = False,
        already_accepted: bool = False,
    ) -> _ClientSocket | None:
        """Read-only viewer WebSocket for TV / Living Room big-screen display."""
        if not already_accepted:
            await ws.accept()
        if len(self._viewer_sockets) >= MAX_VIEWERS_PER_ROOM:
            try:
                await asyncio.wait_for(ws.close(code=4429, reason="Too many TV viewers"), timeout=1.0)
            except Exception:
                pass
            return None
        self.touch()
        self.engine.broadcaster.ensure_mediamtx_started()
        cs = _ClientSocket(ws, "__tv__", self._drop_viewer_socket, ticks=ticks)
        self._viewer_sockets[ws] = cs
        cs.send_latest(self._full_payload(self.to_state(), ticks))
        return cs

    def broadcast_bass(self, level: float) -> None:
        """Send low-priority sub-bass level ONLY to TV viewer sockets."""
        if not self._viewer_sockets:
            return
        payload = f'{{"type":"v","b":{level:.3f}}}'
        for cs in self._viewer_sockets.values():
            cs.send_visual(payload)

    def _drop_viewer_socket(self, cs: _ClientSocket) -> None:
        self._viewer_sockets.pop(cs.ws, None)
        cs.close()

    def remove_viewer_socket(self, ws: WebSocket) -> None:
        cs = self._viewer_sockets.get(ws)
        if cs:
            self._drop_viewer_socket(cs)

    def schedule_broadcast(self) -> None:
        """Non-blocking fan-out: copies serialized state into each client's 1-slot buffer."""
        if self._is_music_active():
            self.last_playback_at = time.time()
        if not self._sockets and not self._viewer_sockets:
            return
        state = self.to_state()
        self._last_sent_key = self._state_key(state)
        self._send_full(state, self._clients())

    def broadcast_tick(self) -> None:
        """
        Once-a-second playback update: only the position, unless anything else changed.
        Comparing the whole state also catches time-based fields such as `can_claim_host`.
        """
        if self._is_music_active():
            self.last_playback_at = time.time()
        clients = self._clients()
        if not clients:
            return
        state = self.to_state()
        key = self._state_key(state)
        if key != self._last_sent_key:
            self._last_sent_key = key
            self._send_full(state, clients)
            return
        self._send_full(state, [cs for cs in clients if not cs.ticks])
        tick = json.dumps({"type": "tick", "position_sec": state.playback.position_sec})
        for cs in clients:
            if cs.ticks:
                cs.send_tick(tick)

    def broadcast_if_changed(self) -> None:
        """Emit full state while idle/paused only when a non-position field (e.g. can_claim_host) flips."""
        clients = self._clients()
        if not clients:
            return
        state = self.to_state()
        key = self._state_key(state)
        if key != self._last_sent_key:
            self._last_sent_key = key
            self._send_full(state, clients)

    def _clients(self) -> list[_ClientSocket]:
        return [*self._sockets.values(), *self._viewer_sockets.values()]

    @staticmethod
    def _full_payload(state: RoomState, ticks: bool) -> str:
        # Tick-aware clients never show history, which is over half of the payload
        return state.model_dump_json(exclude={"history"} if ticks else None)

    def _send_full(self, state: RoomState, clients: list[_ClientSocket]) -> None:
        payloads: dict[bool, str] = {}
        for cs in clients:
            if cs.ticks not in payloads:
                payloads[cs.ticks] = self._full_payload(state, cs.ticks)
            cs.send_latest(payloads[cs.ticks])

    @staticmethod
    def _state_key(state: RoomState) -> str:
        return state.model_dump_json(exclude={"history": True, "playback": {"position_sec"}})

    @staticmethod
    def _track_identity(track: Track) -> set[str]:
        keys = {f"{track.source.value}:{track.id}"}
        if track.playback_source and track.playback_id:
            keys.add(f"{track.playback_source}:{track.playback_id}")
        return keys

    def find_duplicate(self, track: Track) -> str | None:
        """Return a human-readable reason if the exact track is playing, fading in, or queued."""
        incoming = self._track_identity(track)
        for cur in self.engine.active_or_fading_items():
            if self._track_identity(cur.track) & incoming:
                return f'"{track.title}" is already playing right now'
        for item in self.queue:
            if self._track_identity(item.track) & incoming:
                return f'"{track.title}" is already in the queue (added by {item.added_by})'
        return None

    def _interleave_fair_queue(self) -> None:
        """Re-order existing queue into fair round-robin turns by contributor."""
        if len(self.queue) <= 1:
            return
        buckets: dict[str, list[QueueItem]] = {}
        order: list[str] = []
        for item in self.queue:
            uid = item.added_by_id
            if uid not in buckets:
                buckets[uid] = []
                order.append(uid)
            buckets[uid].append(item)
        interleaved: list[QueueItem] = []
        while any(buckets.values()):
            for uid in order:
                if buckets[uid]:
                    interleaved.append(buckets[uid].pop(0))
        self.queue = interleaved

    def _insert_fair(self, new_item: QueueItem) -> None:
        """Insert into fair round-robin turn slot so nobody hogs the queue."""
        prior_by_user = sum(1 for it in self.queue if it.added_by_id == new_item.added_by_id)
        counts: dict[str, int] = {}
        insert_at = len(self.queue)
        for idx, it in enumerate(self.queue):
            uid = it.added_by_id
            round_idx = counts.get(uid, 0)
            counts[uid] = round_idx + 1
            if round_idx > prior_by_user:
                insert_at = idx
                break
        self.queue.insert(insert_at, new_item)

    async def set_fair_queue(self, enabled: bool) -> None:
        self.touch()
        self.fair_queue = enabled
        if enabled:
            self._interleave_fair_queue()
            self.engine.notify_queue_updated()
        self.schedule_broadcast()

    async def set_open_controls(self, enabled: bool) -> None:
        self.touch()
        self.open_controls = enabled
        self.schedule_broadcast()

    def can_control_playback(self, member_id: str) -> bool:
        return member_id == self.host_id or self.open_controls

    async def add_track(self, track: Track, member_id: str, play_next: bool = False) -> QueueItem:
        if len(self.queue) >= MAX_QUEUE_SIZE:
            raise ValueError(f"Queue is full (max {MAX_QUEUE_SIZE} songs)")
        dup_reason = self.find_duplicate(track)
        if dup_reason:
            raise ValueError(dup_reason)
        self.touch()
        member = self.members.get(member_id)
        added_by = member.name if member else "Guest"
        item = QueueItem(
            queue_item_id=uuid.uuid4().hex[:10],
            track=track,
            added_by=added_by,
            added_by_id=member_id,
            added_at=time.time(),
        )
        if play_next and self.queue:
            self.queue.insert(0, item)
        elif self.fair_queue:
            self._insert_fair(item)
        else:
            self.queue.append(item)
        if self._fallback_mode == "vibe" and self._fallback_next_item is None:
            self._fallback_exhausted_until = 0.0
            self._schedule_fallback_prep()
        self.engine.notify_queue_updated()
        self.schedule_broadcast()
        return item

    async def remove_item(self, queue_item_id: str, member_id: str) -> bool:
        self.touch()
        for idx, item in enumerate(self.queue):
            if item.queue_item_id == queue_item_id:
                if not self.can_control_playback(member_id) and item.added_by_id != member_id:
                    raise PermissionError("Only the host or the person who added this song can remove it")
                self.queue.pop(idx)
                self.engine.notify_queue_updated()
                self.schedule_broadcast()
                return True
        return False

    async def reorder_queue(self, ordered_ids: list[str], member_id: str) -> None:
        self.touch()
        if not self.can_control_playback(member_id):
            raise PermissionError("Only the host can reorder the queue")
        by_id = {item.queue_item_id: item for item in self.queue}
        seen: set[str] = set()
        new_queue: list[QueueItem] = []
        for i in ordered_ids:
            if i in by_id and i not in seen:
                seen.add(i)
                new_queue.append(by_id[i])
        for item in self.queue:
            if item.queue_item_id not in seen:
                new_queue.append(item)
        self.queue = new_queue
        self.engine.notify_queue_updated()
        self.schedule_broadcast()

    async def vote_skip(self, member_id: str) -> bool:
        self.touch()
        current = self.engine.status().current_item
        if not current:
            return False
        if member_id == self.host_id:
            return await self.engine.skip()
        if member_id in current.skip_votes:
            current.skip_votes.remove(member_id)
            self.schedule_broadcast()
            return False
        current.skip_votes.append(member_id)
        if len(current.skip_votes) >= self.vote_skip_threshold:
            skipped = await self.engine.skip()
            if not skipped and self.engine._fading:
                self.engine.request_skip_item(current.queue_item_id)
                self.schedule_broadcast()
            return skipped
        self.schedule_broadcast()
        return False

    async def clear_queue(self, requester_id: str) -> int:
        self.touch()
        if requester_id != self.host_id:
            raise PermissionError("Only the host can clear the queue")
        removed = len(self.queue)
        self.queue.clear()
        self.engine.notify_queue_updated()
        self.schedule_broadcast()
        return removed

    async def clear_member_tracks(self, target_member_id: str, requester_id: str) -> int:
        self.touch()
        if requester_id != self.host_id:
            raise PermissionError("Only the host can clear a guest's songs")
        before = len(self.queue)
        self.queue = [it for it in self.queue if it.added_by_id != target_member_id]
        removed = before - len(self.queue)
        if removed:
            self.engine.notify_queue_updated()
            self.schedule_broadcast()
        return removed

    async def kick_member(self, target_member_id: str, requester_id: str, purge_tracks: bool = True) -> None:
        self.touch()
        if requester_id != self.host_id:
            raise PermissionError("Only the host can remove guests")
        if target_member_id == self.host_id:
            raise ValueError("Host cannot kick themselves")
        if target_member_id not in self.members:
            raise ValueError("Member not found in room")
        self.members.pop(target_member_id, None)
        self._disconnected_at.pop(target_member_id, None)
        self._registered_at.pop(target_member_id, None)
        self._token_hashes = {h: mid for h, mid in self._token_hashes.items() if mid != target_member_id}
        if purge_tracks:
            self.queue = [it for it in self.queue if it.added_by_id != target_member_id]
        kicked_sockets = [cs for cs in self._sockets.values() if cs.member_id == target_member_id]
        for cs in kicked_sockets:
            self._sockets.pop(cs.ws, None)
            cs.close()
            t = asyncio.create_task(cs._close_ws_safely(code=4401, reason="Removed by host"))
            _CLOSE_TASKS.add(t)
            t.add_done_callback(_CLOSE_TASKS.discard)
        self.engine.notify_queue_updated()
        self.schedule_broadcast()

    async def transfer_host(self, new_host_id: str, requester_id: str, claim: bool = False) -> None:
        self.touch()
        if claim:
            if not self.can_claim_host:
                raise PermissionError("Host is still active — ask the host to hand over control")
            new_host_id = requester_id
        elif requester_id != self.host_id:
            raise PermissionError("Only the current host can hand over host control")

        if new_host_id not in self.members:
            raise ValueError("Target member not found in room")

        for m in self.members.values():
            m.is_host = m.user_id == new_host_id
        self.host_id = new_host_id
        self.host_name = self.members[new_host_id].name
        self._host_disconnected_at = None if any(cs.member_id == new_host_id for cs in self._sockets.values()) else time.time()
        self.schedule_broadcast()


class RoomManager:
    def __init__(self) -> None:
        self._rooms: dict[str, PartyRoom] = {}
        self._lock = asyncio.Lock()
        self._reaper_task: asyncio.Task[None] | None = None

    def start_reaper(self) -> None:
        if self._reaper_task is None or self._reaper_task.done():
            self._reaper_task = asyncio.create_task(self._reap_loop())

    async def _reap_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(60)
                await self.evict_idle_rooms()
        except asyncio.CancelledError:
            pass

    async def evict_idle_rooms(self) -> None:
        now = time.time()
        to_remove: list[PartyRoom] = []
        async with self._lock:
            for code, room in list(self._rooms.items()):
                if room.is_idle_expired(now):
                    to_remove.append(self._rooms.pop(code))
        for room in to_remove:
            await room.stop()

    async def create_room(self, host_name: str, preferred_code: str | None = None) -> tuple[PartyRoom, str, str]:
        async with self._lock:
            if len(self._rooms) >= MAX_ROOMS:
                raise RuntimeError(f"Maximum active rooms ({MAX_ROOMS}) reached")
            code = (preferred_code or "").strip().upper()
            if code and not ROOM_CODE_RE.fullmatch(code):
                raise ValueError("Room code must be 4-6 letters or numbers")
            if not code or code in self._rooms:
                code = _gen_room_code()
                while code in self._rooms:
                    code = _gen_room_code()
            room = PartyRoom(code=code, host_name=host_name or "Host")
            await room.start()
            self._rooms[code] = room
            return room, room.host_id, room.initial_host_token

    def get(self, code: str) -> PartyRoom | None:
        clean = code.strip().upper()
        if not ROOM_CODE_RE.fullmatch(clean):
            return None
        return self._rooms.get(clean)

    def list_codes(self) -> list[str]:
        return list(self._rooms.keys())

    async def shutdown(self) -> None:
        if self._reaper_task and not self._reaper_task.done():
            self._reaper_task.cancel()
        for room in list(self._rooms.values()):
            await room.stop()
        self._rooms.clear()


room_manager = RoomManager()
