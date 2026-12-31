from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.audio import engine as engine_mod
from app.audio.engine import FRAME_BYTES, AudioDeck, StreamBroadcaster
from app.main import PrecompressedStaticFiles
from app.models import QueueItem, Track, TrackSource
from app.providers import matcher
from app.rooms import PartyRoom


def _track(tid: str = "00000000001", **kw) -> Track:
    base = dict(
        id=tid, source=TrackSource.YTMUSIC, playback_source="ytmusic", playback_id=tid,
        title="Song", artist="Artist", duration_sec=200, is_official_audio=True,
    )
    return Track(**(base | kw))


def _item(tid: str = "00000000001") -> QueueItem:
    return QueueItem(queue_item_id="q" + tid, track=_track(tid), added_by="A", added_by_id="m", added_at=0.0)


class _FakeWs:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.gate = asyncio.Event()
        self.gate.set()

    async def accept(self) -> None: ...

    async def send_text(self, msg: str) -> None:
        await self.gate.wait()
        self.sent.append(json.loads(msg))


async def _settle() -> None:
    # Real time, not a fixed number of loop turns: wait_for needs more turns on Python 3.11
    await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_ticks_carry_only_position_until_something_changes():
    room = PartyRoom("TICK", "DJ")
    room.history.append(_item())
    new, old = _FakeWs(), _FakeWs()
    await room.add_socket(new, room.host_id, ticks=True)
    await room.add_socket(old, room.host_id)
    await _settle()
    assert "history" not in new.sent[-1]
    assert len(old.sent[-1]["history"]) == 1

    room.broadcast_tick()
    await _settle()
    assert new.sent[-1] == {"type": "tick", "position_sec": 0.0}
    assert old.sent[-1]["room_code"] == "TICK"  # clients without tick support still get everything

    # A change nobody broadcast explicitly is still picked up by the next tick
    room.queue.append(_item("00000000002"))
    room.broadcast_tick()
    await _settle()
    assert len(new.sent[-1]["queue"]) == 1
    await room.stop()


@pytest.mark.asyncio
async def test_slow_client_never_loses_full_state_to_a_tick():
    room = PartyRoom("SLOW", "DJ")
    ws = _FakeWs()
    await room.add_viewer_socket(ws, ticks=True)
    room.schedule_broadcast()
    await _settle()
    ws.gate.clear()
    room.broadcast_tick()
    await _settle()  # sender is now stuck mid-send
    room.open_controls = True
    room.schedule_broadcast()
    room.broadcast_tick()
    ws.gate.set()
    await _settle()
    assert ws.sent[-2]["open_controls"] is True
    assert ws.sent[-1]["type"] == "tick"
    await room.stop()


@pytest.mark.asyncio
async def test_mp3_encoder_runs_only_while_someone_listens(monkeypatch):
    monkeypatch.setattr(engine_mod, "MP3_ENCODER_IDLE_SEC", 0.1)
    b = StreamBroadcaster("ENC1")
    await b.start()

    async def feed(n: int) -> None:
        for _ in range(n):
            b.push_pcm_nowait(b"\x00" * FRAME_BYTES)
            await asyncio.sleep(0.005)

    try:
        await feed(10)
        assert b._mp3_proc is None

        for _ in range(2):  # starts on demand, stops when idle, and starts again
            q = b.subscribe_mp3()
            feeder = asyncio.create_task(feed(200))
            assert await asyncio.wait_for(q.get(), timeout=5.0)
            proc = b._mp3_proc
            b.unsubscribe_mp3(q)
            await feeder
            assert b._mp3_proc is None and proc.returncode is not None

        # A quick reconnect keeps the same encoder
        q = b.subscribe_mp3()
        await feed(20)
        proc = b._mp3_proc
        b.unsubscribe_mp3(q)
        b.subscribe_mp3()
        await asyncio.sleep(0.2)
        assert proc is not None and b._mp3_proc is proc and proc.returncode is None
    finally:
        await b.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_code,cached", [(0, True), (1, False)])
async def test_only_complete_downloads_are_cached(tmp_path: Path, exit_code: int, cached: bool):
    deck = AudioDeck(_item())
    deck._raw_chunks, deck._raw_ready, deck._raw_done = [], asyncio.Event(), False
    deck._ytdlp_proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", f"import sys; sys.stdout.write('x'*50000); sys.stdout.flush(); sys.exit({exit_code})",
        stdout=asyncio.subprocess.PIPE,
    )
    target = tmp_path / "song.audio"
    await deck._download_stream(target)
    assert target.exists() is cached
    assert sum(map(len, deck._raw_chunks)) == 50000  # playback itself is unaffected
    assert list(tmp_path.glob("*.part*")) == []
    measuring = list(deck._measure_tasks)
    assert bool(measuring) is cached
    await deck.close()
    assert all(t.done() for t in measuring)  # a leftover measurement would hang shutdown


