from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any
from urllib.parse import urlparse

import httpx
from pydantic import ValidationError

from app.models import PlaylistDetail, PlaylistSummary, Track, TrackSource, clean_duration, clean_text, clean_url as clean_url_fn

logger = logging.getLogger(__name__)

_SCRIPT_URL_RE = re.compile(r'https://a-v2\.sndcdn\.com/assets/[^"]+\.js')
_CLIENT_ID_RE = re.compile(r'client_id\s*:\s*"([A-Za-z0-9]{20,40})"')
_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
}


def validate_soundcloud_url(raw_url: str) -> str:
    """Strictly validate that a URL is an HTTPS SoundCloud URL (prevents SSRF)."""
    url = raw_url.strip()
    parsed = urlparse(url)
    if parsed.scheme != "https":
        raise ValueError("SoundCloud URL must use https")
    if parsed.username or parsed.password or parsed.port:
        raise ValueError("Invalid SoundCloud URL")
    host = (parsed.hostname or "").lower()
    if host != "soundcloud.com" and not host.endswith(".soundcloud.com"):
        raise ValueError("URL must be a soundcloud.com address")
    if not parsed.path or parsed.path == "/":
        raise ValueError("SoundCloud URL missing path")
    return url


def is_soundcloud_preview_only(info: dict[str, Any]) -> bool:
    """Detect SoundCloud Go+ 30-second snipped previews (supports both yt-dlp & SC v2 API payloads)."""
    policy = str(info.get("policy") or "").upper()
    if policy == "SNIP":
        return True

    # SoundCloud v2 API fields
    media = info.get("media")
    if isinstance(media, dict):
        transcodings = media.get("transcodings") or []
        if transcodings:
            non_snipped = [
                t
                for t in transcodings
                if not t.get("snipped") and "/preview/" not in str(t.get("url") or "")
            ]
            if not non_snipped:
                return True
        dur_ms = float(info.get("duration") or 0)
        full_ms = float(info.get("full_duration") or 0)
        if full_ms > 60000 and 25000 <= dur_ms <= 35000 and dur_ms < full_ms * 0.5:
            return True

    # yt-dlp format fields
    formats = info.get("formats") or []
    url = str(info.get("url") or "")
    duration = float(info.get("duration") or 0)
    if formats:
        non_preview_formats = [
            f
            for f in formats
            if "/preview/" not in str(f.get("url") or "")
            and "preview" not in str(f.get("format_id") or "").lower()
        ]
        if not non_preview_formats:
            return True
    elif "/preview/" in url:
        return True

    if 28.0 <= duration <= 31.0 and any("preview" in str(f.get("format_id") or "").lower() for f in formats):
        return True
    return False


def _v2_track_to_model(item: dict[str, Any]) -> Track | None:
    permalink = item.get("permalink_url")
    if not permalink:
        return None
    try:
        clean_url = validate_soundcloud_url(str(permalink))
    except ValueError:
        return None
    preview_only = is_soundcloud_preview_only(item)
    artwork = item.get("artwork_url") or (item.get("user") or {}).get("avatar_url")
    if isinstance(artwork, str):
        artwork = artwork.replace("-large.", "-t300x300.")
    dur_ms = item.get("full_duration") or item.get("duration") or 0
    try:
        return Track(
            id=clean_text(item.get("id") or clean_url, clean_url, 512),
            source=TrackSource.SOUNDCLOUD,
            playback_source="soundcloud",
            playback_id=clean_url,
            playback_url=clean_url,
            title=clean_text(item.get("title"), "Unknown SoundCloud Track"),
            artist=clean_text((item.get("user") or {}).get("username"), "Unknown Artist"),
            duration_sec=clean_duration(float(dur_ms or 0) / 1000.0),
            artwork_url=clean_url_fn(artwork),
            source_url=clean_url,
            exact_match=True,
            is_preview_only=preview_only,
            match_note="SoundCloud Go+ 30s preview only" if preview_only else None,
        )
    except ValidationError:
        return None


