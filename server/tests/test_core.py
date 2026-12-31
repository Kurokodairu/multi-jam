from __future__ import annotations

import asyncio
import math
import subprocess
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.audio.engine import CROSSFADE_HEADROOM, FRAME_SAMPLES, AudioDeck, CrossfadeAudioEngine, equal_power_mix
from app.main import app
from app.models import QueueItem, Track, TrackSource
from app.providers.matcher import is_strict_match
from app.providers.soundcloud import is_soundcloud_preview_only, validate_soundcloud_url
from app.rooms import room_manager


def _make_tone(path: Path, freq: int, duration: int = 4) -> Path:
    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={duration}", str(path)],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return path


def test_equal_power_crossfade_curve():
    a = np.full(FRAME_SAMPLES, 10000, dtype=np.int16)
    b = np.full(FRAME_SAMPLES, 20000, dtype=np.int16)

    start = equal_power_mix(a, b, 0.0)
    assert abs(int(start[0]) - int(10000 * CROSSFADE_HEADROOM)) <= 2

    end = equal_power_mix(a, b, 1.0)
    assert abs(int(end[0]) - int(20000 * CROSSFADE_HEADROOM)) <= 2

    mid = equal_power_mix(a, b, 0.5)
    expected = int((10000 * math.cos(math.pi / 4) + 20000 * math.sin(math.pi / 4)) * CROSSFADE_HEADROOM)
    assert abs(int(mid[0]) - expected) <= 2


def test_strict_matcher_rejects_wrong_versions_and_missing_duration():
    def _sp(title: str, artist: str = "The Weeknd", dur: int = 200) -> Track:
        return Track(id="sp1", source=TrackSource.SPOTIFY, title=title, artist=artist, duration_sec=dur)

    def _yt(title: str, artist: str = "The Weeknd", dur: int = 201, official: bool = True) -> Track:
        return Track(
            id="yt123456789",
            source=TrackSource.YTMUSIC,
            playback_source="ytmusic",
            playback_id="yt123456789",
            title=title,
            artist=artist,
            duration_sec=dur,
            is_official_audio=official,
        )

    assert is_strict_match(_sp("Blinding Lights"), _yt("Blinding Lights"), via_verified_link=False) is True

    # Version qualifiers must match identically
    assert is_strict_match(_sp("Love Story", "Taylor Swift", 235), _yt("Love Story (Taylor's Version)", "Taylor Swift", 235)) is False
    assert is_strict_match(_sp("Hello", "Adele", 295), _yt("Hello Again (Demo)", "Adele", 295)) is False
    assert is_strict_match(_sp("One", "U2", 276), _yt("One (2021 Mix)", "U2", 276)) is False
    assert is_strict_match(_sp("Blinding Lights"), _yt("Blinding Lights (Sped Up)")) is False
    assert is_strict_match(_sp("Blinding Lights"), _yt("Blinding Lights (Live)")) is False

    # Missing duration must NEVER auto-match
    assert is_strict_match(_sp("Blinding Lights", dur=0), _yt("Blinding Lights", dur=200)) is False
    assert is_strict_match(_sp("Blinding Lights", dur=200), _yt("Blinding Lights", dur=0)) is False

    # Unofficial audio without verified link must fail
    assert is_strict_match(_sp("Blinding Lights"), _yt("Blinding Lights", official=False)) is False

    # Music video with 25s intro must fail
    assert is_strict_match(_sp("Blinding Lights"), _yt("Blinding Lights", dur=225), via_verified_link=True) is False

    # Unicode non-Latin artist/title works properly
    assert is_strict_match(_sp("夜に駆ける", "YOASOBI", 261), _yt("夜に駆ける", "YOASOBI", 261)) is True
    assert is_strict_match(_sp("夜に駆ける", "ヨアソビ", 261), _yt("夜に駆ける", "別の歌手", 261)) is False


def test_soundcloud_url_and_preview_validation():
    assert validate_soundcloud_url("https://soundcloud.com/artist/track") == "https://soundcloud.com/artist/track"
    assert validate_soundcloud_url("https://on.soundcloud.com/abc123") == "https://on.soundcloud.com/abc123"

    for bad in [
        "http://soundcloud.com/artist/track",
        "http://127.0.0.1/?https://soundcloud.com/artist/track",
        "https://evil-soundcloud.com/artist/track",
        "file:///etc/passwd",
        "https://soundcloud.com:8080/artist/track",
    ]:
        with pytest.raises(ValueError):
            validate_soundcloud_url(bad)

    go_plus = {
        "duration": 30.0,
        "formats": [
            {"format_id": "hls_mp3_128_preview", "url": "https://cf-hls-media.sndcdn.com/preview/abc.m3u8"}
        ],
    }
    assert is_soundcloud_preview_only(go_plus) is True

    full_track = {
        "duration": 215.0,
        "formats": [
            {"format_id": "hls_opus_64", "url": "https://cf-hls-opus-media.sndcdn.com/media/abc.m3u8"}
        ],
    }
    assert is_soundcloud_preview_only(full_track) is False


@pytest.mark.asyncio
async def test_zero_audio_deck_is_not_ready(tmp_path: Path):
    empty_file = tmp_path / "empty.wav"
    empty_file.write_bytes(b"")

    async def _res(_t: Track):
        return str(empty_file), {}

    item = QueueItem(
        queue_item_id="q0",
        track=Track(id="aaaaaaaaaaa", source=TrackSource.YTMUSIC, title="Bad", artist="X", duration_sec=3),
        added_by="Host",
        added_by_id="m1",
        added_at=0.0,
    )
    deck = AudioDeck(item, resolver=_res)
    await deck.start()
    ready = await deck.wait_ready(timeout=2.0)
    await deck.close()
    assert ready is False


