from __future__ import annotations

import asyncio
import logging
import re
import time
import unicodedata
from collections import OrderedDict

import httpx

from app.config import settings
from app.models import ResolveResult, Track, TrackSource
from app.providers.soundcloud import soundcloud_provider
from app.providers.spotify import spotify_provider
from app.providers.ytmusic import ytmusic_provider

logger = logging.getLogger(__name__)

# Version qualifiers that indicate a distinct recording/mix
_VERSION_TAGS = (
    "live",
    "remix",
    "acoustic",
    "sped up",
    "slowed",
    "nightcore",
    "karaoke",
    "instrumental",
    "cover",
    "clean",
    "radio edit",
    "extended",
    "vip",
    "mashup",
    "bootleg",
    "8d",
    "reverb",
    "demo",
    "remaster",
    "remastered",
    "taylor's version",
    "taylors version",
    "mono",
    "stereo",
    "mix",
    "edit",
    "version",
    "unplugged",
    "session",
    "deluxe",
    "explicit",
)

_FEAT_PARENS_RE = re.compile(r"\(\s*(?:feat|ft|with)\.?\s+[^)]*\)|\[\s*(?:feat|ft|with)\.?\s+[^\]]*\]", re.IGNORECASE)
_BRACKET_QUAL_RE = re.compile(r"\(([^)]+)\)|\[([^\]]+)\]")
_DASH_QUAL_RE = re.compile(r"\s+-\s+(.+)$")


def _fold_quotes(text: str) -> str:
    return text.replace("\u2019", "'").replace("\u2018", "'")


def _normalize(text: str) -> str:
    """Unicode-safe normalization preserving non-Latin scripts."""
    norm = _fold_quotes(unicodedata.normalize("NFKC", text)).casefold()
    norm = _FEAT_PARENS_RE.sub(" ", norm)
    norm = re.sub(r"\b(?:feat|ft)\.?\b", " ", norm)
    # Keep Unicode word chars (\w) and spaces, strip punctuation
    norm = re.sub(r"[^\w\s]", " ", norm, flags=re.UNICODE)
    norm = norm.replace("_", " ")
    return re.sub(r"\s+", " ", norm).strip()


def _extract_qualifiers(title: str) -> set[str]:
    """Extract both explicit version tags and any non-feat bracket/dash qualifiers."""
    norm_full = _fold_quotes(unicodedata.normalize("NFKC", title)).casefold()
    cleaned = _FEAT_PARENS_RE.sub(" ", norm_full)
    quals: set[str] = set()

    for tag in _VERSION_TAGS:
        if re.search(rf"\b{re.escape(tag)}\b", cleaned):
            quals.add(tag)

    for m in _BRACKET_QUAL_RE.finditer(cleaned):
        inner = _normalize(m.group(1) or m.group(2) or "")
        if inner and inner not in ("official audio", "audio"):
            quals.add(inner)

    dash_m = _DASH_QUAL_RE.search(cleaned)
    if dash_m:
        tail = _normalize(dash_m.group(1))
        if tail and tail not in ("official audio", "audio"):
            quals.add(tail)

    return quals


def _symmetric_overlap(a: str, b: str) -> tuple[float, float]:
    sa = set(_normalize(a).split())
    sb = set(_normalize(b).split())
    if not sa or not sb:
        return 0.0, 0.0
    inter = len(sa & sb)
    return inter / len(sa), inter / len(sb)


def is_strict_match(spotify_track: Track, candidate: Track, via_verified_link: bool = False) -> bool:
    """
    Return True ONLY when candidate is demonstrably the exact same recording:
    - Both durations must be known (> 0) and within ±2s (±3s for verified link)
    - Version qualifiers & bracketed/dash suffixes must match identically
    - Official YT Music Art Track required unless backed by verified cross-link
    - Symmetric title and artist token comparison (Unicode-safe, non-empty)
    """
    if spotify_track.duration_sec <= 0 or candidate.duration_sec <= 0:
        return False

    max_diff = 3 if via_verified_link else 2
    if abs(spotify_track.duration_sec - candidate.duration_sec) > max_diff:
        return False

    if not via_verified_link and not candidate.is_official_audio:
        return False

    # Any unmatched qualifier like "(Taylor's Version)", "(Demo)", "(2021 Mix)", "(Sped Up)" forces confirmation
    if _extract_qualifiers(spotify_track.title) != _extract_qualifiers(candidate.title):
        return False

    src_title_norm = _normalize(spotify_track.title)
    cand_title_norm = _normalize(candidate.title)
    src_artist_norm = _normalize(spotify_track.artist)
    cand_artist_norm = _normalize(candidate.artist)
    if not src_title_norm or not cand_title_norm or not src_artist_norm or not cand_artist_norm:
        return False

    t_fwd, t_rev = _symmetric_overlap(spotify_track.title, candidate.title)
    a_fwd, a_rev = _symmetric_overlap(spotify_track.artist, candidate.artist)
    primary_artist = _normalize(spotify_track.artist.split(",")[0])
    primary_present = bool(primary_artist) and primary_artist in cand_artist_norm

    if via_verified_link:
        return t_fwd >= 0.8 and t_rev >= 0.75 and (a_fwd >= 0.5 or primary_present)

    return t_fwd >= 0.9 and t_rev >= 0.85 and (a_fwd >= 0.75 or (primary_present and a_rev >= 0.5))


