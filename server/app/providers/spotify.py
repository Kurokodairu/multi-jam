from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx
from pydantic import ValidationError

from app.config import settings
from app.models import PlaylistDetail, PlaylistSummary, Track, TrackSource, clean_duration, clean_text, clean_url

logger = logging.getLogger(__name__)

_SPOTIFY_TRACK_RE = re.compile(r"(?:open\.spotify\.com/(?:intl-[a-z-]+/)?track/|spotify:track:)([A-Za-z0-9]{22})")
_SPOTIFY_PLAYLIST_RE = re.compile(r"(?:open\.spotify\.com/(?:intl-[a-z-]+/)?playlist/|spotify:playlist:)([A-Za-z0-9]{22})")
_SPOTIFY_USER_RE = re.compile(r"(?:open\.spotify\.com/(?:intl-[a-z-]+/)?user/|spotify:user:)([A-Za-z0-9._-]+)")
_ISRC_RE = re.compile(r'"isrc"\s*:\s*"([A-Z]{2}[A-Z0-9]{3}\d{7})"')
_NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.DOTALL)

_SESSION_TTL_SEC = 60 * 60 * 24 * 14  # 14 days
_PKCE_TTL_SEC = 600  # 10 minutes
_MAX_SESSIONS = 50
_ART_NEG_TTL_SEC = 60.0


def _hash_session_id(session_id: str) -> str:
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()

_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