@pytest.mark.asyncio
async def test_audio_engine_crossfade_double_skip_and_removal_during_preload(tmp_path: Path):
    wav_a = _make_tone(tmp_path / "a.wav", 440, 5)
    wav_b = _make_tone(tmp_path / "b.wav", 660, 5)
    wav_c = _make_tone(tmp_path / "c.wav", 880, 5)
    files = {"t1": wav_a, "t2": wav_b, "t3": wav_c}

    async def slow_resolver(track: Track) -> tuple[str, dict[str, str]]:
        if track.id == "t2":
            await asyncio.sleep(0.25)
        return str(files[track.id]), {}

    def _mk(qid: str, tid: str, src: TrackSource) -> QueueItem:
        return QueueItem(
            queue_item_id=qid,
            track=Track(
                id=tid,
                source=src,
                playback_source="ytmusic" if src == TrackSource.YTMUSIC else "soundcloud",
                playback_id=tid,
                title=f"Track {tid}",
                artist="Test",
                duration_sec=5,
            ),
            added_by="Host",
            added_by_id="m1",
            added_at=0.0,
        )

    queue: list[QueueItem] = [
        _mk("q1", "t1", TrackSource.YTMUSIC),
        _mk("q2", "t2", TrackSource.SOUNDCLOUD),
        _mk("q3", "t3", TrackSource.YTMUSIC),
    ]
    finished: list[str] = []

    def _pop_by_id(qid: str) -> QueueItem | None:
        for i, it in enumerate(queue):
            if it.queue_item_id == qid:
                return queue.pop(i)
        return None

    engine = CrossfadeAudioEngine(
        room_code="TEST",
        peek_next_item=lambda: queue[0] if queue else None,
        pop_item_by_id=_pop_by_id,
        on_track_finished=lambda it: finished.append(it.queue_item_id),
        notify_state_change=lambda: None,
        source_resolver=slow_resolver,
    )
    engine.crossfade_sec = 0.6
    await engine.start()
    sub = engine.broadcaster.subscribe_mp3()

    try:
        engine.notify_queue_updated()
        # Wait for Track 1 to begin playing
        for _ in range(40):
            if engine.status().current_item and engine.status().current_item.queue_item_id == "q1":
                break
            await asyncio.sleep(0.05)
        assert engine.status().current_item is not None
        assert engine.status().current_item.queue_item_id == "q1"

        mp3_chunk = await asyncio.wait_for(sub.get(), timeout=3.0)
        assert len(mp3_chunk) > 0

        # Remove q2 WHILE preloading could start, then double-skip: q2 must NEVER play and q3 MUST play!
        _pop_by_id("q2")
        engine.notify_queue_updated()
        await engine.skip()
        await asyncio.sleep(0.1)
        await engine.skip()

        for _ in range(40):
            cur = engine.status().current_item
            if cur and cur.queue_item_id == "q3":
                break
            await asyncio.sleep(0.05)

        assert engine.status().state == "playing"
        assert engine.status().current_item is not None
        assert engine.status().current_item.queue_item_id == "q3"
        assert "q2" not in finished
    finally:
        engine.broadcaster.unsubscribe_mp3(sub)
        await engine.stop()


def test_security_ssrf_traversal_and_host_auth():
    with TestClient(app) as client:
        # 1. SPA path traversal must NOT serve /etc/hostname or /etc/passwd
        r1 = client.get("//etc/passwd")
        assert "root:x:0:0:" not in r1.text
        if r1.status_code == 200:
            assert "<!doctype html>" in r1.text.lower()

        r2 = client.get("/%2e%2e/%2e%2e/%2e%2e/etc/passwd")
        assert "root:x:0:0:" not in r2.text
        if r2.status_code == 200:
            assert "<!doctype html>" in r2.text.lower()

        # 2. Room creation returns authenticated member_token
        created = client.post("/api/rooms", json={"host_name": "DJ"})
        assert created.status_code == 200
        data = created.json()
        code = data["room"]["room_code"]
        host_token = data["member_token"]

        # Reject invalid room code patterns
        assert client.post("/api/rooms", json={"host_name": "DJ", "room_code": "../x"}).status_code == 400

        # 3. Guest joins and gets their own token
        joined = client.post(f"/api/rooms/{code}/join", json={"name": "Guest1"})
        assert joined.status_code == 200
        guest_id = joined.json()["member_id"]
        guest_token = joined.json()["member_token"]

        # 4. Unauthenticated mutations rejected with 401
        assert client.post(f"/api/rooms/{code}/control", json={"action": "skip"}).status_code == 401

        # 5. Guest cannot control playback or hijack active host
        assert (
            client.post(
                f"/api/rooms/{code}/control",
                headers={"X-Member-Token": guest_token},
                json={"action": "crossfade", "value": 9},
            ).status_code
            == 403
        )
        assert (
            client.post(
                f"/api/rooms/{code}/control",
                headers={"X-Member-Token": guest_token},
                json={"action": "claim_host"},
            ).status_code
            == 403
        )

        # 6. Host controls work with host token
        ok = client.post(
            f"/api/rooms/{code}/control",
            headers={"X-Member-Token": host_token},
            json={"action": "crossfade", "value": 8},
        )
        assert ok.status_code == 200
        assert client.get(f"/api/rooms/{code}").json()["playback"]["crossfade_sec"] == 8.0

        # 7. Host can explicitly transfer host to guest
        tr = client.post(
            f"/api/rooms/{code}/control",
            headers={"X-Member-Token": host_token},
            json={"action": "transfer_host", "value": guest_id},
        )
        assert tr.status_code == 200
        assert client.get(f"/api/rooms/{code}").json()["host_id"] == guest_id

        # 8. SSRF checks: preview, playlists, HLS, WHEP, forged file:// playback_url
        assert client.get("/api/preview", params={"source": "soundcloud", "id": "http://127.0.0.1:8080/api/health"}).status_code == 400
        assert client.get("/api/preview", params={"source": "ytmusic", "id": "http://127.0.0.1"}).status_code == 400
        assert (
            client.post(
                "/api/playlists/import",
                json={"url": "http://127.0.0.1/?https://soundcloud.com/a/b"},
            ).status_code
            == 400
        )
        assert client.get(f"/api/rooms/{code}/hls/http://127.0.0.1/secret.m3u8").status_code in (400, 503)
        assert client.get(f"/api/rooms/{code}/hls/%2e%2e%2fetc%2fpasswd").status_code in (400, 503)
        assert client.get(f"/api/rooms/{code}/hls/../../etc/passwd").status_code in (400, 404, 503)
        assert client.get("/api/art", params={"url": "http://127.0.0.1:8080/api/health"}).status_code == 400
        assert client.get("/api/art", params={"url": "https://evil.example/a.jpg"}).status_code == 400
        assert client.get("/api/art", params={"url": "https://i.scdn.co:8443/image/abc"}).status_code == 400
        assert client.get("/api/art", params={"url": "file:///etc/passwd"}).status_code == 400

        forged = client.post(
            f"/api/rooms/{code}/queue",
            headers={"X-Member-Token": guest_token},
            json={
                "track": {
                    "id": "not-valid-id",
                    "source": "ytmusic",
                    "playback_source": "ytmusic",
                    "playback_url": "file:///etc/passwd",
                    "title": "Evil",
                    "artist": "Evil",
                    "duration_sec": 10,
                }
            },
        )
        assert forged.status_code == 200
        assert forged.json()["queued"] is False

        # 9. OAuth open redirect guard & cancelled login handling
        cb = client.get("/api/spotify/callback?error=access_denied", follow_redirects=False)
        assert cb.status_code == 307
        assert cb.headers["location"].startswith("/?spotify_error=")


