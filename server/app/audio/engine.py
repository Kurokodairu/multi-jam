from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Awaitable, Callable

import numpy as np

from app.config import settings
from app.models import PlaybackStatus, QueueItem, Track
from app.providers.soundcloud import soundcloud_provider, validate_soundcloud_url
from app.providers.ytmusic import validate_video_id, ytmusic_provider

logger = logging.getLogger(__name__)

SAMPLE_RATE = 48000
CHANNELS = 2
SAMPLE_WIDTH = 2  # int16
FRAME_MS = 20
SAMPLES_PER_FRAME = SAMPLE_RATE * FRAME_MS // 1000  # 960
FRAME_SAMPLES = SAMPLES_PER_FRAME * CHANNELS  # 1920 int16 samples
FRAME_BYTES = FRAME_SAMPLES * SAMPLE_WIDTH  # 3840 bytes
SILENCE_FRAME = np.zeros(FRAME_SAMPLES, dtype=np.int16)
SILENCE_BYTES = SILENCE_FRAME.tobytes()

PREBUFFER_LEAD_SEC = 25.0
SKIP_CROSSFADE_SEC = 1.5
SEEK_CROSSFADE_SEC = 0.25
CROSSFADE_HEADROOM = 0.95
# Real-time trailing silence detector (last 25s of a track):
# 90 consecutive 20ms frames (~1.8s) below RMS 120 (~-48 dBFS) triggers early crossfade
TAIL_SILENCE_WINDOW_SEC = 25.0
TAIL_SILENCE_RMS_THRESHOLD = 120.0
TAIL_SILENCE_TRIGGER_FRAMES = 90
# Mid-track stall watchdog: if active deck produces zero frames for 8s (400 x 20ms), skip/recover
STALL_EMPTY_FRAME_LIMIT = 400
DECK_LOAD_MAX_ATTEMPTS = 3
PIPE_READ_TIMEOUT_SEC = 20.0
MP3_ENCODER_IDLE_SEC = 10.0  # keep the MP3 encoder briefly after the last listener so reconnects are instant
MAX_MP3_SUBSCRIBERS = 64
MAX_RAW_BUFFER_BYTES = 16 * 1024 * 1024  # bound in-RAM download cushion to 16 MB

_SILENCE_START_RE = re.compile(r"silence_start:\s*(-?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)")
_SILENCE_END_RE = re.compile(r"silence_end:\s*(-?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)")
_EBUR128_I_RE = re.compile(r"\n\s+I:\s*(-?[0-9]+(?:\.[0-9]+)?)\s*LUFS")
_EBUR128_PEAK_RE = re.compile(r"\n\s+Peak:\s*(-?[0-9]+(?:\.[0-9]+)?)\s*dBFS")
_CACHE_PRUNE_LOCK = threading.Lock()
SOFT_LIMIT_THRESHOLD = 27850.0  # ~-1.4 dBFS linear ceiling before soft-knee saturation
SOFT_LIMIT_CEILING = 31500.0  # ~-0.34 dBFS peak ceiling
MEASURE_BEFORE_PLAY_TIMEOUT_SEC = 6.0  # don't hold up playback longer than this for a loudness measurement
MEASURE_BACKGROUND_TIMEOUT_SEC = 120.0  # long mixes finish measuring in the background for next time
FULL_DOWNLOAD_BUDGET_SEC = 20.0  # how long a patient preload waits for the whole file before streaming instead
PATIENT_PRELOAD_MIN_REMAINING_SEC = 30.0  # only be patient while the current song has at least this much left


def ytdlp_work_dir() -> tempfile.TemporaryDirectory[str]:
    """yt-dlp writes HLS fragments (SoundCloud) to its working directory under fixed names, even with `-o -`,
    so every process needs its own writable one."""
    return tempfile.TemporaryDirectory(prefix="ytdlp-", ignore_cleanup_errors=True)


def _audio_cache_path(track: Track) -> Path | None:
    if track.playback_source not in ("ytmusic", "soundcloud") or not track.playback_id:
        return None
    key = hashlib.sha256(f"{track.playback_source}:{track.playback_id}".encode("utf-8")).hexdigest()[:24]
    return Path(settings.audio_cache_dir) / f"{key}.audio"


def _lufs_cache_path(cache_path: Path) -> Path:
    return cache_path.with_suffix(".lufs.json")


def _check_cache_hit(cache_path: Path) -> bool:
    try:
        if cache_path.is_file() and cache_path.stat().st_size > 16384:
            os.utime(cache_path, None)
            return True
    except OSError:
        pass
    return False


def _read_cached_gain_db(cache_path: Path) -> float | None:
    sidecar = _lufs_cache_path(cache_path)
    try:
        if not sidecar.is_file():
            return None
        data = json.loads(sidecar.read_text(encoding="utf-8"))
        gain = data.get("gain_db")
        target = data.get("target_lufs")
        if (
            isinstance(gain, (int, float))
            and isinstance(target, (int, float))
            and abs(float(target) - float(settings.target_lufs)) < 0.05
        ):
            return max(-14.0, min(10.0, float(gain)))
    except Exception:
        pass
    return None


def _write_cached_gain_db(cache_path: Path, gain_db: float, integrated: float, peak: float | None) -> None:
    sidecar = _lufs_cache_path(cache_path)
    tmp = sidecar.with_suffix(".lufs.tmp")
    try:
        payload = {
            "gain_db": round(gain_db, 2),
            "integrated_lufs": round(integrated, 2),
            "true_peak_dbfs": round(peak, 2) if peak is not None else None,
            "target_lufs": float(settings.target_lufs),
        }
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, sidecar)
    except OSError:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _finalize_cached_file(part_path: Path, cache_path: Path, completed_cleanly: bool) -> bool:
    try:
        if completed_cleanly and part_path.exists() and part_path.stat().st_size > 16384:
            os.replace(part_path, cache_path)
            return True
        if part_path.exists():
            part_path.unlink()
    except OSError:
        pass
    return False


async def _measure_static_gain_db(
    file_path: Path, save_sidecar: Path | None = None, timeout: float = MEASURE_BACKGROUND_TIMEOUT_SEC
) -> float | None:
    """Measure integrated LUFS & true peak once using FFmpeg ebur128 and cache static gain sidecar."""
    cmd = [
        "ffmpeg", "-hide_banner", "-nostats",
        "-i", str(file_path),
        "-vn",
        "-af", "ebur128=peak=true:framelog=quiet",
        "-f", "null", "-",
    ]
    proc: asyncio.subprocess.Process | None = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        if proc and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception:
                pass
        return None
    except asyncio.CancelledError:
        if proc and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        raise
    except Exception:
        return None

    text = stderr_bytes.decode("utf-8", "ignore")
    summary_idx = text.rfind("Summary:")
    if summary_idx == -1:
        return None
    summary = text[summary_idx:]
    im = _EBUR128_I_RE.search(summary)
    if not im:
        return None
    try:
        integrated = float(im.group(1))
    except ValueError:
        return None
    if integrated < -50.0 or not math.isfinite(integrated):
        return None
    pm = _EBUR128_PEAK_RE.search(summary)
    peak: float | None = None
    if pm:
        try:
            peak_val = float(pm.group(1))
            if math.isfinite(peak_val):
                peak = peak_val
        except ValueError:
            pass
    gain_db = max(-14.0, min(10.0, float(settings.target_lufs) - integrated))
    if peak is not None and peak + gain_db > 1.0:
        gain_db = max(-14.0, 1.0 - peak)
    if save_sidecar is not None:
        await asyncio.to_thread(_write_cached_gain_db, save_sidecar, gain_db, integrated, peak)
    return gain_db


def cleanup_orphaned_part_files() -> None:
    """Remove incomplete *.part.* downloads left behind by crashes or SIGKILL."""
    try:
        cache_dir = Path(settings.audio_cache_dir)
        if not cache_dir.exists():
            return
        for p in cache_dir.glob("*.part.*"):
            try:
                if p.is_file():
                    p.unlink()
            except OSError:
                pass
    except Exception:
        pass


