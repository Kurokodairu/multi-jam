from __future__ import annotations

import asyncio
import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import parse_qs, urlparse

from pydantic import ValidationError
from ytmusicapi import YTMusic

from app.config import settings
from app.models import PlaylistDetail, PlaylistSummary, Track, TrackSource, clean_duration, clean_text, clean_url

logger = logging.getLogger(__name__)

_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_PLAYLIST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
_ALLOWED_YT_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}


def validate_video_id(video_id: str) -> str:
    vid = video_id.strip()
    if not _VIDEO_ID_RE.fullmatch(vid):
        raise ValueError("Invalid YouTube video ID")
    return vid


def validate_playlist_id(playlist_id: str) -> str:
    pid = playlist_id.strip()
    if not _PLAYLIST_ID_RE.fullmatch(pid):
        raise ValueError("Invalid YouTube playlist ID")
    return pid


def _parse_duration(raw: Any) -> int:
    if isinstance(raw, (int, float)):
        return int(raw)
    if not isinstance(raw, str):
        return 0
    parts = [p for p in raw.strip().split(":") if p.isdigit()]
    if len(parts) == 2:
        return int(parts[0]) * 60 + int(parts[1])
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
    return 0


def _best_thumb(thumbnails: list[dict[str, Any]] | None) -> str | None:
    if not thumbnails:
        return None
    best = max(thumbnails, key=lambda t: t.get("width", 0) or 0)
    return best.get("url")


def _extract_artists(item: dict[str, Any]) -> str:
    artists = item.get("artists") or []
    names = [a.get("name", "").strip() for a in artists if isinstance(a, dict) and a.get("name")]
    if names:
        return ", ".join(names)
    author = item.get("author") or item.get("uploader") or ""
    if isinstance(author, dict):
        return author.get("name", "Unknown Artist")
    return str(author or "Unknown Artist")


def _item_to_track(item: dict[str, Any], official_song: bool = False) -> Track | None:
    video_id = item.get("videoId")
    if not video_id or not _VIDEO_ID_RE.fullmatch(str(video_id)):
        return None
    duration = item.get("duration_seconds")
    if duration is None:
        duration = _parse_duration(item.get("duration") or item.get("length"))
    album_obj = item.get("album")
    album_name = album_obj.get("name") if isinstance(album_obj, dict) else None
    result_type = (item.get("resultType") or "").lower()
    is_official = official_song or result_type == "song" or bool(album_name)
    thumbs = item.get("thumbnails") or item.get("thumbnail")
    try:
        return Track(
            id=video_id,
            source=TrackSource.YTMUSIC,
            playback_source="ytmusic",
            playback_id=video_id,
            playback_url=f"https://music.youtube.com/watch?v={video_id}",
            title=clean_text(item.get("title"), "Unknown Track"),
            artist=clean_text(_extract_artists(item), "Unknown Artist"),
            album=clean_text(album_name) or None,
            duration_sec=clean_duration(duration),
            artwork_url=clean_url(_best_thumb(thumbs)),
            source_url=f"https://music.youtube.com/watch?v={video_id}",
            exact_match=True,
            is_official_audio=is_official,
        )
    except ValidationError:
        return None