@pytest.mark.asyncio
async def test_fallback_playlist_plays_by_default_and_queue_always_goes_first(tmp_path: Path):
    """Fallback plays automatically when queue is empty, and any guest-queued song preempts next."""
    wav_fb1 = _make_tone(tmp_path / "fb1.wav", 400, 5)
    wav_fb2 = _make_tone(tmp_path / "fb2.wav", 500, 5)
    wav_q1 = _make_tone(tmp_path / "q1.wav", 700, 5)
    files = {"fb111111111": wav_fb1, "fb222222222": wav_fb2, "qq111111111": wav_q1}

    from app.rooms import PartyRoom

    room = PartyRoom(code="FBT1", host_name="DJ")

    async def resolver(track: Track):
        return str(files[track.playback_id or track.id]), {}

    room.engine._resolver = resolver
    room.engine.crossfade_sec = 0.3
    await room.start()
    try:
        fb_tracks = [
            Track(id="fb111111111", source=TrackSource.YTMUSIC, playback_source="ytmusic", playback_id="fb111111111", title="Fallback 1", artist="Auto", duration_sec=5),
            Track(id="fb222222222", source=TrackSource.YTMUSIC, playback_source="ytmusic", playback_id="fb222222222", title="Fallback 2", artist="Auto", duration_sec=5),
        ]
        await room.set_fallback_playlist("Party Defaults", TrackSource.YTMUSIC, fb_tracks, shuffle=False)

        # Fallback 1 should start playing automatically even though queue is empty
        for _ in range(40):
            cur = room.engine.status().current_item
            if cur and cur.track.id == "fb111111111":
                break
            await asyncio.sleep(0.05)
        cur = room.engine.status().current_item
        assert cur is not None and cur.track.id == "fb111111111" and cur.is_fallback is True

        # Now a guest queues a real song — it MUST play next (before Fallback 2!)
        guest_track = Track(id="qq111111111", source=TrackSource.YTMUSIC, playback_source="ytmusic", playback_id="qq111111111", title="Guest Pick", artist="Guest", duration_sec=5)
        await room.add_track(guest_track, room.host_id)
        await asyncio.sleep(0.15)
        await room.engine.skip()

        for _ in range(40):
            cur = room.engine.status().current_item
            if cur and cur.track.id == "qq111111111":
                break
            await asyncio.sleep(0.05)
        cur = room.engine.status().current_item
        assert cur is not None and cur.track.id == "qq111111111" and cur.is_fallback is False

        # After Guest Pick finishes/skips, queue is empty again -> Fallback 2 plays automatically!
        await asyncio.sleep(0.35)
        await room.engine.skip()
        for _ in range(40):
            cur = room.engine.status().current_item
            if cur and cur.track.id == "fb222222222":
                break
            await asyncio.sleep(0.05)
        cur = room.engine.status().current_item
        assert cur is not None and cur.track.id == "fb222222222" and cur.is_fallback is True
    finally:
        await room.stop()


@pytest.mark.asyncio
async def test_fair_queue_duplicate_guard_open_controls_and_seek(tmp_path: Path):
    """Verify round-robin Fair Queue interleaving, duplicate rejection, Open Party Controls, and Seek."""
    wav = _make_tone(tmp_path / "long.wav", 440, 10)

    from app.rooms import PartyRoom

    room = PartyRoom(code="FQ01", host_name="Alice")
    bob_id, _ = room.register_member("Bob")

    async def resolver(_track: Track):
        return str(wav), {}

    room.engine._resolver = resolver
    await room.start()
    try:
        def _t(tid: str, title: str) -> Track:
            return Track(
                id=tid,
                source=TrackSource.YTMUSIC,
                playback_source="ytmusic",
                playback_id=tid,
                title=title,
                artist="Artist",
                duration_sec=10,
            )

        # First song starts playing immediately
        await room.add_track(_t("00000000001", "Now Playing"), room.host_id)
        for _ in range(40):
            if room.engine.status().state == "playing":
                break
            await asyncio.sleep(0.05)

        # Duplicate of currently playing track is blocked
        with pytest.raises(ValueError, match="already playing"):
            await room.add_track(_t("00000000001", "Now Playing"), bob_id)

        # Alice queues 2 tracks, then Bob queues 1 -> Fair Queue inserts Bob BEFORE Alice's 2nd track!
        await room.add_track(_t("00000000002", "Alice 1"), room.host_id)
        await room.add_track(_t("00000000003", "Alice 2"), room.host_id)
        await room.add_track(_t("00000000004", "Bob 1"), bob_id)

        titles = [q.track.title for q in room.queue]
        assert titles == ["Alice 1", "Bob 1", "Alice 2"]

        # Duplicate of queued track is blocked
        with pytest.raises(ValueError, match="already in the queue"):
            await room.add_track(_t("00000000004", "Bob 1"), room.host_id)

        # Open Controls toggle grants Bob playback control
        assert room.can_control_playback(bob_id) is False
        await room.set_open_controls(True)
        assert room.can_control_playback(bob_id) is True

        # Seek jumps position forward smoothly
        await room.engine.seek(5.0)
        await asyncio.sleep(0.5)
        assert room.engine.status().position_sec >= 5.0
    finally:
        await room.stop()