def _prune_audio_cache() -> None:
    max_bytes = max(16, int(settings.audio_cache_max_mb)) * 1024 * 1024
    if not _CACHE_PRUNE_LOCK.acquire(blocking=False):
        return
    try:
        cache_dir = Path(settings.audio_cache_dir)
        if not cache_dir.exists():
            return
        now = time.time()
        for stale in cache_dir.glob("*.part.*"):
            try:
                if stale.is_file() and (now - stale.stat().st_mtime) > 900.0:
                    stale.unlink()
            except OSError:
                pass
        entries: list[tuple[Path, int, float]] = []
        total = 0
        for p in cache_dir.glob("*.audio"):
            try:
                st = p.stat()
                if not p.is_file():
                    continue
                entries.append((p, st.st_size, st.st_mtime))
                total += st.st_size
            except OSError:
                continue
        if total <= max_bytes:
            return
        entries.sort(key=lambda item: item[2])
        for p, sz, _ in entries:
            if total <= max_bytes * 0.8:
                break
            try:
                p.unlink()
                total -= sz
            except OSError:
                pass
            try:
                sidecar = _lufs_cache_path(p)
                if sidecar.exists():
                    sidecar.unlink()
            except OSError:
                pass
    except Exception:
        pass
    finally:
        _CACHE_PRUNE_LOCK.release()


def soft_limit_float32(samples: np.ndarray) -> np.ndarray:
    """Linear below ~-1.4 dBFS, smooth tanh soft-knee saturation toward ~-0.34 dBFS ceiling."""
    abs_x = np.abs(samples)
    if not np.any(abs_x > SOFT_LIMIT_THRESHOLD):
        return samples
    headroom = SOFT_LIMIT_CEILING - SOFT_LIMIT_THRESHOLD
    over = abs_x > SOFT_LIMIT_THRESHOLD
    limited = samples.copy()
    limited[over] = np.sign(samples[over]) * (
        SOFT_LIMIT_THRESHOLD + headroom * np.tanh((abs_x[over] - SOFT_LIMIT_THRESHOLD) / headroom)
    )
    np.clip(limited, -32768.0, 32767.0, out=limited)
    return limited


SourceResolver = Callable[[Track], Awaitable[tuple[str, dict[str, str]]]]


def equal_power_mix(
    out_frame: np.ndarray,
    in_frame: np.ndarray,
    progress: float,
    volume: float = 1.0,
    progress_end: float | None = None,
) -> np.ndarray:
    """Mix two int16 stereo PCM frames with equal-power curve, optional per-sample ramp, and soft limiter."""
    gain = max(0.0, min(1.0, volume)) * CROSSFADE_HEADROOM
    if progress_end is None:
        t = max(0.0, min(1.0, progress))
        gain_out = math.cos(t * math.pi * 0.5) * gain
        gain_in = math.sin(t * math.pi * 0.5) * gain
        mixed = out_frame.astype(np.float32) * gain_out + in_frame.astype(np.float32) * gain_in
        mixed = soft_limit_float32(mixed)
        np.clip(mixed, -32768.0, 32767.0, out=mixed)
        return mixed.astype(np.int16)

    t0 = max(0.0, min(1.0, progress))
    t1 = max(0.0, min(1.0, progress_end))
    t_ramp = np.linspace(t0, t1, SAMPLES_PER_FRAME, endpoint=False, dtype=np.float32)[:, None]
    g_out = np.cos(t_ramp * (math.pi * 0.5)) * gain
    g_in = np.sin(t_ramp * (math.pi * 0.5)) * gain
    out_s = out_frame.reshape(SAMPLES_PER_FRAME, CHANNELS).astype(np.float32)
    in_s = in_frame.reshape(SAMPLES_PER_FRAME, CHANNELS).astype(np.float32)
    mixed = out_s * g_out + in_s * g_in
    mixed = soft_limit_float32(mixed)
    np.clip(mixed, -32768.0, 32767.0, out=mixed)
    return mixed.astype(np.int16).reshape(-1)


