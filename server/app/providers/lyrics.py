from __future__ import annotations

import asyncio
import logging
import re
import time
import xml.etree.ElementTree as ET
from typing import Any

import httpx

from app.models import LyricLine, LyricsResponse, LyricWord

logger = logging.getLogger(__name__)

_UNISON_URL = "https://unison.betterlyrics.org/lyrics"
_LRCLIB_GET_URL = "https://lrclib.net/api/get"
_LRCLIB_SEARCH_URL = "https://lrclib.net/api/search"

_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_LRC_TIME_RE = re.compile(r"\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]")
_CLEAN_SUFFIX_RE = re.compile(
    r"\s*[\(\[](?:official\s*(?:music\s*)?(?:video|audio|lyric\s*video|visualizer)|"
    r"lyrics?|audio|visualizer|hd|hq|4k|explicit|clean)[\)\]]",
    re.IGNORECASE,
)
_FEAT_RE = re.compile(r"\s*[\(\[]?(?:feat\.?|ft\.?|featuring)\s+[^\)\]]+[\)\]]?", re.IGNORECASE)

_CACHE_HIT_TTL_SEC = 60 * 60 * 24  # 24h
_CACHE_MISS_TTL_SEC = 60 * 15  # 15m
_CACHE_MAX_ENTRIES = 500


def _clean_title(title: str) -> str:
    s = _CLEAN_SUFFIX_RE.sub("", title or "")
    s = _FEAT_RE.sub("", s)
    return " ".join(s.split()).strip()


def _clean_artist(artist: str) -> str:
    s = re.sub(r"\s*-\s*Topic$", "", artist or "", flags=re.IGNORECASE)
    # Use primary artist if comma/ampersand separated for fallback search
    s = re.split(r"\s*(?:,|&| x | feat\.? | ft\.? )\s*", s, maxsplit=1, flags=re.IGNORECASE)[0]
    return " ".join(s.split()).strip()


def parse_ttml_time_ms(raw: str | None) -> int | None:
    """Parse TTML clock/offset time expressions like '0:27.440', '1:02:03.5', '27.4s', '27440ms'."""
    if not raw:
        return None
    s = raw.strip()
    if not s:
        return None
    try:
        if s.endswith("ms"):
            return max(0, int(round(float(s[:-2]))))
        if s.endswith("s"):
            return max(0, int(round(float(s[:-1]) * 1000.0)))
        parts = s.split(":")
        if len(parts) == 1:
            return max(0, int(round(float(parts[0]) * 1000.0)))
        if len(parts) == 2:
            mins = int(parts[0])
            secs = float(parts[1])
            return max(0, int(round((mins * 60.0 + secs) * 1000.0)))
        if len(parts) == 3:
            hours = int(parts[0])
            mins = int(parts[1])
            secs = float(parts[2])
            return max(0, int(round((hours * 3600.0 + mins * 60.0 + secs) * 1000.0)))
    except ValueError:
        return None
    return None


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _ttm_role(elem: ET.Element) -> str:
    for k, v in elem.attrib.items():
        if _local_tag(k) == "role":
            return v.strip().lower()
    return ""


def parse_ttml(xml_text: str, duration_sec: float = 0.0) -> LyricsResponse | None:
    """Parse Apple/Better-Lyrics TTML into normalized word- or line-synced LyricLines."""
    try:
        root = ET.fromstring(xml_text.strip())
    except ET.ParseError:
        return None

    body = None
    for child in root:
        if _local_tag(child.tag) == "body":
            body = child
            break
    if body is None:
        return None

    # Sanity-check duration when both are known
    body_dur_ms = parse_ttml_time_ms(body.attrib.get("dur"))
    if duration_sec > 30 and body_dur_ms and abs(body_dur_ms / 1000.0 - duration_sec) > 25:
        return None

    lines: list[LyricLine] = []
    has_word_sync = False

    for elem in body.iter():
        if _local_tag(elem.tag) != "p":
            continue
        p_begin = parse_ttml_time_ms(elem.attrib.get("begin"))
        p_end = parse_ttml_time_ms(elem.attrib.get("end"))

        words: list[LyricWord] = []
        raw_parts: list[str] = []
        if elem.text and elem.text.strip():
            raw_parts.append(elem.text)

        for child in elem:
            if _local_tag(child.tag) != "span":
                continue
            role = _ttm_role(child)
            if role in ("x-roman", "x-translation", "x-bg"):
                continue

            span_text = "".join(child.itertext())
            tail = child.tail or ""
            w_begin = parse_ttml_time_ms(child.attrib.get("begin"))
            w_end = parse_ttml_time_ms(child.attrib.get("end"))

            # Preserve trailing space if there's whitespace after this span
            piece = span_text + (" " if tail and tail[0].isspace() else "")
            if piece.strip():
                raw_parts.append(piece)
                if w_begin is not None:
                    words.append(
                        LyricWord(
                            text=piece,
                            start_ms=w_begin,
                            end_ms=w_end if (w_end is not None and w_end >= w_begin) else w_begin + 250,
                        )
                    )

        full_text = " ".join("".join(raw_parts).split()).strip()
        if not full_text:
            continue

        if words:
            has_word_sync = True
            # Trim trailing whitespace on the final word for tidy rendering
            words[-1] = words[-1].model_copy(update={"text": words[-1].text.rstrip()})
            start_ms = p_begin if p_begin is not None else words[0].start_ms
            end_ms = p_end if p_end is not None else words[-1].end_ms
            lines.append(LyricLine(text=full_text, start_ms=start_ms, end_ms=end_ms, words=words))
        elif p_begin is not None:
            lines.append(LyricLine(text=full_text, start_ms=p_begin, end_ms=p_end))

    if not lines:
        return None

    lines.sort(key=lambda ln: ln.start_ms)
    # Fill any missing end_ms from the next line's start_ms
    for i in range(len(lines)):
        if lines[i].end_ms is None:
            next_start = lines[i + 1].start_ms if i + 1 < len(lines) else lines[i].start_ms + 5000
            lines[i].end_ms = max(lines[i].start_ms + 500, next_start)

    return LyricsResponse(
        found=True,
        instrumental=False,
        sync_type="word" if has_word_sync else "line",
        source="unison",
        lines=lines,
    )