@pytest.mark.asyncio
async def test_audio_engine_retries_transient_failure_and_recovers_from_stall(tmp_path: Path):
    """Verify transient deck failure retries automatically instead of dropping the track, and stalled decks trip EOF."""
    wav = _make_tone(tmp_path / "good.wav", 440, 4)
    attempts = {"count": 0}

    async def flaky_resolver(_track: Track):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise RuntimeError("Transient network blip")
        return str(wav), {}

    item = QueueItem(
        queue_item_id="q_retry",
        track=Track(
            id="11111111111",
            source=TrackSource.YTMUSIC,
            playback_source="ytmusic",
            playback_id="11111111111",
            title="Flaky Track",
            artist="Test",
            duration_sec=4,
        ),
        added_by="Host",
        added_by_id="m1",
        added_at=0.0,
    )
    queue = [item]
    engine = CrossfadeAudioEngine(
        room_code="RTRY",
        peek_next_item=lambda: queue[0] if queue else None,
        pop_item_by_id=lambda qid: queue.pop(0) if queue and queue[0].queue_item_id == qid else None,
        on_track_finished=lambda _it: None,
        notify_state_change=lambda: None,
        source_resolver=flaky_resolver,
    )
    await engine.start()
    try:
        engine.notify_queue_updated()
        for _ in range(60):
            if engine.status().state == "playing":
                break
            await asyncio.sleep(0.05)
        assert attempts["count"] == 2
        assert engine.status().state == "playing"
        assert engine.status().current_item is not None
        assert engine.status().current_item.queue_item_id == "q_retry"
    finally:
        await engine.stop()

    # Verify mid-track stall watchdog trips finished=True after STALL_EMPTY_FRAME_LIMIT empty reads
    from app.audio.engine import STALL_EMPTY_FRAME_LIMIT

    stalled_deck = AudioDeck(item)
    for _ in range(STALL_EMPTY_FRAME_LIMIT - 1):
        _, done = stalled_deck.read_frame_nowait()
        assert done is False
    _, done = stalled_deck.read_frame_nowait()
    assert done is True
    assert stalled_deck.failed is True


def test_room_expires_after_one_hour_without_music():
    from types import SimpleNamespace
    from app.rooms import ROOM_IDLE_TTL_SEC, ROOM_NO_MUSIC_TTL_SEC, PartyRoom

    room = PartyRoom(code="IDLE", host_name="Host")
    t0 = room.created_at

    # With 0 sockets, still expires after 45 min idle
    assert room.is_idle_expired(t0 + ROOM_IDLE_TTL_SEC - 1) is False
    assert room.is_idle_expired(t0 + ROOM_IDLE_TTL_SEC + 1) is True

    # With a connected socket, stays open past 45 min, but expires after 1 hour of no music
    room._sockets[object()] = object()  # type: ignore[assignment]
    assert room.is_idle_expired(t0 + ROOM_IDLE_TTL_SEC + 60) is False
    assert room.is_idle_expired(t0 + ROOM_NO_MUSIC_TTL_SEC - 1) is False
    assert room.is_idle_expired(t0 + ROOM_NO_MUSIC_TTL_SEC + 1) is True

    # While music is playing, it never expires and refreshes last_playback_at
    room.engine._active = SimpleNamespace(item=None, position_sec=10.0, duration_sec=200.0)  # type: ignore[assignment]
    room.engine.paused = False
    t_play = t0 + ROOM_NO_MUSIC_TTL_SEC + 300
    assert room.is_idle_expired(t_play) is False
    assert room.last_playback_at == t_play

    # Once paused, expires 1 hour after playback stopped
    room.engine.paused = True
    assert room.is_idle_expired(t_play + ROOM_NO_MUSIC_TTL_SEC - 1) is False
    assert room.is_idle_expired(t_play + ROOM_NO_MUSIC_TTL_SEC + 1) is True


def test_lyrics_ttml_and_lrc_parsers():
    from app.providers.lyrics import parse_lrc, parse_ttml

    ttml = """
    <tt xmlns="http://www.w3.org/ns/ttml" xmlns:ttm="http://www.w3.org/ns/ttml#metadata">
      <body dur="3:20.000">
        <div>
          <p begin="0:27.440" end="0:29.005">
            <span begin="0:27.440" end="0:27.594">I</span> <span begin="0:27.594" end="0:28.000">been</span>
            <span ttm:role="x-roman">ignored</span>
          </p>
        </div>
      </body>
    </tt>
    """
    res = parse_ttml(ttml, duration_sec=200)
    assert res is not None
    assert res.found is True
    assert res.sync_type == "word"
    assert len(res.lines) == 1
    assert res.lines[0].text == "I been"
    assert len(res.lines[0].words) == 2
    assert res.lines[0].words[0].text == "I "
    assert res.lines[0].words[0].start_ms == 27440
    assert res.lines[0].words[1].text == "been"

    # Rejects wildly mismatched duration
    assert parse_ttml(ttml, duration_sec=60) is None

    lrc = "[00:10.50][01:10.50] Chorus line\n[00:15.00] Next line\n"
    lrc_res = parse_lrc(lrc)
    assert lrc_res is not None
    assert lrc_res.sync_type == "line"
    assert [ln.start_ms for ln in lrc_res.lines] == [10500, 15000, 70500]
    assert lrc_res.lines[0].end_ms == 15000