_MATCHER_HTTP: httpx.AsyncClient | None = None


def _matcher_http() -> httpx.AsyncClient:
    global _MATCHER_HTTP
    if _MATCHER_HTTP is None or _MATCHER_HTTP.is_closed:
        _MATCHER_HTTP = httpx.AsyncClient(timeout=8.0, follow_redirects=False)
    return _MATCHER_HTTP


async def close_matcher_http() -> None:
    if _MATCHER_HTTP and not _MATCHER_HTTP.is_closed:
        await _MATCHER_HTTP.aclose()


async def lookup_odesli_ytmusic(spotify_url: str) -> str | None:
    """Query Odesli (song.link) when ODESLI_API_KEY is configured."""
    if not settings.odesli_api_key:
        return None
    try:
        resp = await _matcher_http().get(
            "https://api.song.link/v1-alpha.1/links",
            params={"url": spotify_url, "key": settings.odesli_api_key},
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        links = data.get("linksByPlatform") or {}
        entry = links.get("youtubeMusic")
        if entry and entry.get("url"):
            vid = ytmusic_provider.extract_video_id(entry["url"])
            if vid:
                return vid
    except Exception as exc:
        logger.debug("Odesli lookup failed for %s: %s", spotify_url, exc)
    return None


def _attach_spotify_display(spotify_track: Track, matched: Track, note: str) -> Track:
    """Keep Spotify display metadata while playing the verified YT Music / SoundCloud master."""
    return Track(
        id=spotify_track.id,
        source=TrackSource.SPOTIFY,
        playback_source=matched.playback_source,
        playback_id=matched.playback_id,
        playback_url=matched.playback_url,
        title=spotify_track.title,
        artist=spotify_track.artist,
        album=spotify_track.album or matched.album,
        duration_sec=matched.duration_sec or spotify_track.duration_sec,
        artwork_url=spotify_track.artwork_url or matched.artwork_url,
        source_url=spotify_track.source_url,
        isrc=spotify_track.isrc,
        exact_match=True,
        match_note=note,
        is_official_audio=matched.is_official_audio,
    )


# Verified matches only (never "unavailable"/"needs_confirm", which may come from a network blip).
# Keyed on the full input because track metadata can be client-supplied: a forged title or
# duration must never change what other guests get for the same Spotify ID.
_MATCH_CACHE: OrderedDict[str, tuple[float, ResolveResult]] = OrderedDict()
_MATCH_CACHE_TTL = 6 * 3600.0
_MATCH_CACHE_MAX = 1000


async def resolve_spotify_track_strict(
    spotify_track: Track,
    session_id: str | None = None,
    already_enriched: bool = False,
) -> ResolveResult:
    """Cached wrapper around `_resolve_spotify_track_uncached`."""
    key = spotify_track.model_dump_json()
    hit = _MATCH_CACHE.get(key)
    if hit and time.monotonic() - hit[0] < _MATCH_CACHE_TTL:
        _MATCH_CACHE.move_to_end(key)
        return hit[1].model_copy(deep=True)

    result = await _resolve_spotify_track_uncached(spotify_track, session_id, already_enriched)
    if result.status == "matched":
        _MATCH_CACHE[key] = (time.monotonic(), result.model_copy(deep=True))
        _MATCH_CACHE.move_to_end(key)
        while len(_MATCH_CACHE) > _MATCH_CACHE_MAX:
            _MATCH_CACHE.popitem(last=False)
    return result


async def _resolve_spotify_track_uncached(
    spotify_track: Track,
    session_id: str | None = None,
    already_enriched: bool = False,
) -> ResolveResult:
    """
    Strictly resolve a Spotify track to a verified playable YT Music Art Track.
    NEVER silently guesses: if strict verification fails, returns `needs_confirm` with candidates.
    """
    if not already_enriched and (not spotify_track.isrc or spotify_track.duration_sec == 0):
        enriched = await spotify_provider.get_track(spotify_track.id, session_id=session_id)
        if enriched:
            spotify_track = enriched

    if re.fullmatch(r"[A-Za-z0-9]{22}", spotify_track.id):
        spotify_url = f"https://open.spotify.com/track/{spotify_track.id}"
    else:
        spotify_url = spotify_track.source_url or f"https://open.spotify.com/track/{spotify_track.id}"

    # Start every lookup at once, but evaluate them in strict priority order below
    query = f"{spotify_track.artist} {spotify_track.title}".strip()
    odesli_task = asyncio.create_task(lookup_odesli_ytmusic(spotify_url))
    isrc_task = (
        asyncio.create_task(ytmusic_provider.search(f'"{spotify_track.isrc}"', limit=3, songs_only=True))
        if spotify_track.isrc
        else None
    )
    query_task = asyncio.create_task(ytmusic_provider.search(query, limit=5, songs_only=False))
    try:
        return await _pick_match(spotify_track, query, odesli_task, isrc_task, query_task)
    finally:
        for task in (odesli_task, isrc_task, query_task):
            if task is not None and not task.done():
                task.cancel()


async def _pick_match(
    spotify_track: Track,
    query: str,
    odesli_task: asyncio.Task[str | None],
    isrc_task: asyncio.Task[list[Track]] | None,
    query_task: asyncio.Task[list[Track]],
) -> ResolveResult:
    # 1. Optional Odesli exact YouTube Music link
    odesli_vid = await odesli_task
    if odesli_vid:
        cand = await ytmusic_provider.get_track(odesli_vid)
        if cand and is_strict_match(spotify_track, cand, via_verified_link=True):
            return ResolveResult(
                status="matched",
                track=_attach_spotify_display(spotify_track, cand, "Verified match (Official Audio via song.link)"),
            )

    # 2. ISRC search on YouTube Music official Songs (still strictly verified — YT doesn't expose ISRC in results)
    if isrc_task is not None:
        for cand in await isrc_task:
            if is_strict_match(spotify_track, cand, via_verified_link=False):
                return ResolveResult(
                    status="matched",
                    track=_attach_spotify_display(spotify_track, cand, "Verified Art Track match (ISRC query + ±2s)"),
                )

    # 3. Search YouTube Music for strict Art Track match + confirmation candidates
    yt_candidates = await query_task

    for cand in yt_candidates:
        if is_strict_match(spotify_track, cand, via_verified_link=False):
            return ResolveResult(
                status="matched",
                track=_attach_spotify_display(spotify_track, cand, "Verified Art Track match (±2s)"),
            )

    # Never guess — return candidates (YT Music + playable SoundCloud) for 1-tap guest confirmation
    sc_candidates = await soundcloud_provider.search(query, limit=3)
    playable_sc = [c for c in sc_candidates if not c.is_preview_only]
    combined: list[Track] = []
    seen: set[str] = set()
    for c in list(yt_candidates[:4]) + playable_sc[:2]:
        key = f"{c.source}:{c.id}"
        if key not in seen:
            seen.add(key)
            combined.append(c)

    if not combined:
        return ResolveResult(
            status="unavailable",
            track=spotify_track,
            reason="Could not find an exact playable version on YouTube Music or SoundCloud.",
        )

    return ResolveResult(
        status="needs_confirm",
        track=spotify_track,
        candidates=combined,
        reason="No 100% verified Art Track match — please confirm the right version before queueing.",
    )


async def resolve_any_input(url_or_query: str, session_id: str | None = None) -> ResolveResult:
    """Resolve a pasted Spotify, YouTube Music, or SoundCloud track link."""
    text = url_or_query.strip()

    sp_id = spotify_provider.extract_track_id(text)
    if sp_id:
        sp_track = await spotify_provider.get_track(sp_id, session_id=session_id)
        if not sp_track:
            return ResolveResult(status="unavailable", reason="Could not load Spotify track metadata.")
        return await resolve_spotify_track_strict(sp_track, session_id=session_id, already_enriched=True)

    yt_id = ytmusic_provider.extract_video_id(text)
    if yt_id:
        yt_track = await ytmusic_provider.get_track(yt_id)
        if not yt_track:
            return ResolveResult(status="unavailable", reason="Could not load YouTube Music track.")
        return ResolveResult(status="matched", track=yt_track)

    if soundcloud_provider.is_soundcloud_url(text):
        sc_track = await soundcloud_provider.get_track_from_url(text)
        if not sc_track:
            return ResolveResult(status="unavailable", reason="Could not load SoundCloud track.")
        if sc_track.is_preview_only:
            return ResolveResult(
                status="unavailable",
                track=sc_track,
                reason="This SoundCloud track is Go+ preview-only (30 seconds) and cannot be played in full.",
            )
        return ResolveResult(status="matched", track=sc_track)

    return ResolveResult(status="unavailable", reason="Unrecognized track URL.")