def _entry_to_track(info: dict[str, Any]) -> Track | None:
    webpage_url = info.get("webpage_url") or info.get("url")
    if not webpage_url:
        return None
    try:
        clean_url = validate_soundcloud_url(str(webpage_url))
    except ValueError:
        return None
    track_id = clean_text(info.get("id") or clean_url, clean_url, 512)
    preview_only = is_soundcloud_preview_only(info)
    thumbs = info.get("thumbnails") or []
    artwork = info.get("thumbnail")
    if not artwork and thumbs:
        best = max(thumbs, key=lambda t: (t.get("width") or 0))
        artwork = best.get("url")
    try:
        return Track(
            id=track_id,
            source=TrackSource.SOUNDCLOUD,
            playback_source="soundcloud",
            playback_id=clean_url,
            playback_url=clean_url,
            title=clean_text(info.get("title"), "Unknown SoundCloud Track"),
            artist=clean_text(info.get("uploader") or info.get("artist"), "Unknown Artist"),
            duration_sec=clean_duration(info.get("duration")),
            artwork_url=clean_url_fn(artwork),
            source_url=clean_url,
            exact_match=True,
            is_preview_only=preview_only,
            match_note="SoundCloud Go+ 30s preview only" if preview_only else None,
        )
    except ValidationError:
        return None