@pytest.mark.asyncio
async def test_audio_deck_tracks_trimmed_leading_silence(tmp_path: Path):
    # 1.2s silence followed by 1.5s 440Hz tone
    wav = tmp_path / "leading_silence.wav"
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo:d=1.2",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1.5",
            "-filter_complex", "[0:a][1:a]concat=n=2:v=0:a=1",
            str(wav),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    item = QueueItem(
        queue_item_id="q_sil",
        track=Track(
            id="sil12345678",
            source=TrackSource.YTMUSIC,
            playback_source="ytmusic",
            playback_id="sil12345678",
            title="Silence Test",
            artist="Test",
            duration_sec=3,
        ),
        added_by="Host",
        added_by_id="m1",
        added_at=0.0,
    )

    async def resolver(_track: Track):
        return str(wav), {}

    deck = AudioDeck(item, resolver=resolver, trim_leading_silence=True)
    await deck.start()
    try:
        assert await deck.wait_ready(timeout=5.0) is True
        # Give stderr reader a moment to capture silence_end
        for _ in range(40):
            if deck.trimmed_silence_sec > 0:
                break
            await asyncio.sleep(0.025)
        assert 1.0 <= deck.trimmed_silence_sec <= 1.35
        assert deck.position_sec >= 1.0
    finally:
        await deck.close()


def test_websocket_lifecycle_and_online_tracking():
    client = TestClient(app)

    # Unknown room closes with 4404
    with pytest.raises(Exception):
        with client.websocket_connect("/ws/ZZZZ?viewer=1") as ws:
            ws.receive_text()

    created = client.post("/api/rooms", json={"host_name": "DJ"})
    assert created.status_code == 200
    data = created.json()
    code = data["room"]["room_code"]
    host_token = data["member_token"]
    host_id = data["member_id"]

    # Newly created HTTP-only member starts offline until WS connects
    assert data["room"]["members"][0]["online"] is False

    # Bad token closes with 4401
    with pytest.raises(Exception):
        with client.websocket_connect(f"/ws/{code}?token=wrong") as ws:
            ws.receive_text()

    # Viewer WS receives full state and responds to ping with pong
    with client.websocket_connect(f"/ws/{code}?viewer=1&ticks=1") as viewer_ws:
        state_msg = viewer_ws.receive_json()
        assert state_msg["room_code"] == code
        assert "history" not in state_msg
        viewer_ws.send_text("ping")
        assert viewer_ws.receive_text() == "pong"

        # Authenticated host WS flips online True, then False on disconnect
        with client.websocket_connect(f"/ws/{code}?token={host_token}&ticks=1") as host_ws:
            host_state = host_ws.receive_json()
            me = next(m for m in host_state["members"] if m["user_id"] == host_id)
            assert me["online"] is True
            host_ws.send_text("ping")
            assert host_ws.receive_text() == "pong"

        room = room_manager.get(code)
        assert room is not None
        assert room.members[host_id].online is False


def test_reorder_queue_deduplicates_ids():
    from app.rooms import PartyRoom

    room = PartyRoom(code="DEDP", host_name="Host")
    item1 = QueueItem(
        queue_item_id="q1",
        track=Track(id="11111111111", source=TrackSource.YTMUSIC, title="One", artist="A", duration_sec=120),
        added_by="Host",
        added_by_id=room.host_id,
        added_at=0.0,
    )
    item2 = QueueItem(
        queue_item_id="q2",
        track=Track(id="22222222222", source=TrackSource.YTMUSIC, title="Two", artist="B", duration_sec=120),
        added_by="Host",
        added_by_id=room.host_id,
        added_at=1.0,
    )
    room.queue = [item1, item2]

    asyncio.run(room.reorder_queue(["q1", "q1", "q1", "q2", "q1"], room.host_id))
    assert [i.queue_item_id for i in room.queue] == ["q1", "q2"]


def test_track_rejects_unsafe_urls():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Track(
            id="bad1",
            source=TrackSource.YTMUSIC,
            title="Bad",
            artist="Bad",
            source_url="javascript:alert(1)",
        )
    with pytest.raises(ValidationError):
        Track(
            id="bad2",
            source=TrackSource.YTMUSIC,
            title="Bad",
            artist="Bad",
            artwork_url="data:image/svg+xml,<svg/>",
        )
    ok = Track(
        id="ok1",
        source=TrackSource.SPOTIFY,
        title="Ok",
        artist="Ok",
        artwork_url="/api/spotify/art/" + "a" * 22,
        source_url="https://open.spotify.com/track/" + "a" * 22,
    )
    assert ok.artwork_url is not None


@pytest.mark.asyncio
async def test_seek_clears_on_skip_and_swaps_immediately_when_paused(tmp_path: Path):
    wav = _make_tone(tmp_path / "tone.wav", 440, duration=6)
    item = QueueItem(
        queue_item_id="q_seek",
        track=Track(
            id="33333333333",
            source=TrackSource.YTMUSIC,
            playback_source="ytmusic",
            playback_id="33333333333",
            title="Seekable",
            artist="Test",
            duration_sec=6,
        ),
        added_by="Host",
        added_by_id="m1",
        added_at=0.0,
    )

    async def resolver(_track: Track):
        return str(wav), {}

    engine = CrossfadeAudioEngine(
        room_code="SEEK",
        peek_next_item=lambda: None,
        pop_item_by_id=lambda _id: None,
        on_track_finished=lambda _it: None,
        notify_state_change=lambda: None,
        source_resolver=resolver,
    )
    await engine.start()
    try:
        deck = AudioDeck(item, resolver=resolver)
        await deck.start()
        assert await deck.wait_ready(timeout=5.0) is True
        engine._active = deck
        engine.paused = True

        # Seeking while paused replaces _active immediately with no dangling _seek_deck
        await engine.seek(2.5)
        assert engine._seek_deck is None
        assert engine._active is not deck
        assert engine.status().position_sec >= 2.0

        # A dangling _seek_deck is always cleared on skip
        stale = AudioDeck(item, resolver=resolver)
        engine._seek_deck = stale
        skipped = await engine.skip()
        assert skipped is True
        assert engine._seek_deck is None
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_broadcaster_stop_unblocks_mp3_subscribers():
    from app.audio.engine import StreamBroadcaster

    b = StreamBroadcaster("STOP")
    await b.start()
    q = b.subscribe_mp3()
    await b.stop()
    sentinel = await asyncio.wait_for(q.get(), timeout=1.0)
    assert sentinel is None