def parse_lrc(lrc_text: str, source: str = "lrclib") -> LyricsResponse | None:
    """Parse standard [mm:ss.xx] LRC lyrics (including multi-timestamp chorus lines)."""
    lines: list[LyricLine] = []
    for raw_line in lrc_text.splitlines():
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        matches = list(_LRC_TIME_RE.finditer(raw_line))
        if not matches:
            continue
        text = _LRC_TIME_RE.sub("", raw_line).strip()
        if not text:
            continue
        for m in matches:
            mins = int(m.group(1))
            secs = int(m.group(2))
            frac = m.group(3) or "0"
            if len(frac) == 1:
                ms = int(frac) * 100
            elif len(frac) == 2:
                ms = int(frac) * 10
            else:
                ms = int(frac[:3])
            start_ms = (mins * 60 + secs) * 1000 + ms
            lines.append(LyricLine(text=text, start_ms=start_ms))

    if not lines:
        return None

    lines.sort(key=lambda ln: ln.start_ms)
    for i in range(len(lines)):
        next_start = lines[i + 1].start_ms if i + 1 < len(lines) else lines[i].start_ms + 5000
        lines[i].end_ms = max(lines[i].start_ms + 500, next_start)

    return LyricsResponse(
        found=True,
        instrumental=False,
        sync_type="line",
        source=source,
        lines=lines,
    )


def parse_plain(plain_text: str, source: str = "lrclib") -> LyricsResponse | None:
    raw_lines = [ln.strip() for ln in plain_text.splitlines() if ln.strip()]
    if not raw_lines:
        return None
    return LyricsResponse(
        found=True,
        instrumental=False,
        sync_type="plain",
        source=source,
        lines=[LyricLine(text=ln, start_ms=0, end_ms=None) for ln in raw_lines],
    )


