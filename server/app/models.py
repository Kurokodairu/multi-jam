from __future__ import annotations

from enum import Enum
from typing import Any, Literal
from urllib.parse import urlparse
from pydantic import BaseModel, Field, field_validator


def clean_text(val: Any, default: str = "", max_len: int = 300) -> str:
    """Safely coerce & truncate external provider text to fit Track schema bounds."""
    if not isinstance(val, str):
        val = str(val) if val is not None else ""
    s = val.strip()
    if not s:
        s = default
    return s[:max_len]


def clean_duration(val: Any) -> int:
    """Safely coerce & clamp external provider durations to [0, 86400]."""
    try:
        d = int(round(float(val or 0)))
    except (TypeError, ValueError):
        return 0
    return max(0, min(86400, d))


def clean_url(val: Any, max_len: int = 1024) -> str | None:
    """Normalize protocol-relative URLs and drop non-http(s)/non-spotify-art URLs."""
    if not isinstance(val, str):
        return None
    s = val.strip()
    if not s:
        return None
    if s.startswith("//"):
        s = "https:" + s
    if not s.startswith(("https://", "http://", "/api/spotify/art/")):
        return None
    if len(s) > max_len:
        return None
    if s.startswith(("http://", "https://")):
        parsed = urlparse(s)
        if not parsed.hostname:
            return None
    return s


class TrackSource(str, Enum):
    YTMUSIC = "ytmusic"
    SOUNDCLOUD = "soundcloud"
    SPOTIFY = "spotify"


class Track(BaseModel):
    id: str = Field(..., min_length=1, max_length=512)
    source: TrackSource
    playback_source: Literal["ytmusic", "soundcloud"] | None = None
    playback_id: str | None = Field(default=None, max_length=512)
    playback_url: str | None = Field(default=None, max_length=1024)
    title: str = Field(..., max_length=300)
    artist: str = Field(..., max_length=300)
    album: str | None = Field(default=None, max_length=300)
    duration_sec: int = Field(default=0, ge=0, le=86400)
    artwork_url: str | None = Field(default=None, max_length=1024)
    source_url: str | None = Field(default=None, max_length=1024)
    isrc: str | None = Field(default=None, max_length=32)
    exact_match: bool = True
    match_note: str | None = Field(default=None, max_length=200)
    is_preview_only: bool = False
    is_official_audio: bool = False

    @field_validator("source_url", "artwork_url")
    @classmethod
    def _validate_safe_url(cls, v: str | None) -> str | None:
        if v is None:
            return None
        s = v.strip()
        if not s:
            return None
        if s.startswith(("https://", "http://", "/api/spotify/art/")):
            return s
        raise ValueError("URL must use http://, https://, or /api/spotify/art/")


class QueueItem(BaseModel):
    queue_item_id: str
    track: Track
    added_by: str
    added_by_id: str
    added_at: float
    skip_votes: list[str] = Field(default_factory=list)
    is_fallback: bool = False


class FallbackPlaylistState(BaseModel):
    name: str
    source: TrackSource
    total_tracks: int
    shuffle: bool = True
    mode: Literal["playlist", "vibe"] = "playlist"
    next_track: Track | None = None


class ResolveResult(BaseModel):
    status: Literal["matched", "needs_confirm", "unavailable"]
    track: Track | None = None
    candidates: list[Track] = Field(default_factory=list)
    reason: str | None = None


class PlaylistSummary(BaseModel):
    id: str
    source: TrackSource
    name: str
    owner: str | None = None
    track_count: int | None = None
    artwork_url: str | None = None
    url: str | None = None
    is_private: bool = False


class PlaylistDetail(BaseModel):
    playlist: PlaylistSummary
    tracks: list[Track] = Field(default_factory=list)


class RoomMember(BaseModel):
    user_id: str
    name: str
    is_host: bool = False
    online: bool = True


class PlaybackStatus(BaseModel):
    state: Literal["idle", "playing", "paused", "loading"] = "idle"
    current_item: QueueItem | None = None
    position_sec: float = 0.0
    duration_sec: float = 0.0
    crossfade_sec: float = 6.0
    volume: float = 1.0
    is_crossfading: bool = False
    next_ready: bool = False


class RoomState(BaseModel):
    room_code: str
    host_id: str
    host_name: str
    host_online: bool = True
    can_claim_host: bool = False
    members: list[RoomMember] = Field(default_factory=list)
    playback: PlaybackStatus = Field(default_factory=PlaybackStatus)
    queue: list[QueueItem] = Field(default_factory=list)
    history: list[QueueItem] = Field(default_factory=list)
    fallback: FallbackPlaylistState | None = None
    fair_queue: bool = True
    open_controls: bool = False
    vote_skip_threshold: int = 2
    stream_endpoints: dict[str, str] = Field(default_factory=dict)
    spotify_oauth_enabled: bool = False


class RoomSessionResponse(BaseModel):
    room: RoomState
    member_id: str
    member_token: str


class LyricWord(BaseModel):
    text: str
    start_ms: int
    end_ms: int


class LyricLine(BaseModel):
    text: str
    start_ms: int
    end_ms: int | None = None
    words: list[LyricWord] = Field(default_factory=list)


class LyricsResponse(BaseModel):
    found: bool = False
    instrumental: bool = False
    sync_type: Literal["word", "line", "plain", "none"] = "none"
    source: str | None = None
    lines: list[LyricLine] = Field(default_factory=list)