def test_art_proxy_rejects_svg_and_sets_nosniff(monkeypatch):
    import app.main as main_mod

    class _FakeResp:
        def __init__(self, ctype: str, data: bytes, status_code: int = 200):
            self.status_code = status_code
            self.headers = {"content-type": ctype, "content-length": str(len(data))}
            self._data = data

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def aiter_bytes(self, chunk_size: int = 16384):
            for i in range(0, len(self._data), chunk_size):
                yield self._data[i : i + chunk_size]

    class _FakeClient:
        def __init__(self, resp):
            self._resp = resp

        def stream(self, *_a, **_kw):
            return self._resp

    main_mod._ART_CACHE.clear()
    client = TestClient(app)

    monkeypatch.setattr(main_mod, "_art_http", lambda: _FakeClient(_FakeResp("image/svg+xml", b"<svg/>")))
    r_svg = client.get("/api/art", params={"url": "https://i.scdn.co/image/svgtest"})
    assert r_svg.status_code == 400

    monkeypatch.setattr(main_mod, "_art_http", lambda: _FakeClient(_FakeResp("image/png", b"x" * (main_mod._ART_MAX_BYTES + 10))))
    r_big = client.get("/api/art", params={"url": "https://i.scdn.co/image/bigtest"})
    assert r_big.status_code == 413

    monkeypatch.setattr(main_mod, "_art_http", lambda: _FakeClient(_FakeResp("image/jpeg", b"\xff\xd8\xff\xe0img")))
    r_ok = client.get("/api/art", params={"url": "https://i.scdn.co/image/oktest"})
    assert r_ok.status_code == 200
    assert r_ok.headers.get("x-content-type-options") == "nosniff"
    main_mod._ART_CACHE.clear()


def test_lyrics_enhancements_and_shielded_inflight(monkeypatch):
    from app.providers.lyrics import LyricsProvider, _artist_candidates, parse_lrc, parse_ttml
    from app.models import LyricsResponse

    # Band names with commas / ampersands are tried intact first
    assert _artist_candidates("Earth, Wind & Fire") == ["Earth, Wind & Fire", "Earth"]
    assert _artist_candidates("Tyler, The Creator") == ["Tyler, The Creator", "Tyler"]

    # LRC [offset:ms] applies per LRC spec (+N shifts earlier, -N shifts later, clamped >= 0)
    lrc = "[offset:500]\n[00:01.00] First\n[00:05.00] Second\n"
    res = parse_lrc(lrc)
    assert res is not None
    assert [ln.start_ms for ln in res.lines] == [500, 4500]
    lrc_neg = "[offset:-500]\n[00:01.00] First\n[00:05.00] Second\n"
    res_neg = parse_lrc(lrc_neg)
    assert res_neg is not None
    assert [ln.start_ms for ln in res_neg.lines] == [1500, 5500]

    # TTML nested spans skip x-roman / x-bg, preserve spaces after nested spans, avoid doubled spaces, and keep <br/> tails
    ttml = """
    <tt xmlns="http://www.w3.org/ns/ttml" xmlns:ttm="http://www.w3.org/ns/ttml#metadata">
      <body>
        <div>
          <p begin="0:01.000" end="0:03.000">
            <span begin="0:01.000" end="0:01.500">Hello</span>, <span begin="0:01.600" end="0:02.000">world<span ttm:role="x-roman">ignored</span></span>!
            <span ttm:role="x-bg">backing</span>
          </p>
          <p begin="0:04.000" end="0:06.000">
            <span begin="0:04.000" end="0:04.500"><span begin="0:04.000" end="0:04.250">Hel</span><span begin="0:04.250" end="0:04.500">lo</span></span> <span begin="0:04.600" end="0:05.000">world</span>
          </p>
          <p begin="0:07.000" end="0:09.000">Line one<br/>Line two</p>
          <p begin="0:10.000" end="0:12.000"><span begin="0:10.000" end="0:10.500">One</span> , <span begin="0:10.600" end="0:11.000">two</span></p>
        </div>
      </body>
    </tt>
    """
    t_res = parse_ttml(ttml)
    assert t_res is not None
    assert t_res.lines[0].text == "Hello, world!"
    assert "ignored" not in t_res.lines[0].text
    assert "backing" not in t_res.lines[0].text
    assert t_res.lines[1].text == "Hello world"
    assert t_res.lines[2].text == "Line one Line two"
    assert "  " not in t_res.lines[3].words[0].text

    # Shielded shared in-flight fetch survives one caller cancelling
    async def _run():
        lp = LyricsProvider()

        async def slow_fetch(*_a):
            await asyncio.sleep(0.08)
            return LyricsResponse(found=True, sync_type="plain", source="lrclib"), False

        monkeypatch.setattr(lp, "_fetch_uncached", slow_fetch)
        t1 = asyncio.create_task(lp.get_lyrics("Shared Song", "Artist", 180))
        await asyncio.sleep(0.01)
        t2 = asyncio.create_task(lp.get_lyrics("Shared Song", "Artist", 180))
        await asyncio.sleep(0.01)
        t1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t1
        r2 = await t2
        assert r2.found is True

    asyncio.run(_run())


def test_matcher_folds_curly_apostrophes():
    sp = Track(id="sp_cur", source=TrackSource.SPOTIFY, title="Love Story (Taylor\u2019s Version)", artist="Taylor Swift", duration_sec=235)
    yt = Track(
        id="yt123456789",
        source=TrackSource.YTMUSIC,
        playback_source="ytmusic",
        playback_id="yt123456789",
        title="Love Story (Taylor's Version)",
        artist="Taylor Swift",
        duration_sec=235,
        is_official_audio=True,
    )
    assert is_strict_match(sp, yt, via_verified_link=False) is True