class YouTubeMusicProvider:
    def __init__(self) -> None:
        self._local = threading.local()
        self._init_lock = threading.Lock()
        self._sessions: list[Any] = []
        self._executor: ThreadPoolExecutor | None = None

    def _pool(self) -> ThreadPoolExecutor:
        if self._executor is None:
            with self._init_lock:
                if self._executor is None:
                    self._executor = ThreadPoolExecutor(max_workers=12, thread_name_prefix="ytm")
        return self._executor

    async def _run_in_pool(self, fn, *args):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._pool(), fn, *args)

    def _client(self, reset: bool = False) -> YTMusic:
        client = getattr(self._local, "ytm", None)
        if reset or client is None:
            # YTMusic wraps a non-thread-safe requests.Session and touches locale in __init__
            with self._init_lock:
                client = YTMusic()
                sess = getattr(client, "_session", None)
                if sess is not None and hasattr(sess, "request"):
                    orig_request = sess.request

                    def _request_with_timeout(method, url, **kwargs):
                        kwargs.setdefault("timeout", 12.0)
                        return orig_request(method, url, **kwargs)

                    sess.request = _request_with_timeout
                    self._sessions.append(sess)
            self._local.ytm = client
        return client

    def close(self) -> None:
        with self._init_lock:
            sessions, self._sessions = self._sessions, []
            executor, self._executor = self._executor, None
        for sess in sessions:
            try:
                sess.close()
            except Exception:
                pass
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)

    def _call_with_retry(self, fn):
        """Execute a YTMusic call, recreating the thread-local session once on transient errors."""
        try:
            return fn(self._client())
        except Exception as first_err:
            logger.debug("YTMusic call failed, resetting session and retrying once: %s", first_err)
            return fn(self._client(reset=True))

    async def warm_up(self) -> None:
        """Initialize YTMusic HTTP session at startup."""
        try:
            await self._run_in_pool(self._client)
        except Exception as exc:
            logger.warning("YTMusic warm-up failed (will retry on first request): %s", exc)

    def extract_video_id(self, url_or_id: str) -> str | None:
        text = url_or_id.strip()
        if _VIDEO_ID_RE.fullmatch(text):
            return text
        parsed = urlparse(text)
        if parsed.scheme not in ("http", "https"):
            return None
        host = (parsed.hostname or "").lower()
        if host not in _ALLOWED_YT_HOSTS:
            return None
        if host == "youtu.be":
            cand = parsed.path.lstrip("/").split("/")[0]
            return cand if _VIDEO_ID_RE.fullmatch(cand) else None
        qs = parse_qs(parsed.query)
        v_list = qs.get("v") or []
        if v_list and _VIDEO_ID_RE.fullmatch(v_list[0]):
            return v_list[0]
        return None

    def extract_playlist_id(self, url: str) -> str | None:
        parsed = urlparse(url.strip())
        if parsed.scheme not in ("http", "https"):
            return None
        host = (parsed.hostname or "").lower()
        if host not in _ALLOWED_YT_HOSTS:
            return None
        qs = parse_qs(parsed.query)
        list_vals = qs.get("list") or []
        if list_vals and _PLAYLIST_ID_RE.fullmatch(list_vals[0]):
            return list_vals[0]
        return None

    async def search(self, query: str, limit: int = 10, songs_only: bool = False) -> list[Track]:
        def _run(ytm: YTMusic) -> list[Track]:
            tracks: list[Track] = []
            seen: set[str] = set()
            song_results = ytm.search(query, filter="songs", limit=limit) or []
            for item in song_results:
                t = _item_to_track(item, official_song=True)
                if t and t.id not in seen:
                    seen.add(t.id)
                    tracks.append(t)
            if not songs_only and len(tracks) < 5:
                vid_results = ytm.search(query, filter="videos", limit=max(4, limit - len(tracks))) or []
                for item in vid_results:
                    t = _item_to_track(item, official_song=False)
                    if t and t.id not in seen:
                        seen.add(t.id)
                        tracks.append(t)
            return tracks[:limit]

        try:
            return await self._run_in_pool(self._call_with_retry, _run)
        except Exception as exc:
            logger.warning("YTMusic search failed for %r: %s", query, exc)
            return []

    async def get_track(self, video_id: str) -> Track | None:
        try:
            vid = validate_video_id(video_id)
        except ValueError:
            return None

        def _run(ytm: YTMusic) -> Track | None:
            data = ytm.get_song(vid)
            if not data:
                return None
            vd = data.get("videoDetails") or {}
            if not vd.get("videoId") or not _VIDEO_ID_RE.fullmatch(str(vd["videoId"])):
                return None
            thumbs = (vd.get("thumbnail") or {}).get("thumbnails") or []
            author = vd.get("author") or "Unknown Artist"
            is_official = author.endswith(" - Topic") or vd.get("musicVideoType") == "MUSIC_VIDEO_TYPE_ATV"
            clean_author = author.removesuffix(" - Topic").strip()
            try:
                return Track(
                    id=vd["videoId"],
                    source=TrackSource.YTMUSIC,
                    playback_source="ytmusic",
                    playback_id=vd["videoId"],
                    playback_url=f"https://music.youtube.com/watch?v={vd['videoId']}",
                    title=clean_text(vd.get("title"), "Unknown Track"),
                    artist=clean_text(clean_author, "Unknown Artist"),
                    duration_sec=clean_duration(vd.get("lengthSeconds")),
                    artwork_url=clean_url(_best_thumb(thumbs)),
                    source_url=f"https://music.youtube.com/watch?v={vd['videoId']}",
                    exact_match=True,
                    is_official_audio=is_official,
                )
            except ValidationError:
                return None

        try:
            return await self._run_in_pool(self._call_with_retry, _run)
        except Exception as exc:
            logger.warning("YTMusic get_track failed for %s: %s", vid, exc)
            return None

    async def get_recommendations(self, video_id: str, limit: int = 12) -> list[Track]:
        """Fetch cookieless 'Up Next / Radio' vibe recommendations based on a playing track."""
        try:
            vid = validate_video_id(video_id)
        except ValueError:
            return []

        def _run(ytm: YTMusic) -> list[Track]:
            data = ytm.get_watch_playlist(videoId=vid, limit=limit + 5) or {}
            tracks: list[Track] = []
            seen: set[str] = {vid}
            for item in data.get("tracks") or []:
                t = _item_to_track(item, official_song=True)
                if t and t.id not in seen:
                    seen.add(t.id)
                    tracks.append(t)
                    if len(tracks) >= limit:
                        break
            return tracks

        try:
            return await self._run_in_pool(self._call_with_retry, _run)
        except Exception as exc:
            logger.warning("YTMusic recommendations failed for %s: %s", vid, exc)
            return []

    async def get_playlist(self, playlist_id: str, limit: int = 100) -> PlaylistDetail | None:
        try:
            pid = validate_playlist_id(playlist_id)
        except ValueError:
            return None

        def _run(ytm: YTMusic) -> PlaylistDetail | None:
            data = ytm.get_playlist(pid, limit=limit)
            if not data:
                return None
            tracks: list[Track] = []
            for item in data.get("tracks") or []:
                t = _item_to_track(item, official_song=True)
                if t:
                    tracks.append(t)
            author = data.get("author")
            owner = author.get("name") if isinstance(author, dict) else (str(author) if author else None)
            summary = PlaylistSummary(
                id=pid,
                source=TrackSource.YTMUSIC,
                name=clean_text(data.get("title"), "YouTube Music Playlist", 200),
                owner=owner,
                track_count=len(tracks),
                artwork_url=clean_url(_best_thumb(data.get("thumbnails"))),
                url=f"https://music.youtube.com/playlist?list={pid}",
            )
            return PlaylistDetail(playlist=summary, tracks=tracks)

        try:
            return await self._run_in_pool(self._call_with_retry, _run)
        except Exception as exc:
            logger.warning("YTMusic get_playlist failed for %s: %s", pid, exc)
            return None

    def ytdlp_base_opts(self) -> dict[str, Any]:
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "format": "251/bestaudio[ext=webm]/bestaudio/best",
            "extractor_args": {},
        }
        if settings.pot_provider_url:
            opts["extractor_args"]["youtubepot-bgutilhttp"] = {
                "base_url": [settings.pot_provider_url]
            }
        return opts

    async def resolve_stream_url(self, video_id: str) -> tuple[str, dict[str, str]]:
        """Resolve a direct playable audio URL + HTTP headers using yt-dlp (cookieless + PO token)."""
        import yt_dlp

        vid = validate_video_id(video_id)
        url = f"https://music.youtube.com/watch?v={vid}"

        def _run() -> tuple[str, dict[str, str]]:
            opts = self.ytdlp_base_opts()
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
                if not info:
                    raise RuntimeError(f"Could not extract YouTube stream for {vid}")
                stream_url = info.get("url")
                headers = info.get("http_headers") or {}
                if not stream_url or not str(stream_url).startswith(("http://", "https://")):
                    raise RuntimeError(f"No playable audio URL for {vid}")
                return str(stream_url), dict(headers)

        return await asyncio.to_thread(_run)


ytmusic_provider = YouTubeMusicProvider()