class SoundCloudProvider:
    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None
        self._client_id: str | None = None
        self._client_id_fetched_at: float = 0.0
        self._cid_lock = asyncio.Lock()

    def _http(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=8.0,
                follow_redirects=True,
                headers=_BROWSER_HEADERS,
                limits=httpx.Limits(max_keepalive_connections=10, max_connections=20),
            )
        return self._client

    async def warm_up(self) -> None:
        """Pre-discover SoundCloud v2 public client_id at startup so first search is <250ms."""
        try:
            await self._get_client_id()
        except Exception as exc:
            logger.debug("SoundCloud warm-up skipped: %s", exc)

    async def close(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()

    async def _get_client_id(self, force_refresh: bool = False) -> str | None:
        now = time.monotonic()
        if not force_refresh and self._client_id and (now - self._client_id_fetched_at) < 3600 * 6:
            return self._client_id
        async with self._cid_lock:
            now = time.monotonic()
            if not force_refresh and self._client_id and (now - self._client_id_fetched_at) < 3600 * 6:
                return self._client_id
            http = self._http()
            try:
                hp = await http.get("https://soundcloud.com")
                if hp.status_code != 200:
                    return None
                scripts = _SCRIPT_URL_RE.findall(hp.text)
                for s_url in reversed(scripts[-6:]):
                    js = await http.get(s_url)
                    if js.status_code == 200:
                        m = _CLIENT_ID_RE.search(js.text)
                        if m:
                            self._client_id = m.group(1)
                            self._client_id_fetched_at = time.monotonic()
                            logger.info("SoundCloud v2 client_id ready")
                            return self._client_id
            except Exception as exc:
                logger.warning("SoundCloud client_id discovery failed: %s", exc)
            return None

    def is_soundcloud_url(self, text: str) -> bool:
        try:
            validate_soundcloud_url(text)
            return True
        except ValueError:
            return False

    async def search(self, query: str, limit: int = 8) -> list[Track]:
        # Fast path: SoundCloud v2 JSON API (~150-250ms instead of 3000ms yt-dlp crawl!)
        cid = await self._get_client_id()
        if cid:
            try:
                http = self._http()
                resp = await http.get(
                    "https://api-v2.soundcloud.com/search/tracks",
                    params={"q": query, "client_id": cid, "limit": limit},
                )
                if resp.status_code in (401, 403):
                    cid = await self._get_client_id(force_refresh=True)
                    if cid:
                        resp = await http.get(
                            "https://api-v2.soundcloud.com/search/tracks",
                            params={"q": query, "client_id": cid, "limit": limit},
                        )
                if resp.status_code == 200:
                    tracks: list[Track] = []
                    for item in resp.json().get("collection") or []:
                        t = _v2_track_to_model(item)
                        if t:
                            tracks.append(t)
                    return tracks[:limit]
            except Exception as exc:
                logger.debug("SoundCloud v2 search fallback triggered: %s", exc)

        # Fallback: yt-dlp scsearch
        import yt_dlp

        def _run() -> list[Track]:
            opts = {
                "quiet": True,
                "no_warnings": True,
                "extract_flat": False,
                "skip_download": True,
                "ignoreerrors": True,
            }
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(f"scsearch{limit}:{query}", download=False)
            if not info:
                return []
            tracks = []
            for entry in info.get("entries") or []:
                if entry:
                    t = _entry_to_track(entry)
                    if t:
                        tracks.append(t)
            return tracks

        try:
            return await asyncio.to_thread(_run)
        except Exception as exc:
            logger.warning("SoundCloud search failed for %r: %s", query, exc)
            return []

    async def get_track_from_url(self, url: str) -> Track | None:
        try:
            clean_url = validate_soundcloud_url(url)
        except ValueError:
            return None

        # Fast path: SoundCloud v2 /resolve (~150ms)
        cid = await self._get_client_id()
        if cid and not urlparse(clean_url).hostname.startswith("on."):  # type: ignore[union-attr]
            try:
                resp = await self._http().get(
                    "https://api-v2.soundcloud.com/resolve",
                    params={"url": clean_url, "client_id": cid},
                )
                if resp.status_code in (401, 403):
                    cid = await self._get_client_id(force_refresh=True)
                    if cid:
                        resp = await self._http().get(
                            "https://api-v2.soundcloud.com/resolve",
                            params={"url": clean_url, "client_id": cid},
                        )
                if resp.status_code == 200:
                    data = resp.json()
                    if data.get("kind") == "track":
                        t = _v2_track_to_model(data)
                        if t:
                            return t
            except Exception:
                pass

        import yt_dlp

        def _run() -> Track | None:
            opts = {
                "quiet": True,
                "no_warnings": True,
                "noplaylist": True,
                "skip_download": True,
            }
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(clean_url, download=False)
            if not info:
                return None
            if info.get("_type") == "playlist":
                entries = info.get("entries") or []
                info = entries[0] if entries else None
            return _entry_to_track(info) if info else None

        try:
            return await asyncio.to_thread(_run)
        except Exception as exc:
            logger.warning("SoundCloud get_track failed for %s: %s", clean_url, exc)
            return None

    async def get_playlist(self, url: str, limit: int = 50) -> PlaylistDetail | None:
        try:
            clean_url = validate_soundcloud_url(url)
        except ValueError:
            return None

        # Fast path: SoundCloud v2 /resolve returns full playlist + batch-hydrated tracks in ~250ms!
        cid = await self._get_client_id()
        if cid:
            try:
                http = self._http()
                resp = await http.get(
                    "https://api-v2.soundcloud.com/resolve",
                    params={"url": clean_url, "client_id": cid},
                )
                if resp.status_code in (401, 403):
                    cid = await self._get_client_id(force_refresh=True)
                    if cid:
                        resp = await http.get(
                            "https://api-v2.soundcloud.com/resolve",
                            params={"url": clean_url, "client_id": cid},
                        )
                if resp.status_code == 200:
                    data = resp.json()
                    if data.get("kind") == "playlist":
                        raw_tracks = (data.get("tracks") or [])[:limit]
                        missing_ids = [str(t["id"]) for t in raw_tracks if t.get("id") and not t.get("title")]
                        hydrated_by_id: dict[str, dict[str, Any]] = {}
                        if missing_ids:
                            # Batch fetch up to 50 track objects in ONE API call
                            tr_resp = await http.get(
                                "https://api-v2.soundcloud.com/tracks",
                                params={"ids": ",".join(missing_ids[:50]), "client_id": cid},
                            )
                            if tr_resp.status_code == 200:
                                for full_t in tr_resp.json() or []:
                                    if full_t.get("id"):
                                        hydrated_by_id[str(full_t["id"])] = full_t
                        tracks: list[Track] = []
                        for item in raw_tracks:
                            full_item = item if item.get("title") else hydrated_by_id.get(str(item.get("id")), item)
                            t = _v2_track_to_model(full_item)
                            if t:
                                tracks.append(t)
                        artwork = data.get("artwork_url") or (data.get("user") or {}).get("avatar_url")
                        summary = PlaylistSummary(
                            id=str(data.get("id") or clean_url),
                            source=TrackSource.SOUNDCLOUD,
                            name=data.get("title") or "SoundCloud Playlist",
                            owner=(data.get("user") or {}).get("username"),
                            track_count=len(tracks),
                            artwork_url=artwork,
                            url=data.get("permalink_url") or clean_url,
                        )
                        return PlaylistDetail(playlist=summary, tracks=tracks)
            except Exception as exc:
                logger.debug("SoundCloud v2 playlist resolve fallback: %s", exc)

        # Fallback: yt-dlp
        import yt_dlp

        def _fetch_flat() -> dict[str, Any] | None:
            opts = {
                "quiet": True,
                "no_warnings": True,
                "extract_flat": "in_playlist",
                "playlistend": limit,
                "skip_download": True,
                "ignoreerrors": True,
            }
            with yt_dlp.YoutubeDL(opts) as ydl:
                return ydl.extract_info(clean_url, download=False)

        try:
            info = await asyncio.to_thread(_fetch_flat)
        except Exception as exc:
            logger.warning("SoundCloud get_playlist failed for %s: %s", clean_url, exc)
            return None
        if not info:
            return None

        entries = [e for e in (info.get("entries") or []) if e]
        sem = asyncio.Semaphore(4)

        async def _hydrate(entry: dict[str, Any]) -> Track | None:
            entry_url = entry.get("url") or entry.get("webpage_url")
            if not entry_url:
                return None
            try:
                validated = validate_soundcloud_url(str(entry_url))
            except ValueError:
                return None
            dur = float(entry.get("duration") or 0)
            lacks_policy = not entry.get("formats") and not entry.get("policy")
            if not entry.get("title") or dur <= 0 or (lacks_policy and dur <= 32):
                async with sem:
                    full = await self.get_track_from_url(validated)
                    if full:
                        return full
            return _entry_to_track(entry)

        hydrated = await asyncio.gather(*(_hydrate(e) for e in entries[:limit]), return_exceptions=True)
        tracks = [t for t in hydrated if isinstance(t, Track)]

        summary = PlaylistSummary(
            id=str(info.get("id") or clean_url),
            source=TrackSource.SOUNDCLOUD,
            name=info.get("title") or "SoundCloud Playlist",
            owner=info.get("uploader"),
            track_count=len(tracks),
            artwork_url=info.get("thumbnail"),
            url=info.get("webpage_url") or clean_url,
        )
        return PlaylistDetail(playlist=summary, tracks=tracks)

    async def resolve_stream_url(self, track_url: str) -> tuple[str, dict[str, str]]:
        import yt_dlp

        clean_url = validate_soundcloud_url(track_url)

        def _run() -> tuple[str, dict[str, str]]:
            opts = {
                "quiet": True,
                "no_warnings": True,
                "noplaylist": True,
                "format": "bestaudio/best",
            }
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(clean_url, download=False)
                if not info:
                    raise RuntimeError(f"Could not extract SoundCloud stream for {clean_url}")
                if is_soundcloud_preview_only(info):
                    raise RuntimeError("SoundCloud Go+ preview-only track cannot be played in full")
                stream_url = info.get("url")
                headers = info.get("http_headers") or {}
                if not stream_url or not str(stream_url).startswith(("http://", "https://")):
                    raise RuntimeError(f"No playable SoundCloud audio URL for {clean_url}")
                return str(stream_url), dict(headers)

        return await asyncio.to_thread(_run)


soundcloud_provider = SoundCloudProvider()