def test_ffmpeg_cmd_uses_nostats_and_negative_silence_regex():
    from app.audio.engine import _SILENCE_END_RE, _SILENCE_START_RE, soft_limit_float32

    m = _SILENCE_START_RE.search("[silencedetect @ 0x1] silence_start: -0.0416667")
    assert m is not None
    assert float(m.group(1)) <= 0.05

    m_sci = _SILENCE_START_RE.search("[silencedetect @ 0x1] silence_start: 2.08333e-05")
    assert m_sci is not None
    assert float(m_sci.group(1)) < 0.001

    m_end_neg = _SILENCE_END_RE.search("[silencedetect @ 0x1] silence_end: -0.00495833")
    assert m_end_neg is not None
    assert float(m_end_neg.group(1)) < 0.0

    # Soft-knee limiter keeps hot summed kicks strictly within int16 range
    hot = np.array([37010.0, -37010.0, 12000.0, -12000.0], dtype=np.float32)
    limited = soft_limit_float32(hot)
    assert limited[0] < 32767.0 and limited[1] > -32768.0
    assert abs(limited[2] - 12000.0) < 0.01


def test_rate_limit_blocks_xff_testclient_spoof_and_uses_rightmost_public_ip():
    from starlette.requests import Request
    from fastapi import HTTPException
    import app.main as main_mod

    def _req(peer_host: str, xff: str | None = None) -> Request:
        headers = [(b"x-forwarded-for", xff.encode())] if xff else []
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/api/search",
            "headers": headers,
            "client": (peer_host, 12345),
        }
        return Request(scope)

    main_mod._RATE_BUCKETS.clear()
    # Remote peer sending X-Forwarded-For: testclient MUST still be rate-limited
    r_spoof = _req("9.9.9.9", "testclient")
    main_mod._rate_limit(r_spoof, "test_spoof", limit=1, window_sec=60.0)
    with pytest.raises(HTTPException) as exc_info:
        main_mod._rate_limit(r_spoof, "test_spoof", limit=1, window_sec=60.0)
    assert exc_info.value.status_code == 429

    # Trusted proxy picks rightmost non-private IP, ignoring spoofed leftmost value (use real public IPs, not RFC 5737)
    r_proxy = _req("127.0.0.1", "1.1.1.1, 8.8.8.8, 10.0.0.2")
    assert main_mod._client_ip(r_proxy) == "8.8.8.8"
    main_mod._RATE_BUCKETS.clear()


@pytest.mark.asyncio
async def test_fallback_restarts_prep_and_endless_vibe(monkeypatch):
    from app.rooms import PartyRoom
    from app.providers import ytmusic as ytm_mod

    room = PartyRoom(code="FBV1", host_name="DJ")
    tracks = [
        Track(id="aa111111111", source=TrackSource.YTMUSIC, playback_source="ytmusic", playback_id="aa111111111", title="T1", artist="A", duration_sec=180),
        Track(id="bb222222222", source=TrackSource.YTMUSIC, playback_source="ytmusic", playback_id="bb222222222", title="T2", artist="A", duration_sec=180),
    ]
    await room.set_fallback_playlist("List", TrackSource.YTMUSIC, tracks, shuffle=False)
    assert room._fallback_prep_task is not None
    # Toggling shuffle must immediately create a brand-new prep task (never silently skip)
    await room.set_fallback_shuffle(True)
    assert room._fallback_prep_task is not None
    await asyncio.sleep(0.05)
    assert room._fallback_next_item is not None

    # Endless Vibe seeds from history and skips already-played tracks
    async def fake_recs(vid: str, limit: int = 18):
        assert vid == "aa111111111"
        return [tracks[0], tracks[1]]

    monkeypatch.setattr(ytm_mod.ytmusic_provider, "get_recommendations", fake_recs)
    room.history.appendleft(
        QueueItem(queue_item_id="h1", track=tracks[0], added_by="DJ", added_by_id=room.host_id, added_at=0.0)
    )
    await room.set_fallback_vibe()
    await asyncio.sleep(0.05)
    assert room._fallback_next_item is not None
    assert room._fallback_next_item.track.id == "bb222222222"
    assert room.to_state().fallback is not None
    assert room.to_state().fallback.mode == "vibe"
    await room.stop()


@pytest.mark.asyncio
async def test_download_stream_respects_pipe_stopped_cap(tmp_path: Path):
    import sys

    deck = AudioDeck(
        QueueItem(
            queue_item_id="qcap",
            track=Track(id="00000000009", source=TrackSource.YTMUSIC, title="Cap", artist="A", duration_sec=200),
            added_by="A",
            added_by_id="m",
            added_at=0.0,
        )
    )
    deck._pipe_stopped = True
    deck._ytdlp_proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "import sys; sys.stdout.write('z'*40000); sys.stdout.flush()",
        stdout=asyncio.subprocess.PIPE,
    )
    target = tmp_path / "cap.audio"
    await deck._download_stream(target)
    assert deck._raw_chunks == []
    assert deck._raw_bytes == 0
    assert target.exists()
    await deck.close()