@pytest.fixture
def fake_search(monkeypatch):
    calls: list[str] = []
    results: dict[str, list[Track]] = {}
    active = {"now": 0, "max": 0}

    async def search(query, limit=10, songs_only=False):
        calls.append(query)
        active["now"] += 1
        active["max"] = max(active["max"], active["now"])
        await asyncio.sleep(0.02)
        active["now"] -= 1
        return results.get("isrc" if songs_only else "query", [])

    async def no_soundcloud(*_a, **_k):
        return []

    monkeypatch.setattr(matcher.ytmusic_provider, "search", search)
    monkeypatch.setattr(matcher.soundcloud_provider, "search", no_soundcloud)
    matcher._MATCH_CACHE.clear()
    yield calls, results, active
    matcher._MATCH_CACHE.clear()


def _spotify(**kw) -> Track:
    return Track(**(dict(id="s" * 22, source=TrackSource.SPOTIFY, title="Song", artist="Artist",
                         duration_sec=200, isrc="USABC1234567") | kw))


@pytest.mark.asyncio
async def test_spotify_lookups_are_parallel_ordered_and_cached(fake_search):
    calls, results, active = fake_search
    results["isrc"] = [_track("isrcisrcisr")]
    results["query"] = [_track("queryqueryq")]
    first = await matcher.resolve_spotify_track_strict(_spotify())
    assert first.track.playback_id == "isrcisrcisr"  # ISRC still wins over the text search
    assert active["max"] == 2
    n = len(calls)
    again = await matcher.resolve_spotify_track_strict(_spotify())
    assert again == first and len(calls) == n

    # Same Spotify ID with different (possibly forged) metadata must not share the entry
    await matcher.resolve_spotify_track_strict(_spotify(title="Other"))
    assert len(calls) > n


@pytest.mark.asyncio
async def test_failed_spotify_lookup_is_not_cached(fake_search):
    _calls, results, _active = fake_search
    assert (await matcher.resolve_spotify_track_strict(_spotify())).status == "unavailable"
    results["query"] = [_track("queryqueryq")]
    assert (await matcher.resolve_spotify_track_strict(_spotify())).status == "matched"


def test_assets_are_compressed_and_cached(tmp_path: Path):
    import gzip

    body = b"console.log(1);" * 200
    (tmp_path / "a.js").write_bytes(body)
    (tmp_path / "a.js.gz").write_bytes(gzip.compress(body))
    app = FastAPI()
    app.mount("/assets", PrecompressedStaticFiles(directory=tmp_path))
    c = TestClient(app)

    r = c.get("/assets/a.js", headers={"Accept-Encoding": "gzip"})
    assert r.headers["content-encoding"] == "gzip" and r.content == body
    assert "javascript" in r.headers["content-type"] and "immutable" in r.headers["cache-control"]
    for enc in ("identity", "gzip;q=0"):
        plain = c.get("/assets/a.js", headers={"Accept-Encoding": enc})
        assert "content-encoding" not in plain.headers and plain.content == body
    r304 = c.get("/assets/a.js", headers={"Accept-Encoding": "gzip", "If-None-Match": r.headers["etag"]})
    assert r304.status_code == 304
    assert c.get("/assets/missing.js").status_code == 404


@pytest.mark.asyncio
async def test_patient_deck_measures_first_and_hurried_deck_streams_at_once(tmp_path: Path, monkeypatch):
    """A preload with time to spare gets a static gain; a deck someone waits for must not."""
    song = tmp_path / "song.wav"
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=3", str(song))
    assert await proc.wait() == 0
    # Stand-in for yt-dlp: half the song, a pause, then the rest
    fake = tmp_path / "yt-dlp"
    fake.write_text(
        # Like real yt-dlp on HLS, it drops a fragment file in its working directory
        f"#!{sys.executable}\nimport sys, time\nopen('--Frag1.part', 'x').close()\nd = open({str(song)!r}, 'rb').read()\no = sys.stdout.buffer\n"
        "o.write(d[:len(d) // 2]); o.flush(); time.sleep(1.5); o.write(d[len(d) // 2:])\n"
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")

    async def load(name: str, patient: bool, hurry_after: float | None = None) -> tuple[AudioDeck, float]:
        monkeypatch.setattr(engine_mod.settings, "audio_cache_dir", str(tmp_path / name))
        deck = AudioDeck(_item(), patient=patient)
        if hurry_after is not None:
            asyncio.get_running_loop().call_later(hurry_after, deck.hurry)
        began = asyncio.get_running_loop().time()
        await deck.start()
        took = asyncio.get_running_loop().time() - began
        assert await deck.wait_ready(timeout=5.0)
        return deck, took

    patient, _ = await load("a", patient=True)
    assert patient._static_gain_db is not None
    urgent, took = await load("b", patient=False)
    assert urgent._static_gain_db is None and took < 1.0
    hurried, took = await load("c", patient=True, hurry_after=0.4)
    assert hurried._static_gain_db is None and took < 1.3
    # Nothing downloaded before the switch may be lost: all ~3 s of audio still comes through
    for deck in (patient, urgent, hurried):
        await asyncio.wait_for(deck._reader_task, timeout=5.0)
        assert deck.frames_enqueued >= 145
        await deck.close()
        assert deck._work_dir is not None and not Path(deck._work_dir.name).exists()