class LyricsProvider:
    """Fetches and caches synced lyrics from Unison (word/line TTML) and LRCLIB (line LRC/plain)."""

    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None
        self._cache: dict[tuple[str, str, str, int], tuple[float, LyricsResponse]] = {}
        self._inflight: dict[tuple[str, str, str, int], asyncio.Task[LyricsResponse]] = {}

    def _http(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=8.0,
                follow_redirects=True,
                headers={"User-Agent": "multi-jam/1.0 (https://github.com/Kurokodairu/multi-jam)"},
            )
        return self._client

    async def close(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    async def get_lyrics(
        self,
        title: str,
        artist: str = "",
        duration_sec: float = 0.0,
        video_id: str | None = None,
    ) -> LyricsResponse:
        clean_vid = (video_id or "").strip()
        if not _VIDEO_ID_RE.fullmatch(clean_vid):
            clean_vid = ""
        norm_title = " ".join(title.strip().lower().split())
        norm_artist = " ".join(artist.strip().lower().split())
        if not norm_title:
            return LyricsResponse()

        dur_bucket = int(round(max(0.0, duration_sec) / 5.0))
        key = (clean_vid, norm_title, norm_artist, dur_bucket)

        now = time.time()
        cached = self._cache.get(key)
        if cached and cached[0] > now:
            return cached[1]

        existing_task = self._inflight.get(key)
        if existing_task:
            return await existing_task

        task = asyncio.create_task(self._fetch_and_cache(key, title.strip(), artist.strip(), duration_sec, clean_vid))
        self._inflight[key] = task
        try:
            return await task
        finally:
            self._inflight.pop(key, None)

    async def _fetch_and_cache(
        self,
        key: tuple[str, str, str, int],
        title: str,
        artist: str,
        duration_sec: float,
        video_id: str,
    ) -> LyricsResponse:
        result = await self._fetch_uncached(title, artist, duration_sec, video_id)
        ttl = _CACHE_HIT_TTL_SEC if result.found else _CACHE_MISS_TTL_SEC
        if len(self._cache) >= _CACHE_MAX_ENTRIES:
            self._cache.pop(next(iter(self._cache)))
        self._cache[key] = (time.time() + ttl, result)
        return result

    async def _fetch_uncached(
        self,
        title: str,
        artist: str,
        duration_sec: float,
        video_id: str,
    ) -> LyricsResponse:
        # 1. Try Unison first for word/syllable-synced TTML
        unison_res = await self._fetch_unison(title, artist, duration_sec, video_id)
        if unison_res and unison_res.found and unison_res.sync_type in ("word", "line"):
            return unison_res

        # 2. Try LRCLIB (exact match then search) for line-synced LRC / instrumental / plain
        lrc_res = await self._fetch_lrclib(title, artist, duration_sec)
        if lrc_res and lrc_res.found:
            return lrc_res

        if unison_res and unison_res.found:
            return unison_res

        return LyricsResponse()

    async def _fetch_unison(
        self,
        title: str,
        artist: str,
        duration_sec: float,
        video_id: str,
    ) -> LyricsResponse | None:
        params: dict[str, str] = {}
        if video_id:
            params["v"] = video_id
        clean_t = _clean_title(title) or title
        clean_a = _clean_artist(artist) or artist
        if clean_t and clean_a:
            params["song"] = clean_t
            params["artist"] = clean_a
        if not params:
            return None

        try:
            resp = await self._http().get(_UNISON_URL, params=params)
            if resp.status_code != 200:
                return None
            payload = resp.json()
            if not isinstance(payload, dict) or not payload.get("success"):
                return None
            data = payload.get("data")
            if not isinstance(data, dict):
                return None
            raw = data.get("lyrics")
            if not isinstance(raw, str) or not raw.strip():
                return None
            stripped = raw.strip()
            if stripped.startswith("<"):
                return parse_ttml(stripped, duration_sec=duration_sec)
            lrc = parse_lrc(stripped, source="unison")
            if lrc:
                return lrc
            return parse_plain(stripped, source="unison")
        except Exception as exc:
            logger.debug("Unison lyrics lookup failed: %s", exc)
            return None

    async def _fetch_lrclib(
        self,
        title: str,
        artist: str,
        duration_sec: float,
    ) -> LyricsResponse | None:
        clean_t = _clean_title(title) or title
        clean_a = _clean_artist(artist) or artist

        # 2a. Exact /api/get when artist & duration are available
        if clean_t and clean_a:
            params: dict[str, Any] = {"track_name": clean_t, "artist_name": clean_a}
            if duration_sec > 5:
                params["duration"] = int(round(duration_sec))
            try:
                resp = await self._http().get(_LRCLIB_GET_URL, params=params)
                if resp.status_code == 200:
                    parsed = self._parse_lrclib_item(resp.json())
                    if parsed and parsed.found:
                        return parsed
            except Exception as exc:
                logger.debug("LRCLIB /get failed: %s", exc)

        # 2b. Fallback /api/search
        try:
            search_params: dict[str, str] = {"track_name": clean_t}
            if clean_a:
                search_params["artist_name"] = clean_a
            resp = await self._http().get(_LRCLIB_SEARCH_URL, params=search_params)
            if resp.status_code != 200:
                return None
            items = resp.json()
            if not isinstance(items, list) or not items:
                return None

            best_synced: dict[str, Any] | None = None
            best_plain: dict[str, Any] | None = None
            best_synced_diff = 9999.0
            best_plain_diff = 9999.0

            for item in items:
                if not isinstance(item, dict):
                    continue
                item_dur = float(item.get("duration") or 0.0)
                diff = abs(item_dur - duration_sec) if (duration_sec > 15 and item_dur > 0) else 0.0
                if duration_sec > 15 and item_dur > 0 and diff > 15.0:
                    continue
                if item.get("syncedLyrics"):
                    if diff < best_synced_diff:
                        best_synced = item
                        best_synced_diff = diff
                elif item.get("instrumental") or item.get("plainLyrics"):
                    if diff < best_plain_diff:
                        best_plain = item
                        best_plain_diff = diff

            chosen = best_synced or best_plain
            if chosen:
                return self._parse_lrclib_item(chosen)
        except Exception as exc:
            logger.debug("LRCLIB /search failed: %s", exc)
        return None

    @staticmethod
    def _parse_lrclib_item(item: Any) -> LyricsResponse | None:
        if not isinstance(item, dict):
            return None
        if item.get("instrumental"):
            return LyricsResponse(found=True, instrumental=True, sync_type="none", source="lrclib")
        synced = item.get("syncedLyrics")
        if isinstance(synced, str) and synced.strip():
            res = parse_lrc(synced, source="lrclib")
            if res:
                return res
        plain = item.get("plainLyrics")
        if isinstance(plain, str) and plain.strip():
            return parse_plain(plain, source="lrclib")
        return None


lyrics_provider = LyricsProvider()