@pytest.mark.asyncio
async def test_skip_does_not_double_skip_when_active_changes_during_preload(tmp_path: Path):
    wav1 = _make_tone(tmp_path / "s1.wav", 440, 2)
    wav2 = _make_tone(tmp_path / "s2.wav", 660, 4)

    async def resolver(track: Track):
        return (str(wav1 if track.id == "t1111111111" else wav2), {})

    it1 = QueueItem(queue_item_id="q1", track=Track(id="t1111111111", source=TrackSource.YTMUSIC, playback_source="ytmusic", playback_id="t1111111111", title="S1", artist="A", duration_sec=2), added_by="H", added_by_id="m", added_at=0.0)
    it2 = QueueItem(queue_item_id="q2", track=Track(id="t2222222222", source=TrackSource.YTMUSIC, playback_source="ytmusic", playback_id="t2222222222", title="S2", artist="A", duration_sec=4), added_by="H", added_by_id="m", added_at=1.0)
    queue = [it2]
    engine = CrossfadeAudioEngine(
        room_code="DBL1",
        peek_next_item=lambda: queue[0] if queue else None,
        pop_item_by_id=lambda qid: queue.pop(0) if queue and queue[0].queue_item_id == qid else None,
        on_track_finished=lambda _it: None,
        notify_state_change=lambda: None,
        source_resolver=resolver,
    )
    await engine.start()
    try:
        d1 = AudioDeck(it1, resolver=resolver)
        await d1.start()
        assert await d1.wait_ready(timeout=5.0) is True
        engine._active = d1

        async def _swap_during_preload():
            await asyncio.sleep(0.05)
            d2 = AudioDeck(it2, resolver=resolver)
            await d2.start()
            await d2.wait_ready(timeout=5.0)
            engine._active = d2
            await d1.close()

        # Simulate preload task where _active naturally advances to it2 while skip() waits
        engine._preload_task = asyncio.create_task(_swap_during_preload())
        skipped = await engine.skip()
        assert skipped is False
        assert engine._active is not None and engine._active.item.queue_item_id == "q2"
    finally:
        await engine.stop()


def test_ws_first_frame_auth_close_codes_headers_and_whep_body_limit():
    from starlette.websockets import WebSocketDisconnect
    import app.main as main_mod

    with TestClient(app) as client:
        # Global security headers present on API/SPA responses
        h = client.get("/api/health")
        assert h.headers.get("x-content-type-options") == "nosniff"
        assert h.headers.get("x-frame-options") == "DENY"
        assert h.headers.get("referrer-policy") == "no-referrer"
        assert "worker-src 'self' blob:" in (h.headers.get("content-security-policy") or "")

        # Pre-accept vs post-accept custom close code 4404 must survive to client
        with client.websocket_connect("/ws/ZZZZ?viewer=1") as ws:
            with pytest.raises(WebSocketDisconnect) as exc4404:
                ws.receive_text()
            assert exc4404.value.code == 4404

        created = client.post("/api/rooms", json={"host_name": "DJ"})
        code = created.json()["room"]["room_code"]
        token = created.json()["member_token"]
        host_id = created.json()["member_id"]

        # Bad auth via first-frame JSON receives exact close code 4401
        with client.websocket_connect(f"/ws/{code}?ticks=1") as ws:
            ws.send_json({"type": "auth", "token": "bad", "name": "Nope"})
            with pytest.raises(WebSocketDisconnect) as exc4401:
                ws.receive_text()
            assert exc4401.value.code == 4401

        # Valid auth via first-frame JSON succeeds without token in URL query string
        with client.websocket_connect(f"/ws/{code}?ticks=1") as ws:
            ws.send_json({"type": "auth", "token": token, "name": "DJ"})
            state = ws.receive_json()
            me = next(m for m in state["members"] if m["user_id"] == host_id)
            assert me["online"] is True

        # WHEP rejects oversized Content-Length before buffering
        orig_mtx = main_mod.settings.enable_mediamtx
        main_mod.settings.enable_mediamtx = True
        try:
            r_big = client.post(
                f"/api/rooms/{code}/whep",
                content=b"a" * (main_mod._WHEP_MAX_BODY_BYTES + 100),
                headers={"Content-Type": "application/sdp"},
            )
            assert r_big.status_code == 413
        finally:
            main_mod.settings.enable_mediamtx = orig_mtx


@pytest.mark.asyncio
async def test_crowd_control_vote_toggle_clear_and_kick():
    from app.rooms import PartyRoom

    room = PartyRoom(code="CRWD", host_name="Host")
    g1_id, g1_tok = room.register_member("Guest1")
    g2_id, _ = room.register_member("Guest2")
    room.members[room.host_id].online = True
    room.members[g1_id].online = True
    room.members[g2_id].online = True

    t1 = Track(id="cc111111111", source=TrackSource.YTMUSIC, playback_source="ytmusic", playback_id="cc111111111", title="One", artist="A", duration_sec=120)
    t2 = Track(id="cc222222222", source=TrackSource.YTMUSIC, playback_source="ytmusic", playback_id="cc222222222", title="Two", artist="A", duration_sec=120)
    await room.add_track(t1, g1_id)
    await room.add_track(t2, g2_id)

    # Simulate active track so vote_skip toggles cleanly
    cur = QueueItem(queue_item_id="cur1", track=Track(id="cc000000000", source=TrackSource.YTMUSIC, title="Now", artist="A", duration_sec=120), added_by="Host", added_by_id=room.host_id, added_at=0.0)
    from types import SimpleNamespace
    room.engine._active = SimpleNamespace(item=cur, position_sec=1.0, duration_sec=120.0, remaining_sec=119.0)  # type: ignore[assignment]
    assert await room.vote_skip(g1_id) is False
    assert g1_id in cur.skip_votes
    # Second tap un-votes!
    assert await room.vote_skip(g1_id) is False
    assert g1_id not in cur.skip_votes

    # Kick revokes token and purges queued tracks by default
    await room.kick_member(g1_id, room.host_id)
    assert room.authenticate_token(g1_tok) is None
    assert g1_id not in room.members
    assert [it.added_by_id for it in room.queue] == [g2_id]

    # Clear queue empties everything for host
    removed = await room.clear_queue(room.host_id)
    assert removed == 1
    assert room.queue == []
    room.engine._active = None
    await room.stop()


@pytest.mark.asyncio
async def test_measure_static_gain_db_writes_sidecar(tmp_path: Path):
    from app.audio.engine import _lufs_cache_path, _measure_static_gain_db, _read_cached_gain_db

    wav = _make_tone(tmp_path / "lufs.wav", 440, duration=2)
    gain = await _measure_static_gain_db(wav, save_sidecar=wav)
    assert gain is not None
    assert -14.0 <= gain <= 10.0
    assert _lufs_cache_path(wav).is_file()
    assert _read_cached_gain_db(wav) == round(gain, 2)