class SpotifyProvider:
    """Spotify metadata & playlist provider (OAuth PKCE for up to 5 users + zero-login public playlist import)."""

    def __init__(self) -> None:
        self._app_token: str | None = None
        self._app_token_exp: float = 0.0
        self._pkce_states: dict[str, dict[str, Any]] = {}
        self._sessions: dict[str, dict[str, Any]] = {}
        self._loaded_disk = False
        self._http_client: httpx.AsyncClient | None = None
        self._oembed_client: httpx.AsyncClient | None = None
        self._token_lock = asyncio.Lock()
        self._save_lock = threading.Lock()
        self._art_cache: dict[str, str] = {}
        self._art_neg_cache: dict[str, float] = {}
        self._art_inflight: dict[str, asyncio.Task[str | None]] = {}
        self._art_sem = asyncio.Semaphore(8)

    def _http(self) -> httpx.AsyncClient:
        if self._http_client is None or self._http_client.is_closed:
            self._http_client = httpx.AsyncClient(
                timeout=15.0,
                follow_redirects=True,
                headers=_BROWSER_HEADERS,
                limits=httpx.Limits(max_keepalive_connections=16, max_connections=32),
            )
        return self._http_client

    def _oembed_http(self) -> httpx.AsyncClient:
        if self._oembed_client is None or self._oembed_client.is_closed:
            self._oembed_client = httpx.AsyncClient(
                timeout=6.0,
                follow_redirects=True,
                headers=_BROWSER_HEADERS,
                limits=httpx.Limits(max_keepalive_connections=12, max_connections=24),
            )
        return self._oembed_client

    async def close(self) -> None:
        for task in list(self._art_inflight.values()):
            if not task.done():
                task.cancel()
        self._art_inflight.clear()
        if self._http_client and not self._http_client.is_closed:
            await self._http_client.aclose()
            self._http_client = None
        if self._oembed_client and not self._oembed_client.is_closed:
            await self._oembed_client.aclose()
            self._oembed_client = None

    async def get_track_artwork_url(self, track_id: str) -> str | None:
        """Fast singleflight-coalesced cached Spotify oEmbed lookup for track album covers."""
        if not re.fullmatch(r"[A-Za-z0-9]{22}", track_id):
            return None
        cached = self._art_cache.get(track_id)
        if cached:
            return cached
        neg_until = self._art_neg_cache.get(track_id)
        if neg_until and time.monotonic() < neg_until:
            return None
        if neg_until:
            self._art_neg_cache.pop(track_id, None)

        inflight = self._art_inflight.get(track_id)
        if inflight:
            return await asyncio.shield(inflight)

        async def _fetch() -> str | None:
            try:
                async with self._art_sem:
                    cached_inner = self._art_cache.get(track_id)
                    if cached_inner:
                        return cached_inner
                    try:
                        resp = await self._oembed_http().get(
                            "https://open.spotify.com/oembed",
                            params={"url": f"https://open.spotify.com/track/{track_id}"},
                        )
                        if resp.status_code == 200:
                            thumb = clean_url(resp.json().get("thumbnail_url"))
                            if thumb and thumb.startswith("https://"):
                                if len(self._art_cache) >= 2000:
                                    self._art_cache.pop(next(iter(self._art_cache)))
                                self._art_cache[track_id] = thumb
                                return thumb
                        if resp.status_code in (404, 429) or resp.status_code >= 500:
                            self._art_neg_cache[track_id] = time.monotonic() + _ART_NEG_TTL_SEC
                    except Exception:
                        self._art_neg_cache[track_id] = time.monotonic() + _ART_NEG_TTL_SEC
                    if len(self._art_neg_cache) > 1000:
                        self._art_neg_cache.pop(next(iter(self._art_neg_cache)), None)
                    return None
            finally:
                self._art_inflight.pop(track_id, None)

        task = asyncio.create_task(_fetch())
        self._art_inflight[track_id] = task
        return await asyncio.shield(task)

    def _sessions_file(self) -> Path:
        return Path(settings.data_dir) / "spotify_sessions.json"

    def _lookup_session_key(self, session_id: str) -> str | None:
        h = _hash_session_id(session_id)
        if h in self._sessions:
            return h
        # Backwards compatibility for pre-upgrade unhashed entries on disk
        if session_id in self._sessions:
            val = self._sessions.pop(session_id)
            self._sessions[h] = val
            return h
        return None

    def _ensure_loaded(self) -> None:
        if self._loaded_disk:
            return
        self._loaded_disk = True
        p = self._sessions_file()
        if not p.exists():
            return
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            now = time.time()
            if isinstance(data, dict):
                loaded: dict[str, dict[str, Any]] = {}
                for k, v in data.items():
                    if isinstance(v, dict) and float(v.get("created_at", 0)) + _SESSION_TTL_SEC > now:
                        key = k if re.fullmatch(r"[0-9a-f]{64}", k) else _hash_session_id(k)
                        loaded[key] = v
                self._sessions = loaded
        except Exception as exc:
            logger.warning("Failed to load Spotify sessions file: %s", exc)

    def _save_sessions(self) -> None:
        now = time.time()
        self._sessions = {
            k: v
            for k, v in self._sessions.items()
            if float(v.get("created_at", now)) + _SESSION_TTL_SEC > now
        }
        while len(self._sessions) > _MAX_SESSIONS:
            self._sessions.pop(next(iter(self._sessions)), None)
        snapshot = json.dumps(self._sessions)
        p = self._sessions_file()

        def _write() -> None:
            with self._save_lock:
                try:
                    settings.ensure_dirs()
                    tmp = p.with_suffix(".tmp")
                    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        f.write(snapshot)
                    os.replace(tmp, p)
                except Exception as exc:
                    logger.warning("Failed to save Spotify sessions file: %s", exc)

        try:
            loop = asyncio.get_running_loop()
            loop.run_in_executor(None, _write)
        except RuntimeError:
            _write()

    @property
    def oauth_enabled(self) -> bool:
        return bool(settings.spotify_client_id)

    def extract_track_id(self, text: str) -> str | None:
        m = _SPOTIFY_TRACK_RE.search(text.strip())
        return m.group(1) if m else None

    def extract_playlist_id(self, text: str) -> str | None:
        m = _SPOTIFY_PLAYLIST_RE.search(text.strip())
        return m.group(1) if m else None

    def extract_user_id(self, text: str) -> str | None:
        m = _SPOTIFY_USER_RE.search(text.strip())
        return m.group(1) if m else None

    # ---- OAuth PKCE (browser-bound state cookie) ----

    def create_auth_url(self, redirect_uri: str, return_to: str = "/") -> tuple[str, str]:
        if not settings.spotify_client_id:
            raise RuntimeError("SPOTIFY_CLIENT_ID is not configured")
        verifier = secrets.token_urlsafe(64)
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
            .rstrip(b"=")
            .decode("ascii")
        )
        state = secrets.token_urlsafe(24)
        self._pkce_states[state] = {
            "verifier": verifier,
            "redirect_uri": redirect_uri,
            "return_to": return_to,
            "created_at": time.time(),
        }
        cutoff = time.time() - _PKCE_TTL_SEC
        for k in [k for k, v in self._pkce_states.items() if v["created_at"] < cutoff]:
            self._pkce_states.pop(k, None)
        while len(self._pkce_states) > 200:
            self._pkce_states.pop(next(iter(self._pkce_states)), None)

        params = {
            "client_id": settings.spotify_client_id,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "code_challenge_method": "S256",
            "code_challenge": challenge,
            "state": state,
            "scope": "playlist-read-private playlist-read-collaborative user-library-read",
        }
        return f"https://accounts.spotify.com/authorize?{urlencode(params)}", state

    async def exchange_code(
        self, code: str, state: str, state_cookie: str | None
    ) -> tuple[str, dict[str, Any], str]:
        self._ensure_loaded()
        if not state_cookie or not hmac.compare_digest(state, state_cookie):
            raise ValueError("Spotify login state mismatch — please try logging in again")

        entry = self._pkce_states.pop(state, None)
        if not entry or (time.time() - float(entry["created_at"])) > _PKCE_TTL_SEC:
            raise ValueError("Invalid or expired Spotify login state")

        payload = {
            "client_id": settings.spotify_client_id,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": entry["redirect_uri"],
            "code_verifier": entry["verifier"],
        }
        client = self._http()
        try:
            resp = await client.post("https://accounts.spotify.com/api/token", data=payload)
        except httpx.HTTPError as exc:
            raise RuntimeError("Spotify token exchange network error") from exc
        if resp.status_code != 200:
            raise RuntimeError(f"Spotify token exchange failed ({resp.status_code})")
        tok = resp.json()
        access_token = tok["access_token"]
        profile: dict[str, Any] = {}
        try:
            me_resp = await client.get(
                "https://api.spotify.com/v1/me",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if me_resp.status_code == 200:
                profile = me_resp.json()
        except httpx.HTTPError:
            pass

        session_id = secrets.token_urlsafe(24)
        session = {
            "access_token": access_token,
            "refresh_token": tok.get("refresh_token"),
            "expires_at": time.time() + int(tok.get("expires_in", 3600)) - 60,
            "created_at": time.time(),
            "display_name": profile.get("display_name") or profile.get("id") or "Spotify User",
            "spotify_user_id": profile.get("id"),
        }
        self._sessions[_hash_session_id(session_id)] = session
        self._save_sessions()
        return session_id, session, entry["return_to"]

    async def _get_valid_session_token(self, session_id: str) -> str | None:
        self._ensure_loaded()
        skey = self._lookup_session_key(session_id)
        if not skey:
            return None
        session = self._sessions[skey]
        if float(session.get("created_at", 0)) + _SESSION_TTL_SEC <= time.time():
            self._sessions.pop(skey, None)
            self._save_sessions()
            return None
        if time.time() < float(session["expires_at"]):
            return session["access_token"]
        async with self._token_lock:
            skey = self._lookup_session_key(session_id)
            if not skey:
                return None
            session = self._sessions[skey]
            if time.time() < float(session["expires_at"]):
                return session["access_token"]
            refresh_token = session.get("refresh_token")
            if not refresh_token or not settings.spotify_client_id:
                return None
            try:
                resp = await self._http().post(
                    "https://accounts.spotify.com/api/token",
                    data={
                        "client_id": settings.spotify_client_id,
                        "grant_type": "refresh_token",
                        "refresh_token": refresh_token,
                    },
                )
            except httpx.HTTPError as exc:
                logger.warning("Spotify token refresh network error: %s", exc)
                return None
            if resp.status_code != 200:
                return None
            tok = resp.json()
            if skey not in self._sessions:
                return None
            session["access_token"] = tok["access_token"]
            if tok.get("refresh_token"):
                session["refresh_token"] = tok["refresh_token"]
            session["expires_at"] = time.time() + int(tok.get("expires_in", 3600)) - 60
            self._save_sessions()
            return session["access_token"]

    def get_session_profile(self, session_id: str | None) -> dict[str, Any] | None:
        self._ensure_loaded()
        if not session_id:
            return None
        skey = self._lookup_session_key(session_id)
        if not skey:
            return None
        s = self._sessions[skey]
        if float(s.get("created_at", 0)) + _SESSION_TTL_SEC <= time.time():
            self._sessions.pop(skey, None)
            self._save_sessions()
            return None
        return {"display_name": s["display_name"], "spotify_user_id": s.get("spotify_user_id")}

    def logout_session(self, session_id: str | None) -> None:
        self._ensure_loaded()
        if not session_id:
            return
        skey = self._lookup_session_key(session_id)
        if skey and skey in self._sessions:
            self._sessions.pop(skey, None)
            self._save_sessions()

    async def _get_app_token(self) -> str | None:
        if not (settings.spotify_client_id and settings.spotify_client_secret):
            return None
        if self._app_token and time.time() < self._app_token_exp:
            return self._app_token
        async with self._token_lock:
            if self._app_token and time.time() < self._app_token_exp:
                return self._app_token
            auth = base64.b64encode(
                f"{settings.spotify_client_id}:{settings.spotify_client_secret}".encode()
            ).decode()
            try:
                resp = await self._http().post(
                    "https://accounts.spotify.com/api/token",
                    headers={"Authorization": f"Basic {auth}"},
                    data={"grant_type": "client_credentials"},
                )
            except httpx.HTTPError as exc:
                logger.warning("Spotify client_credentials network error: %s", exc)
                return None
            if resp.status_code != 200:
                logger.warning("Spotify client_credentials failed: %s", resp.status_code)
                return None
            data = resp.json()
            self._app_token = data["access_token"]
            self._app_token_exp = time.time() + int(data.get("expires_in", 3600)) - 60
            return self._app_token

    async def _best_token(self, session_id: str | None = None) -> str | None:
        if session_id:
            tok = await self._get_valid_session_token(session_id)
            if tok:
                return tok
        return await self._get_app_token()

    # ---- Authenticated User Playlists & Liked Songs (paginated up to 200) ----

    async def get_my_playlists(self, session_id: str) -> list[PlaylistSummary]:
        token = await self._get_valid_session_token(session_id)
        if not token:
            return []
        skey = self._lookup_session_key(session_id)
        owner_name = (self._sessions.get(skey or "") or {}).get("display_name")
        playlists: list[PlaylistSummary] = [
            PlaylistSummary(
                id="__liked__",
                source=TrackSource.SPOTIFY,
                name="Liked Songs",
                owner=owner_name,
                is_private=True,
                url="https://open.spotify.com/collection/tracks",
            )
        ]
        client = self._http()
        next_url: str | None = "https://api.spotify.com/v1/me/playlists?limit=50"
        while next_url and len(playlists) < 200:
            try:
                resp = await client.get(next_url, headers={"Authorization": f"Bearer {token}"})
            except httpx.HTTPError as exc:
                logger.warning("Spotify get_my_playlists failed: %s", exc)
                break
            if resp.status_code != 200:
                break
            data = resp.json()
            for item in data.get("items") or []:
                if not item or not item.get("id"):
                    continue
                imgs = item.get("images") or []
                tracks_meta = item.get("tracks") or item.get("items") or {}
                playlists.append(
                    PlaylistSummary(
                        id=str(item["id"]),
                        source=TrackSource.SPOTIFY,
                        name=clean_text(item.get("name"), "Untitled Playlist", 200),
                        owner=(item.get("owner") or {}).get("display_name"),
                        track_count=tracks_meta.get("total") if isinstance(tracks_meta, dict) else None,
                        artwork_url=clean_url(imgs[0].get("url")) if imgs else None,
                        url=clean_url((item.get("external_urls") or {}).get("spotify")),
                        is_private=not bool(item.get("public", True)),
                    )
                )
            next_url = data.get("next")
        return playlists

    async def get_liked_songs(self, session_id: str, limit: int = 200) -> PlaylistDetail | None:
        token = await self._get_valid_session_token(session_id)
        if not token:
            return None
        skey = self._lookup_session_key(session_id)
        tracks: list[Track] = []
        total = 0
        client = self._http()
        next_url: str | None = "https://api.spotify.com/v1/me/tracks?limit=50"
        while next_url and len(tracks) < limit:
            try:
                resp = await client.get(next_url, headers={"Authorization": f"Bearer {token}"})
            except httpx.HTTPError as exc:
                logger.warning("Spotify get_liked_songs failed: %s", exc)
                break
            if resp.status_code != 200:
                break
            data = resp.json()
            total = data.get("total", total)
            for entry in data.get("items") or []:
                t = self._api_track_to_model(entry.get("track"))
                if t:
                    tracks.append(t)
            next_url = data.get("next")
        return PlaylistDetail(
            playlist=PlaylistSummary(
                id="__liked__",
                source=TrackSource.SPOTIFY,
                name="Liked Songs",
                owner=(self._sessions.get(skey or "") or {}).get("display_name"),
                track_count=total or len(tracks),
                is_private=True,
            ),
            tracks=tracks,
        )

    # ---- Public & Private Track / Playlist Fetching ----

    def _api_track_to_model(self, raw: dict[str, Any] | None) -> Track | None:
        if not raw or not raw.get("id"):
            return None
        artists = ", ".join(a.get("name", "") for a in (raw.get("artists") or []) if a.get("name"))
        album = raw.get("album") or {}
        imgs = album.get("images") or []
        isrc = (raw.get("external_ids") or {}).get("isrc")
        tid = str(raw["id"]).strip()[:512]
        if not tid:
            return None
        try:
            return Track(
                id=tid,
                source=TrackSource.SPOTIFY,
                title=clean_text(raw.get("name"), "Unknown Track"),
                artist=clean_text(artists, "Unknown Artist"),
                album=clean_text(album.get("name")) or None,
                duration_sec=clean_duration((raw.get("duration_ms") or 0) / 1000.0),
                artwork_url=clean_url(imgs[0].get("url")) if imgs else None,
                source_url=clean_url(f"https://open.spotify.com/track/{tid}"),
                isrc=clean_text(isrc, max_len=32) or None,
                exact_match=False,
            )
        except ValidationError:
            return None

    async def get_track(self, track_id: str, session_id: str | None = None) -> Track | None:
        if not re.fullmatch(r"[A-Za-z0-9]{22}", track_id):
            return None
        token = await self._best_token(session_id)
        if token:
            try:
                resp = await self._http().get(
                    f"https://api.spotify.com/v1/tracks/{track_id}",
                    headers={"Authorization": f"Bearer {token}"},
                )
                if resp.status_code == 200:
                    t = self._api_track_to_model(resp.json())
                    if t:
                        return t
            except httpx.HTTPError as exc:
                logger.debug("Spotify API get_track failed for %s: %s", track_id, exc)

        return await self._scrape_public_track(track_id)

    async def _scrape_public_track(self, track_id: str) -> Track | None:
        embed_url = f"https://open.spotify.com/embed/track/{track_id}"
        track_url = f"https://open.spotify.com/track/{track_id}"
        client = self._http()
        title = None
        artist = None
        duration_sec = 0
        artwork = None
        isrc = None

        try:
            embed_resp = await client.get(embed_url)
        except httpx.HTTPError as exc:
            logger.debug("Spotify embed track fetch failed for %s: %s", track_id, exc)
            embed_resp = None

        if embed_resp is not None and embed_resp.status_code == 200:
            m = _NEXT_DATA_RE.search(embed_resp.text)
            if m:
                try:
                    nd = json.loads(m.group(1))
                    entity = (
                        nd.get("props", {})
                        .get("pageProps", {})
                        .get("state", {})
                        .get("data", {})
                        .get("entity", {})
                    )
                    title = entity.get("name") or entity.get("title")
                    artists_list = entity.get("artists") or []
                    artist = ", ".join(a.get("name", "") for a in artists_list if a.get("name"))
                    duration_sec = clean_duration((entity.get("duration") or 0) / 1000.0)
                    sources = (entity.get("visualIdentity") or {}).get("image") or []
                    if sources:
                        artwork = sources[0].get("url")
                    elif entity.get("coverArt", {}).get("sources"):
                        artwork = entity["coverArt"]["sources"][0].get("url")
                except Exception as exc:
                    logger.debug("Embed parse failed for %s: %s", track_id, exc)
            isrc_m = _ISRC_RE.search(embed_resp.text)
            if isrc_m:
                isrc = isrc_m.group(1)

        if not isrc or not title:
            try:
                page_resp = await client.get(track_url)
                if page_resp.status_code == 200:
                    if not isrc:
                        isrc_m = _ISRC_RE.search(page_resp.text)
                        if isrc_m:
                            isrc = isrc_m.group(1)
                    if not title:
                        og = re.search(r'<meta property="og:title" content="([^"]+)"', page_resp.text)
                        if og:
                            title = og.group(1)
                    if not artwork:
                        og_img = re.search(r'<meta property="og:image" content="([^"]+)"', page_resp.text)
                        if og_img:
                            artwork = og_img.group(1)
            except Exception:
                pass

        if not title:
            return None

        try:
            return Track(
                id=track_id,
                source=TrackSource.SPOTIFY,
                title=clean_text(title, "Unknown Track"),
                artist=clean_text(artist, "Unknown Artist"),
                duration_sec=clean_duration(duration_sec),
                artwork_url=clean_url(artwork),
                source_url=track_url,
                isrc=clean_text(isrc, max_len=32) or None,
                exact_match=False,
            )
        except ValidationError:
            return None

    async def get_playlist(self, playlist_id: str, session_id: str | None = None) -> PlaylistDetail | None:
        if playlist_id == "__liked__" and session_id:
            return await self.get_liked_songs(session_id)
        if not re.fullmatch(r"[A-Za-z0-9]{22}", playlist_id):
            return None

        token = await self._best_token(session_id)
        if token:
            detail = await self._get_playlist_via_api(playlist_id, token)
            if detail and detail.tracks:
                return detail

        return await self._scrape_public_playlist(playlist_id)

    async def _get_playlist_via_api(self, playlist_id: str, token: str, limit: int = 200) -> PlaylistDetail | None:
        client = self._http()
        try:
            meta_resp = await client.get(
                f"https://api.spotify.com/v1/playlists/{playlist_id}",
                params={"fields": "id,name,owner(display_name),images,public,external_urls"},
                headers={"Authorization": f"Bearer {token}"},
            )
        except httpx.HTTPError as exc:
            logger.debug("Spotify API get_playlist meta failed for %s: %s", playlist_id, exc)
            return None
        if meta_resp.status_code != 200:
            return None
        meta = meta_resp.json()

        tracks: list[Track] = []
        for ep in ("items", "tracks"):
            next_url: str | None = f"https://api.spotify.com/v1/playlists/{playlist_id}/{ep}?limit=100"
            while next_url and len(tracks) < limit:
                try:
                    r = await client.get(next_url, headers={"Authorization": f"Bearer {token}"})
                except httpx.HTTPError as exc:
                    logger.debug("Spotify API playlist page failed for %s: %s", playlist_id, exc)
                    break
                if r.status_code != 200:
                    break
                items_data = r.json()
                for entry in items_data.get("items") or []:
                    raw_track = entry.get("track") or entry.get("item")
                    t = self._api_track_to_model(raw_track)
                    if t:
                        tracks.append(t)
                next_url = items_data.get("next")
            if tracks:
                break

        imgs = meta.get("images") or []
        return PlaylistDetail(
            playlist=PlaylistSummary(
                id=playlist_id,
                source=TrackSource.SPOTIFY,
                name=clean_text(meta.get("name"), "Spotify Playlist", 200),
                owner=(meta.get("owner") or {}).get("display_name"),
                track_count=len(tracks),
                artwork_url=clean_url(imgs[0].get("url")) if imgs else None,
                url=f"https://open.spotify.com/playlist/{playlist_id}",
                is_private=not bool(meta.get("public", True)),
            ),
            tracks=tracks,
        )

    async def _scrape_public_playlist(self, playlist_id: str) -> PlaylistDetail | None:
        embed_url = f"https://open.spotify.com/embed/playlist/{playlist_id}"
        try:
            resp = await self._http().get(embed_url)
        except httpx.HTTPError as exc:
            logger.debug("Spotify embed playlist fetch failed for %s: %s", playlist_id, exc)
            return None
        if resp.status_code != 200:
            return None
        m = _NEXT_DATA_RE.search(resp.text)
        if not m:
            return None
        try:
            nd = json.loads(m.group(1))
            entity = (
                nd.get("props", {})
                .get("pageProps", {})
                .get("state", {})
                .get("data", {})
                .get("entity", {})
            )
            track_list = entity.get("trackList") or []
            tracks: list[Track] = []
            for item in track_list:
                uri = item.get("uri") or ""
                tid = self.extract_track_id(uri)
                if not tid:
                    continue
                try:
                    tracks.append(
                        Track(
                            id=tid,
                            source=TrackSource.SPOTIFY,
                            title=clean_text(item.get("title"), "Unknown Track"),
                            artist=clean_text(item.get("subtitle"), "Unknown Artist"),
                            duration_sec=clean_duration((item.get("duration") or 0) / 1000.0),
                            artwork_url=f"/api/spotify/art/{tid}",
                            source_url=f"https://open.spotify.com/track/{tid}",
                            exact_match=False,
                        )
                    )
                except ValidationError:
                    continue
            cover = None
            if (entity.get("visualIdentity") or {}).get("image"):
                imgs = entity["visualIdentity"]["image"]
                cover = imgs[-1].get("url")
            elif entity.get("coverArt", {}).get("sources"):
                cover = entity["coverArt"]["sources"][0].get("url")
            return PlaylistDetail(
                playlist=PlaylistSummary(
                    id=playlist_id,
                    source=TrackSource.SPOTIFY,
                    name=clean_text(entity.get("name") or entity.get("title"), "Spotify Playlist", 200),
                    owner=entity.get("subtitle"),
                    track_count=len(tracks),
                    artwork_url=clean_url(cover),
                    url=f"https://open.spotify.com/playlist/{playlist_id}",
                ),
                tracks=tracks,
            )
        except Exception as exc:
            logger.warning("Failed to parse Spotify embed playlist %s: %s", playlist_id, exc)
            return None


spotify_provider = SpotifyProvider()