class AudioDeck:
    """Streams decoded 48kHz stereo s16le PCM for a single QueueItem via yt-dlp -> FFmpeg."""

    def __init__(
        self,
        item: QueueItem,
        resolver: SourceResolver | None = None,
        start_sec: float = 0.0,
        trim_leading_silence: bool = True,
        patient: bool = False,
    ) -> None:
        self.item = item
        # Patient decks download & measure first (steady static gain); others stream at once through loudnorm
        self._hurry: asyncio.Event = asyncio.Event()
        if not patient:
            self._hurry.set()
        self._resolver = resolver
        self.start_sec: float = max(0.0, float(start_sec))
        self.trimmed_silence_sec: float = 0.0
        self._trim_leading_silence: bool = trim_leading_silence
        self._ytdlp_proc: asyncio.subprocess.Process | None = None
        self._work_dir: tempfile.TemporaryDirectory[str] | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._download_task: asyncio.Task[None] | None = None
        self._pipe_task: asyncio.Task[None] | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._frames: asyncio.Queue[np.ndarray | None] = asyncio.Queue(maxsize=1500)  # ~30s RAM cushion
        self.frames_enqueued: int = 0
        self.frames_read: int = 0
        self.empty_reads: int = 0
        self._last_underrun_log: float = 0.0
        self.eof: bool = False
        self.failed: bool = False
        self.error: str | None = None
        self._closed: bool = False
        self._raw_chunks: list[bytes] = []
        self._raw_bytes: int = 0
        self._raw_ready: asyncio.Event = asyncio.Event()
        self._raw_space: asyncio.Event = asyncio.Event()
        self._raw_space.set()
        self._raw_done: bool = False
        self._pipe_active: bool = False
        self._pipe_stopped: bool = False
        self._static_gain_db: float | None = None
        self._measure_tasks: set[asyncio.Task[object]] = set()

    def hurry(self) -> None:
        """Someone is waiting for this deck: stop waiting for the full download and start streaming."""
        self._hurry.set()

    async def _read_download_chunk(self, stdout: asyncio.StreamReader, timeout: float) -> bytes | None:
        """Next downloaded chunk, or None once the wait runs out or the deck has to hurry."""
        read = asyncio.create_task(stdout.read(65536))
        hurry = asyncio.create_task(self._hurry.wait())
        try:
            await asyncio.wait({read, hurry}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            return read.result() if read.done() else None
        finally:
            read.cancel()
            hurry.cancel()
            await asyncio.gather(read, hurry, return_exceptions=True)

    @property
    def position_sec(self) -> float:
        return self.start_sec + self.trimmed_silence_sec + self.frames_read * (FRAME_MS / 1000.0)

    @property
    def duration_sec(self) -> float:
        return float(self.item.track.duration_sec or 0)

    @property
    def remaining_sec(self) -> float | None:
        if self.duration_sec <= 0:
            return None
        return max(0.0, self.duration_sec - self.position_sec)

    @property
    def _will_trim_silence(self) -> bool:
        return self._trim_leading_silence and self.start_sec < 0.1

    def _audio_filter(self) -> str:
        filters: list[str] = []
        # Trim dead leading silence at track start (not during mid-track seek),
        # and log its exact duration via silencedetect so position_sec stays aligned with lyrics
        if self._will_trim_silence:
            filters.append("silencedetect=n=-50dB:d=0.05")
            filters.append("silenceremove=start_periods=1:start_duration=0.05:start_threshold=-50dB")
        if self._static_gain_db is not None:
            filters.append(f"volume={self._static_gain_db:.2f}dB")
        else:
            filters.append(f"loudnorm=I={settings.target_lufs}:TP=-1.5:LRA=11:linear=false")
        return ",".join(filters)

    async def _read_silence_offset(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        saw_leading_start = False
        recorded = False
        buf = bytearray()
        try:
            while not self._closed:
                chunk = await proc.stderr.read(4096)
                if not chunk:
                    break
                if recorded:
                    continue
                buf.extend(chunk)
                # Keep buffer bounded even if FFmpeg emits an unusually long line without newline
                if len(buf) > 32768:
                    del buf[:-4096]
                while True:
                    nl = buf.find(b"\n")
                    cr = buf.find(b"\r")
                    idxs = [i for i in (nl, cr) if i != -1]
                    if not idxs:
                        break
                    cut = min(idxs)
                    line = bytes(buf[:cut]).decode("utf-8", "ignore")
                    del buf[: cut + 1]
                    if not line:
                        continue
                    if not saw_leading_start:
                        m = _SILENCE_START_RE.search(line)
                        if m:
                            if float(m.group(1)) <= 0.05:
                                saw_leading_start = True
                            else:
                                recorded = True
                                break
                    else:
                        m = _SILENCE_END_RE.search(line)
                        if m:
                            self.trimmed_silence_sec = min(15.0, max(0.0, float(m.group(1))))
                            recorded = True
                            break
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    async def start(self) -> None:
        af = self._audio_filter()
        ff_loglevel = "info" if self._will_trim_silence else "error"
        ff_stderr = asyncio.subprocess.PIPE if self._will_trim_silence else asyncio.subprocess.DEVNULL

        if self._resolver is not None:
            source_input, headers = await self._resolver(self.item.track)
            cmd = ["ffmpeg", "-hide_banner", "-nostats", "-loglevel", ff_loglevel]
            if source_input.startswith(("http://", "https://")):
                cmd += ["-protocol_whitelist", "http,https,tcp,tls,crypto"]
                if headers:
                    header_str = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
                    cmd += ["-headers", header_str]
            if self.start_sec > 0.1:
                cmd += ["-ss", f"{self.start_sec:.2f}"]
            cmd += [
                "-i", source_input,
                "-vn",
                "-af", af,
                "-ar", str(SAMPLE_RATE),
                "-ac", str(CHANNELS),
                "-f", "s16le",
                "pipe:1",
            ]
            self._proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=ff_stderr,
            )
            if self._will_trim_silence:
                self._stderr_task = asyncio.create_task(self._read_silence_offset())
            self._reader_task = asyncio.create_task(self._pump())
            return

        # Production path: check local SSD audio cache first -> <50ms instant seek & static LUFS gain!
        track = self.item.track
        cache_path = _audio_cache_path(track)
        if cache_path and await asyncio.to_thread(_check_cache_hit, cache_path):
            await self._start_from_cache(cache_path)
            return

        if track.playback_source == "soundcloud":
            target_url = validate_soundcloud_url(track.playback_id or track.source_url or "")
            fmt = "bestaudio/best"
        elif track.playback_source == "ytmusic":
            vid = validate_video_id(track.playback_id or track.id)
            target_url = f"https://music.youtube.com/watch?v={vid}"
            fmt = "251/bestaudio[ext=webm]/bestaudio/best"
        else:
            raise RuntimeError(f"Track {track.title!r} has no validated playable source")

        ytdlp_cmd = [
            "yt-dlp",
            "--quiet",
            "--no-warnings",
            "--no-playlist",
            "--max-filesize", "150M",
            "--retries", "3",
            "--fragment-retries", "3",
            "--socket-timeout", "10",
            "--force-ipv4",
            "-f", fmt,
            "-o", "-",
        ]
        if track.playback_source == "ytmusic" and settings.pot_provider_url:
            ytdlp_cmd += ["--extractor-args", f"youtubepot-bgutilhttp:base_url={settings.pot_provider_url}"]
        ytdlp_cmd.append(target_url)

        self._work_dir = ytdlp_work_dir()
        self._ytdlp_proc = await asyncio.create_subprocess_exec(
            *ytdlp_cmd,
            cwd=self._work_dir.name,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )

        # With time to spare, download the whole song first (<=16 MB) so it plays at one static, measured gain
        initial_chunks: list[bytes] = []
        initial_bytes = 0
        part_path: Path | None = None
        cache_file = None
        if cache_path is not None and self.start_sec < 0.1 and not self._hurry.is_set():
            def _open_part():
                settings.ensure_dirs()
                p = cache_path.with_suffix(f".part.{id(self)}")
                return p, open(p, "wb")

            try:
                part_path, cache_file = await asyncio.to_thread(_open_part)
            except OSError:
                part_path, cache_file = None, None

            stdout = self._ytdlp_proc.stdout
            assert stdout is not None
            deadline = time.monotonic() + FULL_DOWNLOAD_BUDGET_SEC
            eof_hit = False
            while not self._closed and initial_bytes < MAX_RAW_BUFFER_BYTES:
                rem = deadline - time.monotonic()
                if rem <= 0 or self._hurry.is_set():
                    break
                chunk = await self._read_download_chunk(stdout, rem)
                if chunk is None:
                    break
                if not chunk:
                    eof_hit = True
                    break
                if cache_file is not None:
                    try:
                        await asyncio.to_thread(cache_file.write, chunk)
                    except OSError:
                        try:
                            await asyncio.to_thread(cache_file.close)
                        except OSError:
                            pass
                        cache_file = None
                initial_chunks.append(chunk)
                initial_bytes += len(chunk)

            if eof_hit and cache_file is not None and part_path is not None:
                try:
                    returncode = await asyncio.wait_for(self._ytdlp_proc.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    returncode = -1
                try:
                    await asyncio.to_thread(cache_file.close)
                except OSError:
                    pass
                cache_file = None
                saved = await asyncio.to_thread(_finalize_cached_file, part_path, cache_path, returncode == 0)
                part_path = None
                if saved:
                    asyncio.get_running_loop().run_in_executor(None, _prune_audio_cache)
                    await self._start_from_cache(cache_path)
                    return

        # Slow/large stream fallback (or seek before cached): stream live into FFmpeg with loudnorm
        af = self._audio_filter()
        ff_loglevel = "info" if self._will_trim_silence else "error"
        ff_stderr = asyncio.subprocess.PIPE if self._will_trim_silence else asyncio.subprocess.DEVNULL
        ffmpeg_cmd = [
            "ffmpeg", "-hide_banner", "-nostats", "-loglevel", ff_loglevel,
            "-i", "pipe:0",
        ]
        if self.start_sec > 0.1:
            ffmpeg_cmd += ["-ss", f"{self.start_sec:.2f}"]
        ffmpeg_cmd += [
            "-vn",
            "-af", af,
            "-ar", str(SAMPLE_RATE),
            "-ac", str(CHANNELS),
            "-f", "s16le",
            "pipe:1",
        ]
        self._proc = await asyncio.create_subprocess_exec(
            *ffmpeg_cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=ff_stderr,
        )
        self._raw_chunks = initial_chunks
        self._raw_bytes = initial_bytes
        self._raw_ready = asyncio.Event()
        if initial_chunks:
            self._raw_ready.set()
        self._raw_space = asyncio.Event()
        if initial_bytes < MAX_RAW_BUFFER_BYTES:
            self._raw_space.set()
        self._raw_done = False
        self._pipe_active = True
        self._pipe_stopped = False
        if self._will_trim_silence:
            self._stderr_task = asyncio.create_task(self._read_silence_offset())
        self._download_task = asyncio.create_task(
            self._download_stream(cache_path, existing_part=part_path, existing_file=cache_file)
        )
        self._pipe_task = asyncio.create_task(self._feed_ffmpeg())
        self._reader_task = asyncio.create_task(self._pump())

    def _measure_in_background(self, cache_path: Path) -> None:
        t = asyncio.create_task(_measure_static_gain_db(cache_path, save_sidecar=cache_path))
        self._measure_tasks.add(t)
        t.add_done_callback(self._measure_tasks.discard)

    async def _start_from_cache(self, cache_path: Path) -> None:
        gain = await asyncio.to_thread(_read_cached_gain_db, cache_path)
        if gain is None and self._hurry.is_set():
            self._measure_in_background(cache_path)
        elif gain is None:
            gain = await _measure_static_gain_db(
                cache_path, save_sidecar=cache_path, timeout=MEASURE_BEFORE_PLAY_TIMEOUT_SEC
            )
            if gain is None and not self._closed:
                self._measure_in_background(cache_path)
        self._static_gain_db = gain
        af = self._audio_filter()
        ff_loglevel = "info" if self._will_trim_silence else "error"
        ff_stderr = asyncio.subprocess.PIPE if self._will_trim_silence else asyncio.subprocess.DEVNULL
        cmd = ["ffmpeg", "-hide_banner", "-nostats", "-loglevel", ff_loglevel]
        if self.start_sec > 0.1:
            cmd += ["-ss", f"{self.start_sec:.2f}"]
        cmd += [
            "-i", str(cache_path),
            "-vn",
            "-af", af,
            "-ar", str(SAMPLE_RATE),
            "-ac", str(CHANNELS),
            "-f", "s16le",
            "pipe:1",
        ]
        self._proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=ff_stderr,
        )
        if self._will_trim_silence:
            self._stderr_task = asyncio.create_task(self._read_silence_offset())
        self._reader_task = asyncio.create_task(self._pump())

    async def _download_stream(
        self,
        cache_path: Path | None = None,
        existing_part: Path | None = None,
        existing_file=None,
    ) -> None:
        proc = self._ytdlp_proc
        assert proc is not None and proc.stdout is not None
        part_path: Path | None = existing_part
        cache_file = existing_file
        completed_cleanly = False
        if cache_file is None and cache_path is not None and self.start_sec < 0.1:
            def _open_part():
                settings.ensure_dirs()
                p = cache_path.with_suffix(f".part.{id(self)}")
                return p, open(p, "wb")

            try:
                part_path, cache_file = await asyncio.to_thread(_open_part)
            except OSError:
                cache_file = None
                part_path = None
        try:
            while not self._closed:
                while self._pipe_active and self._raw_bytes >= MAX_RAW_BUFFER_BYTES and not self._closed:
                    self._raw_space.clear()
                    await self._raw_space.wait()
                if self._closed:
                    break
                chunk = await asyncio.wait_for(
                    proc.stdout.read(65536),
                    timeout=PIPE_READ_TIMEOUT_SEC,
                )
                if not chunk:
                    # Let FFmpeg finish right away; EOF alone does not prove the download succeeded
                    self._raw_done = True
                    self._raw_ready.set()
                    returncode = await asyncio.wait_for(proc.wait(), timeout=PIPE_READ_TIMEOUT_SEC)
                    completed_cleanly = returncode == 0 and cache_file is not None
                    break
                if cache_file is not None:
                    try:
                        await asyncio.to_thread(cache_file.write, chunk)
                    except OSError:
                        try:
                            await asyncio.to_thread(cache_file.close)
                        except OSError:
                            pass
                        cache_file = None
                if not self._pipe_stopped:
                    self._raw_chunks.append(chunk)
                    self._raw_bytes += len(chunk)
                    self._raw_ready.set()
                elif cache_file is None:
                    # Neither FFmpeg pipe nor cache file wants more data — stop reading
                    break
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            if not self._raw_done:  # a slow exit after EOF only means "do not cache"
                self.failed = True
                self.error = "Upstream audio download timed out"
                logger.warning("Upstream download timeout for %s", self.item.track.title)
        except asyncio.CancelledError:
            pass
        finally:
            self._raw_done = True
            self._raw_ready.set()
            self._raw_space.set()
            if cache_file is not None:
                try:
                    await asyncio.to_thread(cache_file.close)
                except OSError:
                    pass
            if part_path is not None and cache_path is not None:
                saved = await asyncio.to_thread(_finalize_cached_file, part_path, cache_path, completed_cleanly)
                if saved:
                    asyncio.get_running_loop().run_in_executor(None, _prune_audio_cache)
                if saved and not self._closed:
                    self._measure_in_background(cache_path)
            elif part_path is not None:
                await asyncio.to_thread(_finalize_cached_file, part_path, part_path, False)

    async def _feed_ffmpeg(self) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        idx = 0
        self._pipe_active = True
        try:
            while not self._closed:
                while idx < len(self._raw_chunks):
                    chunk = self._raw_chunks[idx]
                    self._raw_chunks[idx] = b""  # release RAM as FFmpeg consumes it
                    idx += 1
                    self._raw_bytes = max(0, self._raw_bytes - len(chunk))
                    if self._raw_bytes < MAX_RAW_BUFFER_BYTES // 2:
                        self._raw_space.set()
                    self._proc.stdin.write(chunk)
                    # No timeout on drain(): FFmpeg naturally pauses stdin while the 30s PCM cushion is full
                    await self._proc.stdin.drain()
                if self._raw_done:
                    break
                self._raw_ready.clear()
                if idx >= len(self._raw_chunks) and not self._raw_done:
                    await self._raw_ready.wait()
        except (asyncio.CancelledError, BrokenPipeError, ConnectionResetError):
            pass
        finally:
            self._pipe_active = False
            self._pipe_stopped = True
            self._raw_chunks.clear()
            self._raw_bytes = 0
            self._raw_space.set()
            try:
                self._proc.stdin.close()
            except Exception:
                pass

    async def _pump(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        buf = bytearray()
        try:
            while not self._closed:
                chunk = await self._proc.stdout.read(FRAME_BYTES * 8)
                if not chunk:
                    break
                buf.extend(chunk)
                while len(buf) >= FRAME_BYTES:
                    frame_bytes = bytes(buf[:FRAME_BYTES])
                    del buf[:FRAME_BYTES]
                    frame = np.frombuffer(frame_bytes, dtype=np.int16).copy()
                    await self._frames.put(frame)
                    self.frames_enqueued += 1
            if buf and not self._closed:
                padded = bytes(buf) + b"\x00" * (FRAME_BYTES - len(buf))
                await self._frames.put(np.frombuffer(padded, dtype=np.int16).copy())
                self.frames_enqueued += 1
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            self.failed = True
            self.error = str(exc)
            logger.warning("Deck pump error for %s: %s", self.item.track.title, exc)
        finally:
            self.eof = True
            try:
                self._frames.put_nowait(None)
            except asyncio.QueueFull:
                pass

    def read_frame_nowait(self) -> tuple[np.ndarray, bool]:
        """Return (frame, finished). Non-blocking; trips EOF if mid-track stalls >8s."""
        try:
            item = self._frames.get_nowait()
        except asyncio.QueueEmpty:
            if self.eof or self.failed:
                return SILENCE_FRAME, True
            self.empty_reads += 1
            if self.empty_reads == 3:
                now = time.monotonic()
                if now - self._last_underrun_log >= 5.0:
                    self._last_underrun_log = now
                    logger.warning(
                        "Audio deck underrun for %s (frames_read=%d, enqueued=%d)",
                        self.item.track.title,
                        self.frames_read,
                        self.frames_enqueued,
                    )
            if self.empty_reads >= STALL_EMPTY_FRAME_LIMIT:
                self.failed = True
                self.error = "Track stalled mid-playback"
                logger.warning("Mid-track stall detected for %s — advancing", self.item.track.title)
                return SILENCE_FRAME, True
            return SILENCE_FRAME, False

        if item is None:
            return SILENCE_FRAME, True
        self.empty_reads = 0
        self.frames_read += 1
        return item, False

    async def wait_ready(self, timeout: float = 15.0) -> bool:
        """Wait until genuine PCM audio frames are buffered (never fooled by EOF sentinel)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._closed or self.failed:
                return False
            if self.frames_enqueued >= 15:  # 300ms of real audio
                return True
            if self.eof:
                return self.frames_enqueued > 0
            await asyncio.sleep(0.05)
        return self.frames_enqueued > 0

    def close_nowait(self) -> asyncio.Task[None]:
        """Kill decoder & yt-dlp immediately and reap in background so mixer never stalls on SIGTERM."""
        self._closed = True
        dl_task = self._download_task
        measure_tasks = list(self._measure_tasks)
        self._measure_tasks.clear()
        for t in (self._download_task, self._pipe_task, self._reader_task, self._stderr_task, *measure_tasks):
            if t and not t.done():
                t.cancel()
        procs = [p for p in (self._ytdlp_proc, self._proc) if p is not None]
        self._ytdlp_proc = None
        self._proc = None

        async def _reap() -> None:
            for proc in procs:
                if proc.returncode is None:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
                    except Exception:
                        pass
            if dl_task is not None and not dl_task.done():
                try:
                    await asyncio.wait_for(dl_task, timeout=1.0)
                except (asyncio.CancelledError, Exception):
                    pass
            if self._work_dir is not None:
                self._work_dir.cleanup()
            # Cancelled measurements must finish before the loop closes, or asyncio waits forever on their FFmpeg
            if measure_tasks:
                await asyncio.wait(measure_tasks, timeout=2.0)

        return asyncio.create_task(_reap())

    async def close(self) -> None:
        await self.close_nowait()


class StreamBroadcaster:
    """
    Non-blocking dual output publisher:
    1) Built-in HTTP MP3 stream (independent bounded writer queue + auto-restart)
    2) MediaMTX RTSP Opus (WebRTC/WHEP) + AAC (iOS LL-HLS) when enabled (independent bounded queue + auto-restart)
    """

    def __init__(self, room_code: str) -> None:
        self.room_code = room_code.lower()
        self._mp3_proc: asyncio.subprocess.Process | None = None
        self._mp3_reader: asyncio.Task[None] | None = None
        self._mp3_writer: asyncio.Task[None] | None = None
        self._mp3_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=25)

        self._mtx_proc: asyncio.subprocess.Process | None = None
        self._mtx_writer: asyncio.Task[None] | None = None
        self._mtx_stderr: asyncio.Task[None] | None = None
        self._mtx_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=25)
        self._mtx_started_at: float = 0.0

        self._subscribers: set[asyncio.Queue[bytes]] = set()
        self._mp3_idle_task: asyncio.Task[None] | None = None
        self._last_drop_log: dict[str, float] = {}
        self._running = False

    @property
    def rtc_path(self) -> str:
        return f"party-{self.room_code}-rtc"

    @property
    def hls_path(self) -> str:
        return f"party-{self.room_code}-hls"

    @property
    def listener_count(self) -> int:
        return len(self._subscribers)

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._mp3_writer = asyncio.create_task(self._mp3_writer_loop())

    def ensure_mediamtx_started(self) -> None:
        """Lazily start the MediaMTX dual-codec FFmpeg publisher only when a room is actually used."""
        if not settings.enable_mediamtx or not self._running:
            return
        if self._mtx_writer is None or self._mtx_writer.done():
            self._mtx_started_at = time.monotonic()
            self._mtx_writer = asyncio.create_task(self._mtx_writer_loop())

    def mtx_is_warming_up(self) -> bool:
        """Return True while MediaMTX RTSP publisher is starting or freshly registering streams."""
        if not settings.enable_mediamtx or not self._running:
            return False
        if self._mtx_proc is None or self._mtx_proc.returncode is not None:
            return True
        return (time.monotonic() - self._mtx_started_at) < 4.5

    def push_pcm_nowait(self, pcm_bytes: bytes) -> None:
        """Enqueue a 20ms PCM frame without ever blocking the master mixer clock."""
        if self._subscribers:
            self._enqueue_drop_oldest(self._mp3_queue, pcm_bytes, "mp3_pcm")
        if settings.enable_mediamtx and self._mtx_writer is not None and not self._mtx_writer.done():
            self._enqueue_drop_oldest(self._mtx_queue, pcm_bytes, "mtx_pcm")

    def _enqueue_drop_oldest(self, q: asyncio.Queue[bytes], data: bytes, label: str = "queue") -> None:
        if q.full():
            try:
                q.get_nowait()
                now = time.monotonic()
                if now - self._last_drop_log.get(label, 0.0) >= 5.0:
                    self._last_drop_log[label] = now
                    logger.warning("Broadcaster dropped frame in room %s (%s full)", self.room_code, label)
            except asyncio.QueueEmpty:
                pass
        try:
            q.put_nowait(data)
        except asyncio.QueueFull:
            pass

    async def _spawn_mp3_encoder(self) -> asyncio.subprocess.Process:
        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-probesize", "32", "-analyzeduration", "0",
            "-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS), "-i", "pipe:0",
            "-c:a", "libmp3lame", "-b:a", "192k", "-flush_packets", "1",
            "-f", "mp3", "pipe:1",
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        self._mp3_proc = proc
        if self._mp3_reader and not self._mp3_reader.done():
            self._mp3_reader.cancel()
        self._mp3_reader = asyncio.create_task(self._read_mp3_loop(proc))
        return proc

    async def _read_mp3_loop(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None
        try:
            while self._running:
                chunk = await proc.stdout.read(4096)
                if not chunk:
                    break
                for q in list(self._subscribers):
                    self._enqueue_drop_oldest(q, chunk, "mp3_client")
        except asyncio.CancelledError:
            pass

    async def _mp3_writer_loop(self) -> None:
        try:
            while self._running:
                pcm = await self._mp3_queue.get()
                if self._mp3_proc is None or self._mp3_proc.returncode is not None:
                    try:
                        await self._spawn_mp3_encoder()
                    except Exception as exc:
                        logger.warning("MP3 encoder spawn failed: %s", exc)
                        await asyncio.sleep(1.0)
                        continue
                proc = self._mp3_proc
                if proc and proc.stdin and proc.returncode is None:
                    try:
                        proc.stdin.write(pcm)
                        await asyncio.wait_for(proc.stdin.drain(), timeout=1.0)
                    except Exception:
                        await self._kill_proc(proc)
                        if self._mp3_proc is proc:
                            self._mp3_proc = None
        except asyncio.CancelledError:
            pass

    async def _drain_stderr_log(self, proc: asyncio.subprocess.Process, label: str) -> None:
        if not proc.stderr:
            return
        try:
            while self._running:
                line = await proc.stderr.readline()
                if not line:
                    break
                logger.warning("[%s] %s", label, line.decode("utf-8", "replace").strip()[:300])
        except asyncio.CancelledError:
            pass

    async def _spawn_mtx_publisher(self) -> asyncio.subprocess.Process:
        base = settings.mediamtx_rtsp_url.rstrip("/")
        rtc_url = f"{base}/{self.rtc_path}"
        hls_url = f"{base}/{self.hls_path}"
        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "warning",
            "-probesize", "32", "-analyzeduration", "0",
            "-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS), "-i", "pipe:0",
            "-map", "0:a", "-c:a", "libopus", "-b:a", "160k", "-application", "audio",
            "-frame_duration", "20", "-rtsp_transport", "tcp", "-f", "rtsp", rtc_url,
            "-map", "0:a", "-c:a", "aac", "-b:a", "192k",
            "-rtsp_transport", "tcp", "-f", "rtsp", hls_url,
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        self._mtx_proc = proc
        self._mtx_started_at = time.monotonic()
        if self._mtx_stderr and not self._mtx_stderr.done():
            self._mtx_stderr.cancel()
        self._mtx_stderr = asyncio.create_task(self._drain_stderr_log(proc, f"mtx:{self.room_code}"))
        logger.info("Started MediaMTX dual publisher for room %s", self.room_code)
        return proc

    async def _mtx_writer_loop(self) -> None:
        last_attempt = 0.0
        try:
            while self._running:
                pcm = await self._mtx_queue.get()
                if self._mtx_proc is None or self._mtx_proc.returncode is not None:
                    now = time.monotonic()
                    if now - last_attempt < 3.0:
                        continue
                    last_attempt = now
                    try:
                        await self._spawn_mtx_publisher()
                    except Exception as exc:
                        logger.warning("MediaMTX publisher spawn failed: %s", exc)
                        continue
                proc = self._mtx_proc
                if proc and proc.stdin and proc.returncode is None:
                    try:
                        proc.stdin.write(pcm)
                        await asyncio.wait_for(proc.stdin.drain(), timeout=1.0)
                    except Exception:
                        await self._kill_proc(proc)
                        self._mtx_proc = None
        except asyncio.CancelledError:
            pass

    @staticmethod
    async def _kill_proc(proc: asyncio.subprocess.Process | None) -> None:
        if not proc:
            return
        if proc.returncode is None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception:
                pass

    def subscribe_mp3(self) -> asyncio.Queue[bytes | None]:
        if len(self._subscribers) >= MAX_MP3_SUBSCRIBERS:
            raise RuntimeError("Too many audio listeners in this room")
        q: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=128)
        if self._mp3_idle_task:
            self._mp3_idle_task.cancel()
            self._mp3_idle_task = None
        if not self._subscribers:
            while not self._mp3_queue.empty():  # never replay audio from before the idle gap
                self._mp3_queue.get_nowait()
        self._subscribers.add(q)
        return q

    def unsubscribe_mp3(self, q: asyncio.Queue[bytes | None]) -> None:
        self._subscribers.discard(q)
        if not self._subscribers and self._running:
            if self._mp3_idle_task:
                self._mp3_idle_task.cancel()
            self._mp3_idle_task = asyncio.create_task(self._stop_idle_mp3_encoder())

    async def _stop_idle_mp3_encoder(self) -> None:
        await asyncio.sleep(MP3_ENCODER_IDLE_SEC)
        # Detach before awaiting so a listener arriving now gets a fresh encoder
        proc, self._mp3_proc = self._mp3_proc, None
        self._mp3_idle_task = None
        await self._kill_proc(proc)

    async def stop(self) -> None:
        self._running = False
        # Unblock any open HTTP MP3 listeners so they disconnect cleanly
        for q in list(self._subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(None)
            except asyncio.QueueFull:
                pass
        to_await: list[asyncio.Task[object]] = []
        for task in (self._mp3_writer, self._mp3_reader, self._mp3_idle_task, self._mtx_writer, self._mtx_stderr):
            if task and not task.done():
                task.cancel()
                to_await.append(task)
        if to_await:
            await asyncio.gather(*to_await, return_exceptions=True)
        await self._kill_proc(self._mp3_proc)
        await self._kill_proc(self._mtx_proc)
        self._mp3_proc = None
        self._mtx_proc = None


class CrossfadeAudioEngine:
    """
    Serialized dual-deck real-time PCM crossfade mixer for one party room.
    - Deck mutations serialized under `_deck_lock` so preload/skip/remove/reorder cannot race
    - Removes promoted queue items by exact `queue_item_id` when starting playback/fade
    - Non-blocking encoder writers & state broadcast notifications
    """

    def __init__(
        self,
        room_code: str,
        peek_next_item: Callable[[], QueueItem | None],
        pop_item_by_id: Callable[[str], QueueItem | None],
        on_track_finished: Callable[[QueueItem], None],
        notify_state_change: Callable[[], None],
        source_resolver: SourceResolver | None = None,
        notify_tick: Callable[[], None] | None = None,
        notify_idle_check: Callable[[], None] | None = None,
        notify_bass: Callable[[float], None] | None = None,
        has_visual_viewers: Callable[[], bool] | None = None,
    ) -> None:
        self.room_code = room_code
        self._peek_next = peek_next_item
        self._pop_by_id = pop_item_by_id
        self._on_finished = on_track_finished
        self._notify_state = notify_state_change
        self._notify_tick = notify_tick or notify_state_change
        self._notify_idle_check = notify_idle_check
        self._notify_bass = notify_bass
        self._has_visual_viewers = has_visual_viewers
        self._resolver = source_resolver

        self.broadcaster = StreamBroadcaster(room_code)
        self.crossfade_sec: float = settings.default_crossfade_seconds
        self.volume: float = 1.0
        self.paused: bool = False

        self._deck_lock = asyncio.Lock()
        self._active: AudioDeck | None = None
        self._next_deck: AudioDeck | None = None
        self._next_item_id: str | None = None
        self._preload_task: asyncio.Task[None] | None = None
        self._bg_tasks: set[asyncio.Task[None]] = set()
        self._reap_tasks: set[asyncio.Task[None]] = set()

        self._fading: bool = False
        self._fade_frame: int = 0
        self._fade_total_frames: int = 1
        self._out_eof_during_fade: bool = False
        self._skip_in_flight: bool = False
        self._last_skip_at: float = 0.0
        self._pending_skip_item_id: str | None = None
        self._tail_silent_frames: int = 0
        self._loading_deck: AudioDeck | None = None  # deck the preload task is currently starting
        self._seek_deck: AudioDeck | None = None
        self._seek_fade_frame: int = 0
        self._seek_fade_total: int = max(1, int(SEEK_CROSSFADE_SEC * 1000 / FRAME_MS))
        self._seek_gen: int = 0
        self._seek_inflight_task: asyncio.Task[None] | None = None

        self._bass_lp: float = 0.0
        self._bass_peak: float = 0.08
        self._bass_frame_count: int = 0

        self._running: bool = False
        self._loop_task: asyncio.Task[None] | None = None
        self._last_broadcast_tick: float = 0.0
        self._last_idle_check: float = 0.0
        self._last_lag_log: float = 0.0

    def active_or_fading_items(self) -> list[QueueItem]:
        """Return both active and fading-in items so duplicate checks cover 0-50% crossfade window."""
        items: list[QueueItem] = []
        if self._active is not None:
            items.append(self._active.item)
        if self._fading and self._next_deck is not None:
            items.append(self._next_deck.item)
        return items

    def request_skip_item(self, item_id: str) -> None:
        """Queue a skip right after promotion if vote-skip hit threshold during 50-100% crossfade."""
        self._pending_skip_item_id = item_id

    def _track_task(self, task: asyncio.Task[None]) -> asyncio.Task[None]:
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    def _track_reap(self, task: asyncio.Task[None]) -> asyncio.Task[None]:
        self._reap_tasks.add(task)
        task.add_done_callback(self._reap_tasks.discard)
        return task

    def _clear_seek_deck_locked(self) -> None:
        if self._seek_deck is not None:
            self._track_reap(self._seek_deck.close_nowait())
            self._seek_deck = None
        self._seek_fade_frame = 0

    def status(self) -> PlaybackStatus:
        state = "idle"
        if self._active:
            state = "paused" if self.paused else "playing"
        elif self._preload_task and not self._preload_task.done():
            state = "loading"
        # Switch displayed track at the 50% crossfade midpoint (when incoming track takes over)
        shown = (
            self._next_deck
            if (self._fading and self._next_deck is not None and self._fade_frame >= self._fade_total_frames // 2)
            else self._active
        )
        return PlaybackStatus(
            state=state,  # type: ignore[arg-type]
            current_item=shown.item if shown else None,
            position_sec=round(shown.position_sec, 2) if shown else 0.0,
            duration_sec=round(shown.duration_sec, 1) if shown else 0.0,
            crossfade_sec=self.crossfade_sec,
            volume=self.volume,
            is_crossfading=self._fading,
            next_ready=self._next_deck is not None,
        )

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        await self.broadcaster.start()
        self._loop_task = asyncio.create_task(self._mixer_loop())

    async def stop(self) -> None:
        self._running = False
        to_await: list[asyncio.Task[None]] = []
        for t in (self._loop_task, self._preload_task, *list(self._bg_tasks)):
            if t and not t.done():
                t.cancel()
                to_await.append(t)
        if to_await:
            await asyncio.gather(*to_await, return_exceptions=True)
        if self._active:
            await self._active.close()
            self._active = None
        if self._next_deck:
            await self._next_deck.close()
            self._next_deck = None
        if self._seek_deck:
            await self._seek_deck.close()
            self._seek_deck = None
        await self.broadcaster.stop()
        if self._reap_tasks:
            await asyncio.gather(*list(self._reap_tasks), return_exceptions=True)

    def notify_queue_updated(self) -> None:
        """Schedule background queue reconciliation without blocking HTTP callers."""
        self._track_task(asyncio.create_task(self._reconcile_queue()))

    async def _reconcile_queue(self) -> None:
        async with self._deck_lock:
            peek = self._peek_next()
            # Discard pre-buffered deck if its queue item was removed or moved out of position 0
            if self._next_deck is not None and not self._fading:
                if peek is None or peek.queue_item_id != self._next_item_id:
                    self._track_reap(self._next_deck.close_nowait())
                    self._next_deck = None
                    self._next_item_id = None
                    self._notify_state()

            # Eagerly pre-buffer the next track immediately whenever there is one in the queue!
            # That makes Crossfade Skip instant (<50ms) instead of waiting 5s for yt-dlp!
            if peek is not None and self._next_deck is None and not self._fading:
                self._ensure_preload_locked()

    def _ensure_preload_locked(self) -> None:
        """Must be called with _deck_lock held."""
        if not self._running or self._next_deck is not None:
            return
        if self._preload_task and not self._preload_task.done():
            return
        if self._peek_next() is None:
            return
        self._preload_task = self._track_task(asyncio.create_task(self._preload_loop()))
        self._notify_state()

    def _has_time_to_preload(self) -> bool:
        if self._active is None or self._skip_in_flight:
            return False
        remaining = self._active.item.track.duration_sec - self._active.position_sec
        return remaining > PATIENT_PRELOAD_MIN_REMAINING_SEC

    def _hurry_preload(self) -> None:
        if self._loading_deck is not None:
            self._loading_deck.hurry()

    async def _preload_loop(self) -> None:
        """Load the current head of the queue; retry next items if one fails; auto-promote if idle."""
        try:
            while self._running:
                async with self._deck_lock:
                    if self._next_deck is not None:
                        if self._active is None:
                            self._promote_next_locked()
                        return
                    candidate = self._peek_next()
                    if candidate is None:
                        return
                    cand_id = candidate.queue_item_id

                # Load FFmpeg deck outside lock with automatic retries on transient glitches
                deck: AudioDeck | None = None
                ready = False
                for attempt in range(DECK_LOAD_MAX_ATTEMPTS):
                    if not self._running:
                        break
                    # Re-check queue head before retrying so removed tracks don't waste retries
                    async with self._deck_lock:
                        head = self._peek_next()
                        if head is None or head.queue_item_id != cand_id:
                            break
                    attempt_deck = AudioDeck(
                        candidate, resolver=self._resolver, patient=self._has_time_to_preload()
                    )
                    self._loading_deck = attempt_deck
                    try:
                        await attempt_deck.start()
                        if await attempt_deck.wait_ready(timeout=15.0):
                            deck = attempt_deck
                            ready = True
                            break
                        self._track_reap(attempt_deck.close_nowait())
                    except asyncio.CancelledError:
                        self._track_reap(attempt_deck.close_nowait())
                        raise
                    except Exception as exc:
                        logger.warning(
                            "Track load attempt %d/%d failed for %s: %s",
                            attempt + 1,
                            DECK_LOAD_MAX_ATTEMPTS,
                            candidate.track.title,
                            exc,
                        )
                        self._track_reap(attempt_deck.close_nowait())
                    if attempt + 1 < DECK_LOAD_MAX_ATTEMPTS:
                        await asyncio.sleep(0.8 * (attempt + 1))

                async with self._deck_lock:
                    current_head = self._peek_next()
                    if current_head is None or current_head.queue_item_id != cand_id:
                        if deck is not None:
                            self._track_reap(deck.close_nowait())
                        if current_head is not None:
                            continue
                        return

                    if not ready or deck is None:
                        dropped = self._pop_by_id(cand_id)
                        if dropped:
                            logger.warning("Dropped %r: no audio after %d attempts", dropped.track.title, DECK_LOAD_MAX_ATTEMPTS)
                            self._on_finished(dropped)
                        self._notify_state()
                        continue

                    self._next_deck = deck
                    self._next_item_id = cand_id
                    if self._active is None:
                        self._promote_next_locked()
                        # Immediately loop to eagerly pre-buffer the NEXT queued track so skips are instant (<50ms)!
                        if self._peek_next() is not None:
                            continue
                    else:
                        self._notify_state()
                    return
        except asyncio.CancelledError:
            pass
        finally:
            if self._preload_task is asyncio.current_task():
                self._preload_task = None
                self._loading_deck = None
            self._notify_state()

    def _promote_next_locked(self) -> None:
        """Promote `_next_deck` to `_active` and pop its exact queue item if still present."""
        self._clear_seek_deck_locked()
        old = self._active
        self._active = self._next_deck
        self._next_deck = None
        next_id = self._next_item_id
        self._next_item_id = None
        self._fading = False
        self._fade_frame = 0
        self._out_eof_during_fade = False
        self._tail_silent_frames = 0
        self.paused = False

        if self._active is not None:
            self.broadcaster.ensure_mediamtx_started()
        if next_id:
            self._pop_by_id(next_id)
        if old is not None:
            self._on_finished(old.item)
            self._track_reap(old.close_nowait())
        if (
            self._active is not None
            and self._pending_skip_item_id is not None
            and self._active.item.queue_item_id == self._pending_skip_item_id
        ):
            self._pending_skip_item_id = None
            self._track_task(asyncio.create_task(self.skip()))
            return
        # Immediately start pre-buffering the NEXT queued track so future skips are instant!
        if self._peek_next() is not None:
            self._ensure_preload_locked()
        self._notify_state()

    async def set_paused(self, paused: bool) -> None:
        self.paused = paused
        self._notify_state()

    async def set_crossfade(self, seconds: float) -> None:
        self.crossfade_sec = max(0.0, min(15.0, float(seconds)))
        self._notify_state()

    async def set_volume(self, volume: float) -> None:
        self.volume = max(0.0, min(1.0, float(volume)))
        self._notify_state()

    async def seek(self, position_sec: float) -> None:
        """Seek the currently playing track smoothly with a 250ms micro-crossfade (or instant while paused)."""
        async with self._deck_lock:
            if self._active is None or self._fading:
                return
            item = self._active.item
            dur = self._active.duration_sec
            target = max(0.0, float(position_sec))
            if dur > 2.0:
                target = min(target, max(0.0, dur - 2.0))
            self._seek_gen += 1
            my_gen = self._seek_gen
            prev_task = self._seek_inflight_task
            if prev_task is not None and not prev_task.done() and prev_task is not asyncio.current_task():
                prev_task.cancel()
            self._seek_inflight_task = asyncio.current_task()

        new_deck = AudioDeck(
            item,
            resolver=self._resolver,
            start_sec=target,
            trim_leading_silence=False,
        )
        try:
            await new_deck.start()
            ready = await new_deck.wait_ready(timeout=12.0)
            if not ready or my_gen != self._seek_gen:
                self._track_reap(new_deck.close_nowait())
                return
        except asyncio.CancelledError:
            self._track_reap(new_deck.close_nowait())
            return
        except Exception as exc:
            logger.warning("Seek failed for %s: %s", item.track.title, exc)
            self._track_reap(new_deck.close_nowait())
            return
        finally:
            if self._seek_inflight_task is asyncio.current_task():
                self._seek_inflight_task = None

        async with self._deck_lock:
            if (
                my_gen != self._seek_gen
                or self._active is None
                or self._fading
                or self._active.item.queue_item_id != item.queue_item_id
            ):
                self._track_reap(new_deck.close_nowait())
                return
            self._clear_seek_deck_locked()
            self._tail_silent_frames = 0
            if self.paused:
                old = self._active
                self._active = new_deck
                self._track_reap(old.close_nowait())
            else:
                self._seek_deck = new_deck
                self._seek_fade_frame = 0
            self._notify_state()

    async def skip(self) -> bool:
        """
        Crossfade smoothly (1.5s) into the next track.
        Debounced & serialized so rapid double-clicks NEVER skip two songs at once!
        Returns True if a skip/fade was actually triggered.
        """
        async with self._deck_lock:
            now = time.monotonic()
            cooldown = min(0.8, max(0.25, self.crossfade_sec))
            # Ignore duplicate skip presses while already crossfading, processing a skip, or right after a fade
            if self._fading or self._skip_in_flight or (now - self._last_skip_at) < cooldown:
                return False

            if self._active is None:
                if self._peek_next() is not None:
                    self._ensure_preload_locked()
                return False

            skip_target_id = self._active.item.queue_item_id
            self._skip_in_flight = True
            self._last_skip_at = now
            if self._next_deck is None and self._peek_next() is not None:
                self._ensure_preload_locked()
                self._hurry_preload()
                preload_task = self._preload_task
            else:
                preload_task = None

        try:
            if preload_task is not None and not preload_task.done():
                try:
                    await asyncio.wait_for(asyncio.shield(preload_task), timeout=15.0)
                except Exception:
                    pass

            async with self._deck_lock:
                self._clear_seek_deck_locked()
                if self._active is None:
                    if self._next_deck is not None:
                        self._promote_next_locked()
                        return True
                    elif self._peek_next() is not None:
                        self._ensure_preload_locked()
                    return False

                # If the active track already ended and promoted a new track while we waited for preload, don't double-skip
                if self._active.item.queue_item_id != skip_target_id:
                    return False

                if self._next_deck is not None and not self._fading:
                    if self._next_item_id:
                        self._pop_by_id(self._next_item_id)
                        self._next_item_id = None
                    fade_sec = min(SKIP_CROSSFADE_SEC, self.crossfade_sec) if self.crossfade_sec > 0 else 0.2
                    self._fading = True
                    self._fade_frame = 0
                    self._out_eof_during_fade = False
                    self._fade_total_frames = max(10, int(fade_sec * 1000 / FRAME_MS))
                    self.paused = False
                    self._notify_state()
                    return True
                elif not self._fading:
                    old = self._active
                    self._active = None
                    self._on_finished(old.item)
                    self._track_reap(old.close_nowait())
                    if self._peek_next() is not None:
                        self._ensure_preload_locked()
                    self._notify_state()
                    return True
                return False
        finally:
            self._skip_in_flight = False

    async def _mixer_loop(self) -> None:
        loop = asyncio.get_running_loop()
        next_tick = loop.time()
        frame_interval = FRAME_MS / 1000.0

        try:
            while self._running:
                now = loop.time()
                if now < next_tick:
                    await asyncio.sleep(next_tick - now)
                next_tick += frame_interval
                lag = loop.time() - next_tick
                if lag > 0.2:
                    if now - self._last_lag_log >= 5.0:
                        self._last_lag_log = now
                        logger.warning("Mixer loop lagged by %.0fms in room %s", lag * 1000.0, self.room_code)
                    next_tick = loop.time() + frame_interval

                try:
                    pcm_out = await self._step_frame()
                    self.broadcaster.push_pcm_nowait(pcm_out)
                except Exception as exc:
                    logger.exception("Mixer step error in room %s: %s", self.room_code, exc)
                    self.broadcaster.push_pcm_nowait(SILENCE_BYTES)

                if self._active and not self.paused and (now - self._last_broadcast_tick) >= 1.0:
                    self._last_broadcast_tick = now
                    self._notify_tick()
                elif self._notify_idle_check and (not self._active or self.paused) and (now - self._last_idle_check) >= 2.0:
                    self._last_idle_check = now
                    self._notify_idle_check()
        except asyncio.CancelledError:
            pass

    async def _step_frame(self) -> bytes:
        if self._active is None or self.paused:
            return SILENCE_BYTES

        rem = self._active.remaining_sec
        if (
            rem is not None
            and rem <= max(PREBUFFER_LEAD_SEC, self.crossfade_sec + 8.0)
            and self._next_deck is None
            and (self._preload_task is None or self._preload_task.done())
            and self._peek_next() is not None
        ):
            async with self._deck_lock:
                self._ensure_preload_locked()
            if self._active is None or self.paused:
                return SILENCE_BYTES

        # Start automatic equal-power crossfade when entering the tail window
        if (
            not self._fading
            and self.crossfade_sec > 0.2
            and rem is not None
            and rem <= self.crossfade_sec
            and self._next_deck is not None
        ):
            async with self._deck_lock:
                if self._active is not None and self._next_deck is not None and not self._fading:
                    self._clear_seek_deck_locked()
                    if self._next_item_id:
                        self._pop_by_id(self._next_item_id)
                        self._next_item_id = None
                    self._fading = True
                    self._fade_frame = 0
                    self._out_eof_during_fade = False
                    fade_sec = min(rem, self.crossfade_sec) if rem >= 0.25 else min(1.0, self.crossfade_sec)
                    self._fade_total_frames = max(10, int(fade_sec * 1000 / FRAME_MS))
                    self._notify_state()
            if self._active is None or self.paused:
                return SILENCE_BYTES

        if self._seek_deck is not None:
            finished_seek = self._seek_deck
            out_f, _ = self._active.read_frame_nowait()
            in_f, _ = finished_seek.read_frame_nowait()
            denom = max(1, self._seek_fade_total)
            mixed = equal_power_mix(
                out_f,
                in_f,
                self._seek_fade_frame / denom,
                volume=self.volume,
                progress_end=(self._seek_fade_frame + 1) / denom,
            )
            self._seek_fade_frame += 1
            if self._seek_fade_frame >= self._seek_fade_total:
                async with self._deck_lock:
                    if self._seek_deck is finished_seek:
                        old = self._active
                        self._active = self._seek_deck
                        self._seek_deck = None
                        self._seek_fade_frame = 0
                        if old:
                            self._track_reap(old.close_nowait())
                        self._notify_state()
            self._emit_bass_if_needed(mixed)
            return mixed.tobytes()

        if self._fading and self._next_deck is not None:
            if self._out_eof_during_fade:
                out_f, out_eof = SILENCE_FRAME, True
            else:
                out_f, out_eof = self._active.read_frame_nowait()
            in_f, in_eof = self._next_deck.read_frame_nowait()
            if in_eof and not out_eof:
                # Incoming deck died mid-fade — abort cleanly so active track keeps playing
                async with self._deck_lock:
                    bad = self._next_deck
                    self._next_deck = None
                    self._next_item_id = None
                    self._fading = False
                    self._fade_frame = 0
                    self._out_eof_during_fade = False
                    if bad:
                        self._track_reap(bad.close_nowait())
                    if self._peek_next() is not None:
                        self._ensure_preload_locked()
                    self._notify_state()
                out_mixed = self._apply_volume(out_f)
                self._emit_bass_if_needed(out_mixed)
                return out_mixed.tobytes()
            if out_eof and not self._out_eof_during_fade:
                self._out_eof_during_fade = True
                # Clamp remaining fade to at most 200ms so incoming gain ramps up smoothly instead of jumping
                self._fade_total_frames = min(self._fade_total_frames, self._fade_frame + 10)
            denom = max(1, self._fade_total_frames)
            mixed = equal_power_mix(
                out_f,
                in_f,
                self._fade_frame / denom,
                volume=self.volume,
                progress_end=(self._fade_frame + 1) / denom,
            )
            self._fade_frame += 1
            if self._fade_frame == self._fade_total_frames // 2:
                self._notify_state()
            if self._fade_frame >= self._fade_total_frames or (out_eof and in_eof):
                async with self._deck_lock:
                    if self._fading and self._next_deck is not None:
                        self._promote_next_locked()
            self._emit_bass_if_needed(mixed)
            return mixed.tobytes()

        frame, eof = self._active.read_frame_nowait()
        # Real-time trailing silence trimming: if the track goes quiet during its final 25s
        # and the next track is already buffered, jump straight into the crossfade!
        if (
            not eof
            and not self._fading
            and self.crossfade_sec > 0.2
            and rem is not None
            and rem <= TAIL_SILENCE_WINDOW_SEC
            and self._active.position_sec > 15.0
            and self._next_deck is not None
        ):
            rms = float(np.sqrt(np.mean(frame.astype(np.float32) ** 2)))
            if rms < TAIL_SILENCE_RMS_THRESHOLD:
                self._tail_silent_frames += 1
            else:
                self._tail_silent_frames = 0
            if self._tail_silent_frames >= TAIL_SILENCE_TRIGGER_FRAMES:
                async with self._deck_lock:
                    if self._active is not None and self._next_deck is not None and not self._fading:
                        self._clear_seek_deck_locked()
                        if self._next_item_id:
                            self._pop_by_id(self._next_item_id)
                            self._next_item_id = None
                        self._fading = True
                        self._fade_frame = 0
                        self._out_eof_during_fade = False
                        self._fade_total_frames = max(
                            10, int(min(1.8, self.crossfade_sec) * 1000 / FRAME_MS)
                        )
                        self._tail_silent_frames = 0
                        self._notify_state()
                if self._active is None or self.paused:
                    return SILENCE_BYTES
        else:
            self._tail_silent_frames = 0
        if eof:
            async with self._deck_lock:
                self._clear_seek_deck_locked()
                if self._next_deck is not None:
                    self._promote_next_locked()
                    if self._active:
                        f2, _ = self._active.read_frame_nowait()
                        out_f2 = self._apply_volume(f2)
                        self._emit_bass_if_needed(out_f2)
                        return out_f2.tobytes()
                    return SILENCE_BYTES
                old = self._active
                self._active = None
                if old:
                    self._on_finished(old.item)
                    self._track_reap(old.close_nowait())
                if self._peek_next() is not None:
                    self._ensure_preload_locked()
                    self._hurry_preload()
                self._notify_state()
            return SILENCE_BYTES

        out_frame = self._apply_volume(frame)
        self._emit_bass_if_needed(out_frame)
        return out_frame.tobytes()

    def _emit_bass_if_needed(self, frame: np.ndarray) -> None:
        if not self._notify_bass or not self._has_visual_viewers or not self._has_visual_viewers():
            return
        # 1-pole low-pass ~110Hz on decimated mono stream (120 samples @ 6 kHz), emitting every 4 frames (~12.5 Hz)
        mono = frame.reshape(SAMPLES_PER_FRAME, CHANNELS)[::8].mean(axis=1).astype(np.float32) * (1.0 / 32768.0)
        lp = self._bass_lp
        alpha = 0.11
        sq_sum = 0.0
        for s in mono.tolist():
            lp += alpha * (s - lp)
            sq_sum += lp * lp
        self._bass_lp = lp
        rms = math.sqrt(sq_sum / max(1, mono.size))
        self._bass_peak = max(0.06, self._bass_peak * 0.992, rms)
        self._bass_frame_count += 1
        if self._bass_frame_count >= 4:
            self._bass_frame_count = 0
            level = max(0.0, min(1.0, (rms / self._bass_peak) ** 1.35))
            self._notify_bass(round(level, 3))

    def _apply_volume(self, frame: np.ndarray) -> np.ndarray:
        scaled = frame.astype(np.float32) * max(0.0, min(1.0, self.volume))
        scaled = soft_limit_float32(scaled)
        np.clip(scaled, -32768.0, 32767.0, out=scaled)
        return scaled.astype(np.int16)
