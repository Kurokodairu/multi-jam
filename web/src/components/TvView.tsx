import { useEffect, useRef, useState } from "react";
import { QRCodeSVG } from "qrcode.react";
import { Activity, Disc3, Headphones, Loader2, Maximize2, Mic2, Minimize2, SkipForward, Volume2, WifiOff } from "lucide-react";
import type { LyricsResponse, RoomMessage, RoomState, Track } from "../types";
import { api, formatTime } from "../lib/api";
import { ActiveTransport, PartyAudioReceiver, ScreenWakeLock, isSupersededError } from "../lib/audioPlayer";
import { paletteToStyle, useArtworkTheme } from "../lib/artworkTheme";
import { PositionStore, usePosition, usePositionStore } from "../lib/position";
import { TvLyrics } from "./TvLyrics";

interface Props {
  roomCode: string;
  initialRoom?: RoomState | null;
  onExit: (latestRoom?: RoomState | null) => void;
}

function sourceDotColor(source: Track["source"]): string {
  if (source === "spotify") return "#1ed760";
  if (source === "soundcloud") return "#ff5500";
  return "#ff3333";
}

function sourceName(source: Track["source"]): string {
  if (source === "spotify") return "Spotify";
  if (source === "soundcloud") return "SoundCloud";
  return "YT Music";
}

/** Re-renders on every playback tick so the rest of the TV view doesn't have to. */
function TvProgress({ position, durationSec }: { position: PositionStore; durationSec: number }) {
  const positionSec = usePosition(position) || 0;
  const shown = durationSec > 0 ? Math.min(durationSec, positionSec) : positionSec;
  const remaining = Math.max(0, durationSec - shown);
  const pct = durationSec > 0 ? (shown / durationSec) * 100 : 0;
  return (
    <div className="space-y-2">
      <div className="h-1.5 w-full rounded-full bg-white/18 overflow-hidden">
        <div
          className="h-full rounded-full transition-all duration-500 ease-linear"
          style={{
            width: `${pct}%`,
            backgroundColor: "var(--acc)",
          }}
        />
      </div>
      <div className="flex justify-between font-mono tabular-nums text-xs sm:text-sm text-white/60">
        <span>{formatTime(shown)}</span>
        <span>{durationSec > 0 ? `-${formatTime(remaining)}` : "--:--"}</span>
      </div>
    </div>
  );
}

export function TvView({ roomCode, initialRoom, onExit }: Props) {
  const [room, setRoom] = useState<RoomState | null>(initialRoom || null);
  const position = usePositionStore(initialRoom?.playback.position_sec);
  const showRoom = (next: RoomState) => {
    position.set(next.playback.position_sec);
    setRoom(next);
  };
  const [error, setError] = useState<string | null>(null);
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const receiverRef = useRef<PartyAudioReceiver | null>(null);
  const [listening, setListening] = useState(false);
  const [connecting, setConnecting] = useState(false);
  const [transport, setTransport] = useState<ActiveTransport>("off");
  const [wsConnected, setWsConnected] = useState(false);
  const [audioError, setAudioError] = useState<string | null>(null);
  const [isFullscreen, setIsFullscreen] = useState(false);
  const [upNextOverflows, setUpNextOverflows] = useState(false);
  const [showLyrics, setShowLyrics] = useState(true);
  const [reactiveVisuals, setReactiveVisuals] = useState(true);
  const [lyricsState, setLyricsState] = useState<{ trackKey: string; data: LyricsResponse } | null>(null);
  const lyricsCacheRef = useRef<Map<string, LyricsResponse>>(new Map());
  const listeningRef = useRef(false);
  const connectingRef = useRef(false);
  const roomRef = useRef<RoomState | null>(null);
  const transportRef = useRef<ActiveTransport>("off");
  const retryTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const audioErrorTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const audioRetryAttemptRef = useRef(0);
  const upNextScrollRef = useRef<HTMLDivElement | null>(null);
  const wsUpdatedRef = useRef(false);
  const wakeLockRef = useRef<ScreenWakeLock | null>(null);
  const glowLayerRef = useRef<HTMLDivElement | null>(null);
  const artworkBoxRef = useRef<HTMLDivElement | null>(null);
  const bassRingRef = useRef<Array<{ t: number; b: number }>>([]);
  const onExitRef = useRef(onExit);
  const toggleTvAudioRef = useRef<() => Promise<void>>(async () => {});
  listeningRef.current = listening;
  connectingRef.current = connecting;
  roomRef.current = room;
  transportRef.current = transport;
  onExitRef.current = onExit;

  const getLatencyMs = (): number => {
    const curTransport = transportRef.current;
    if (curTransport === "webrtc") {
      return receiverRef.current?.getWebRtcLatencyMs() ?? 200;
    }
    if (curTransport === "hls") {
      const hlsLat = receiverRef.current?.getHlsLatencyMs();
      if (hlsLat !== null && hlsLat !== undefined) {
        return Math.max(400, Math.min(8000, hlsLat + 300));
      }
      const el = audioRef.current;
      if (el && el.buffered.length > 0 && Number.isFinite(el.currentTime)) {
        const bufferedAhead = el.buffered.end(el.buffered.length - 1) - el.currentTime;
        if (bufferedAhead > 0 && bufferedAhead < 10) {
          return Math.round(bufferedAhead * 1000 + 800);
        }
      }
      return 1800;
    }
    if (curTransport === "mp3") {
      const el = audioRef.current;
      if (el && el.buffered.length > 0 && Number.isFinite(el.currentTime)) {
        const bufferedAhead = el.buffered.end(el.buffered.length - 1) - el.currentTime;
        if (bufferedAhead > 0 && bufferedAhead < 10) {
          return Math.round(Math.max(0.4, bufferedAhead) * 1000 + 500);
        }
      }
      return 2400;
    }
    return roomRef.current?.stream_endpoints.whep ? 220 : 2400;
  };

  const current = room?.playback.current_item || null;
  const palette = useArtworkTheme(current?.track.artwork_url);
  const queueSignature = room ? room.queue.map((q) => q.queue_item_id).join(",") : "";
  const currentTrackKey = current
    ? `${current.queue_item_id}:${current.track.playback_id || current.track.id}`
    : "";
  const nextCandidate = room?.queue[0]?.track || room?.fallback?.next_track || null;
  const nextTrackKey = nextCandidate
    ? `${nextCandidate.playback_id || nextCandidate.id}:${nextCandidate.title}`
    : "";

  // Keep muted TV stage displays awake too
  useEffect(() => {
    const wl = new ScreenWakeLock();
    wakeLockRef.current = wl;
    void wl.acquire();
    return () => {
      wl.release();
      wakeLockRef.current = null;
      if (audioErrorTimerRef.current) clearTimeout(audioErrorTimerRef.current);
    };
  }, []);

  // Sub-bass reactive OLED glow & subtle cover pulse (direct DOM mutation — zero React re-renders)
  const isPlaying = room?.playback.state === "playing";
  useEffect(() => {
    if (!reactiveVisuals || !isPlaying) {
      if (glowLayerRef.current) glowLayerRef.current.style.opacity = "0.68";
      if (artworkBoxRef.current) {
        artworkBoxRef.current.style.transform = "scale(1)";
        artworkBoxRef.current.style.boxShadow =
          "0 28px 60px rgba(0, 0, 0, 0.72), 0 0 48px var(--glow-2)";
      }
      return;
    }

    let rafId = 0;
    let smoothed = 0;
    let lastTs = performance.now();

    const step = (now: number) => {
      const dt = Math.min(0.05, Math.max(0.001, (now - lastTs) / 1000));
      lastTs = now;
      const targetTime = now - getLatencyMs();
      const ring = bassRingRef.current;
      let sample = 0;
      if (ring.length > 0) {
        // Find most recent telemetry sample at or before the delayed playback time
        for (let i = ring.length - 1; i >= 0; i--) {
          if (ring[i].t <= targetTime) {
            sample = ring[i].b;
            break;
          }
        }
        // Trim samples older than 12s
        const cutoff = now - 12000;
        while (ring.length > 0 && ring[0].t < cutoff) ring.shift();
      }
      const rate = sample > smoothed ? 18 : 6;
      smoothed += (sample - smoothed) * Math.min(1, dt * rate);

      if (glowLayerRef.current) {
        glowLayerRef.current.style.opacity = (0.58 + smoothed * 0.3).toFixed(3);
      }
      if (artworkBoxRef.current) {
        const s = 1 + smoothed * 0.028;
        const spread = Math.round(44 + smoothed * 38);
        artworkBoxRef.current.style.transform = `scale(${s.toFixed(4)})`;
        artworkBoxRef.current.style.boxShadow = `0 28px 60px rgba(0, 0, 0, 0.72), 0 0 ${spread}px var(--glow-1)`;
      }
      rafId = requestAnimationFrame(step);
    };

    rafId = requestAnimationFrame(step);
    return () => {
      cancelAnimationFrame(rafId);
    };
  }, [reactiveVisuals, isPlaying, currentTrackKey]);

  // Track fullscreen state
  useEffect(() => {
    const onFsChange = () => setIsFullscreen(Boolean(document.fullscreenElement));
    document.addEventListener("fullscreenchange", onFsChange);
    return () => document.removeEventListener("fullscreenchange", onFsChange);
  }, []);

  // Prefetch lyrics for the next queued track OR Auto-DJ next_track so crossfades have zero delay
  useEffect(() => {
    if (!nextCandidate) return;
    const cacheKey = `${nextCandidate.playback_id || nextCandidate.id}:${nextCandidate.title}`;
    if (lyricsCacheRef.current.has(cacheKey)) return;
    const ctrl = new AbortController();
    const videoId =
      nextCandidate.playback_source === "ytmusic" ? nextCandidate.playback_id : null;
    api
      .getLyrics(
        {
          title: nextCandidate.title,
          artist: nextCandidate.artist,
          duration: nextCandidate.duration_sec || 0,
          videoId,
        },
        ctrl.signal
      )
      .then((res) => {
        if (!ctrl.signal.aborted) {
          if (lyricsCacheRef.current.size > 40) lyricsCacheRef.current.clear();
          lyricsCacheRef.current.set(cacheKey, res);
        }
      })
      .catch(() => {});
    return () => ctrl.abort();
  }, [nextTrackKey]);

  // Fetch synced lyrics whenever the active track changes (instant hit if prefetched)
  useEffect(() => {
    if (!current || !currentTrackKey) {
      setLyricsState(null);
      return;
    }
    const cacheKey = `${current.track.playback_id || current.track.id}:${current.track.title}`;
    const cached = lyricsCacheRef.current.get(cacheKey);
    if (cached) {
      setLyricsState({ trackKey: currentTrackKey, data: cached });
      return;
    }
    const ctrl = new AbortController();
    setLyricsState(null);
    const videoId =
      current.track.playback_source === "ytmusic" ? current.track.playback_id : null;
    api
      .getLyrics(
        {
          title: current.track.title,
          artist: current.track.artist,
          duration: room?.playback.duration_sec || current.track.duration_sec || 0,
          videoId,
        },
        ctrl.signal
      )
      .then((res) => {
        if (!ctrl.signal.aborted) {
          lyricsCacheRef.current.set(cacheKey, res);
          setLyricsState({ trackKey: currentTrackKey, data: res });
        }
      })
      .catch(() => {
        if (!ctrl.signal.aborted) setLyricsState(null);
      });
    return () => ctrl.abort();
  }, [currentTrackKey]);

  // Auto-scroll Up Next on TV using ResizeObserver (no 4s idle polling)
  useEffect(() => {
    const el = upNextScrollRef.current;
    if (!el) {
      setUpNextOverflows(false);
      return;
    }
    el.scrollTop = 0;

    let cancelled = false;
    let rafId = 0;
    let timerId: ReturnType<typeof setTimeout> | null = null;
    let running = false;

    const clearTimers = () => {
      if (timerId) {
        clearTimeout(timerId);
        timerId = null;
      }
      if (rafId) {
        cancelAnimationFrame(rafId);
        rafId = 0;
      }
      running = false;
    };

    const wait = (ms: number, fn: () => void) => {
      if (cancelled) return;
      timerId = setTimeout(() => {
        if (!cancelled) fn();
      }, ms);
    };

    const animateScroll = (target: number, pxPerSec: number, onDone: () => void) => {
      const start = el.scrollTop;
      const dist = target - start;
      if (Math.abs(dist) < 2) {
        el.scrollTop = target;
        onDone();
        return;
      }
      const durationMs = Math.max(600, (Math.abs(dist) / pxPerSec) * 1000);
      const t0 = performance.now();

      const step = (now: number) => {
        if (cancelled) return;
        const p = Math.min(1, (now - t0) / durationMs);
        const eased = p < 0.5 ? 4 * p * p * p : 1 - Math.pow(-2 * p + 2, 3) / 2;
        el.scrollTop = start + dist * eased;
        if (p < 1) {
          rafId = requestAnimationFrame(step);
        } else {
          onDone();
        }
      };
      rafId = requestAnimationFrame(step);
    };

    const runCycle = () => {
      if (cancelled) return;
      const maxScroll = el.scrollHeight - el.clientHeight;
      setUpNextOverflows(maxScroll > 4);
      if (maxScroll <= 4) {
        running = false;
        return;
      }
      running = true;
      wait(10000, () => {
        const curMax = el.scrollHeight - el.clientHeight;
        if (curMax <= 4) {
          setUpNextOverflows(false);
          running = false;
          return;
        }
        animateScroll(curMax, 28, () => {
          wait(3000, () => {
            animateScroll(0, 140, runCycle);
          });
        });
      });
    };

    runCycle();

    const ro =
      typeof ResizeObserver !== "undefined"
        ? new ResizeObserver(() => {
            const overflows = el.scrollHeight - el.clientHeight > 4;
            setUpNextOverflows(overflows);
            if (!overflows) {
              clearTimers();
              el.scrollTop = 0;
            } else if (!running && !cancelled) {
              runCycle();
            }
          })
        : null;
    ro?.observe(el);

    return () => {
      cancelled = true;
      clearTimers();
      ro?.disconnect();
    };
  }, [queueSignature]);

  useEffect(() => {
    wsUpdatedRef.current = false;
    const roomCtrl = new AbortController();
    api
      .getRoom(roomCode, roomCtrl.signal)
      .then((r) => {
        // Don't overwrite fresher state received over WebSocket
        if (!roomCtrl.signal.aborted && !wsUpdatedRef.current) showRoom(r);
      })
      .catch((err) => {
        if (!roomCtrl.signal.aborted && !wsUpdatedRef.current) {
          setError(err instanceof Error ? err.message : "Room not found");
        }
      });

    let closed = false;
    let ws: WebSocket | null = null;
    let retryTimer: ReturnType<typeof setTimeout> | null = null;
    let pingTimer: ReturnType<typeof setInterval> | null = null;
    let attempt = 0;
    let lastMsgAt = Date.now();

    const connect = () => {
      if (closed) return;
      const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
      ws = new WebSocket(`${proto}//${window.location.host}/ws/${roomCode}?viewer=1&ticks=1`);
      ws.onopen = () => {
        attempt = 0;
        lastMsgAt = Date.now();
        setWsConnected(true);
        pingTimer = setInterval(() => {
          if (Date.now() - lastMsgAt > 45000) {
            ws?.close();
            return;
          }
          if (ws?.readyState === WebSocket.OPEN) ws.send("ping");
        }, 20000);
      };
      ws.onmessage = (ev) => {
        lastMsgAt = Date.now();
        if (ev.data === "pong") return;
        try {
          const msg = JSON.parse(ev.data) as RoomMessage;
          wsUpdatedRef.current = true;
          if ("type" in msg) {
            if (msg.type === "tick") position.set(msg.position_sec);
            else if (msg.type === "v") {
              const ring = bassRingRef.current;
              ring.push({ t: performance.now(), b: msg.b });
              if (ring.length > 200) ring.shift();
            }
          } else {
            showRoom(msg);
          }
          setError(null);
        } catch {
          // ignore
        }
      };
      ws.onclose = (ev) => {
        setWsConnected(false);
        if (pingTimer) clearInterval(pingTimer);
        if (closed) return;
        if (ev.code === 4404) {
          closed = true;
          if (retryTimerRef.current) {
            clearTimeout(retryTimerRef.current);
            retryTimerRef.current = null;
          }
          receiverRef.current?.disconnectSync();
          wakeLockRef.current?.release();
          setListening(false);
          setTransport("off");
          setError("This party room has ended.");
          return;
        }
        const delay = Math.min(15000, 1500 * Math.pow(1.6, attempt++)) + Math.random() * 500;
        retryTimer = setTimeout(connect, delay);
      };
    };

    const wakeWs = () => {
      if (closed || !document || (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING))) {
        return;
      }
      if (retryTimer) clearTimeout(retryTimer);
      attempt = 0;
      connect();
    };
    const onOnline = () => {
      receiverRef.current?.resetTransportCache();
      wakeWs();
    };
    const onVis = () => {
      if (document.visibilityState === "visible") wakeWs();
    };
    window.addEventListener("online", onOnline);
    document.addEventListener("visibilitychange", onVis);

    connect();
    return () => {
      closed = true;
      roomCtrl.abort();
      window.removeEventListener("online", onOnline);
      document.removeEventListener("visibilitychange", onVis);
      if (retryTimer) clearTimeout(retryTimer);
      if (pingTimer) clearInterval(pingTimer);
      ws?.close();
      if (retryTimerRef.current) clearTimeout(retryTimerRef.current);
      receiverRef.current?.disconnectSync();
    };
  }, [roomCode]);

  const scheduleTvReconnect = () => {
    if (!listeningRef.current || !roomRef.current) return;
    if (retryTimerRef.current) clearTimeout(retryTimerRef.current);
    const attempt = audioRetryAttemptRef.current++;
    const delayMs = Math.min(10000, 1500 * Math.pow(1.6, attempt));
    retryTimerRef.current = setTimeout(async () => {
      retryTimerRef.current = null;
      if (!listeningRef.current || !roomRef.current || !receiverRef.current) return;
      try {
        const mode = await receiverRef.current.connect(roomRef.current.stream_endpoints, "auto");
        audioRetryAttemptRef.current = 0;
        setTransport(mode);
        setAudioError(null);
      } catch (err) {
        if (!isSupersededError(err) && listeningRef.current) scheduleTvReconnect();
      }
    }, delayMs);
  };

  const toggleTvAudio = async () => {
    if (!roomRef.current || !audioRef.current) return;
    if (!receiverRef.current || !receiverRef.current.isBoundTo(audioRef.current)) {
      receiverRef.current?.disconnectSync();
      receiverRef.current = new PartyAudioReceiver(audioRef.current, scheduleTvReconnect);
    }
    if (listeningRef.current) {
      if (retryTimerRef.current) {
        clearTimeout(retryTimerRef.current);
        retryTimerRef.current = null;
      }
      audioRetryAttemptRef.current = 0;
      receiverRef.current.disconnectSync();
      receiverRef.current.resetTransportCache();
      setListening(false);
      setTransport("off");
      setAudioError(null);
      return;
    }
    if (retryTimerRef.current) {
      clearTimeout(retryTimerRef.current);
      retryTimerRef.current = null;
    }
    setConnecting(true);
    setAudioError(null);
    audioRetryAttemptRef.current = 0;
    try {
      const mode = await receiverRef.current.connect(roomRef.current.stream_endpoints, "auto");
      setTransport(mode);
      setListening(true);
    } catch (err) {
      if (isSupersededError(err)) return;
      setListening(false);
      setAudioError(err instanceof Error ? err.message : "Could not connect TV audio");
      if (audioErrorTimerRef.current) clearTimeout(audioErrorTimerRef.current);
      audioErrorTimerRef.current = setTimeout(() => {
        audioErrorTimerRef.current = null;
        setAudioError(null);
      }, 4500);
    } finally {
      setConnecting(false);
    }
  };
  toggleTvAudioRef.current = toggleTvAudio;

  const toggleFullscreen = () => {
    if (document.fullscreenElement) {
      document.exitFullscreen?.().catch(() => {});
    } else {
      document.documentElement.requestFullscreen?.().catch(() => {});
    }
  };

  // TV keyboard / remote shortcuts: Esc exit, L lyrics, V reactive visuals, M audio, F fullscreen
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.target instanceof HTMLInputElement || e.target instanceof HTMLTextAreaElement) return;
      if (e.key === "Escape" && !document.fullscreenElement) onExitRef.current(roomRef.current);
      else if (e.key === "l" || e.key === "L") setShowLyrics((v) => !v);
      else if (e.key === "v" || e.key === "V") setReactiveVisuals((v) => !v);
      else if ((e.key === "m" || e.key === "M") && !connectingRef.current) void toggleTvAudioRef.current();
      else if (e.key === "f" || e.key === "F") toggleFullscreen();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  if (error) {
    return (
      <div className="min-h-screen bg-[#060608] flex flex-col items-center justify-center gap-4 p-8 text-center">
        <p className="text-xl text-rose-400 font-semibold">{error}</p>
        <button
          onClick={() => onExit(roomRef.current)}
          className="rounded-xl border border-white/15 bg-[#111115] hover:bg-[#19191f] px-5 py-2.5 text-sm font-semibold text-white"
        >
          Back to Party App
        </button>
      </div>
    );
  }

  if (!room) {
    return (
      <div className="min-h-screen bg-[#060608] flex items-center justify-center gap-3 text-zinc-400">
        <Loader2 className="h-5 w-5 animate-spin" /> Connecting TV Stage...
      </div>
    );
  }

  const joinUrl = `${window.location.origin}/?room=${room.room_code}`;
  const onlineCount = room.members.filter((m) => m.online).length;
  const upNext = room.queue;

  return (
    <div
      style={paletteToStyle(palette)}
      className="relative min-h-screen w-full overflow-hidden bg-[#060608] text-[#f5f5f7] flex flex-col justify-between p-4 sm:p-8 lg:p-10 [@media(max-height:800px)]:p-6!"
    >
      <audio ref={audioRef} playsInline className="hidden" />

      {/* Layered ambient artwork glow (driven directly by sub-bass envelope when Reactive is on) */}
      {current?.track.artwork_url && (
        <div
          ref={glowLayerRef}
          className="pointer-events-none absolute -inset-24 bg-cover bg-center scale-110 transition-opacity duration-300"
          style={{
            opacity: 0.68,
            backgroundImage: `url(${current.track.artwork_url})`,
            filter: "blur(76px) saturate(1.55) brightness(0.40)",
          }}
        />
      )}
      <div
        className="pointer-events-none absolute inset-0 transition-all duration-1000"
        style={{
          background:
            "radial-gradient(circle at 20% 26%, var(--glow-1) 0%, transparent 56%), radial-gradient(circle at 82% 78%, var(--glow-2) 0%, transparent 54%), linear-gradient(180deg, rgba(6,6,8,0.30) 0%, rgba(6,6,8,0.66) 60%, rgba(6,6,8,0.92) 100%)",
        }}
      />

      {/* Minimal Top Strip */}
      <div className="relative z-10 flex items-center justify-between gap-4">
        <div className="inline-flex items-center gap-2.5 text-xs font-bold uppercase tracking-[0.14em]">
          <span
            className="h-2 w-2 rounded-full theme-transition"
            style={{
              backgroundColor: "var(--acc)",
              boxShadow: "0 0 12px var(--acc)",
            }}
          />
          {!wsConnected ? (
            <span className="inline-flex items-center gap-1.5 text-rose-300">
              <WifiOff className="h-3.5 w-3.5" /> Reconnecting
            </span>
          ) : room.playback.is_crossfading ? (
            <span className="animate-pulse" style={{ color: "var(--acc)" }}>
              Crossfading
            </span>
          ) : room.playback.state === "playing" ? (
            <span>Live</span>
          ) : room.playback.state === "loading" ? (
            <span className="text-white/70">Loading</span>
          ) : (
            <span className="text-white/60">Paused</span>
          )}
          {current && current.skip_votes.length > 0 && (
            <span
              className="inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[10px] font-bold tracking-wider"
              style={{
                backgroundColor: "var(--acc-soft)",
                borderColor: "var(--acc-border)",
                color: "var(--acc)",
              }}
            >
              <SkipForward className="h-3 w-3" />
              SKIP {current.skip_votes.length}/{room.vote_skip_threshold}
            </span>
          )}
        </div>

        <div className="flex items-center gap-2 sm:gap-3">
          {audioError && (
            <span className="rounded-md bg-rose-500/20 border border-rose-500/35 px-2.5 py-1 text-xs font-medium text-rose-200">
              {audioError}
            </span>
          )}
          <span className="hidden md:inline font-mono tabular-nums text-xs tracking-wider text-white/60 uppercase">
            {onlineCount} in room
          </span>
          <button
            onClick={() => setReactiveVisuals((v) => !v)}
            title="Toggle Sub-Bass Reactive Glow (V)"
            aria-label="Toggle reactive visuals"
            className="inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-xs font-semibold backdrop-blur-md transition opacity-75 hover:opacity-100 focus-visible:outline-2 focus-visible:outline-white"
            style={
              reactiveVisuals
                ? {
                    backgroundColor: "var(--acc-soft)",
                    borderColor: "var(--acc-border)",
                    color: "var(--acc)",
                  }
                : {
                    backgroundColor: "rgba(255,255,255,0.06)",
                    borderColor: "rgba(255,255,255,0.12)",
                    color: "#f5f5f7",
                  }
            }
          >
            <Activity className="h-3.5 w-3.5" />
            <span className="hidden sm:inline">{reactiveVisuals ? "Reactive" : "Ambient"}</span>
          </button>
          <button
            onClick={() => setShowLyrics((v) => !v)}
            title="Toggle Live Lyrics (L)"
            aria-label="Toggle live lyrics"
            className="inline-flex items-center gap-1.5 rounded-lg border px-3 py-1.5 text-xs font-semibold backdrop-blur-md transition opacity-75 hover:opacity-100 focus-visible:outline-2 focus-visible:outline-white"
            style={
              showLyrics
                ? {
                    backgroundColor: "var(--acc-soft)",
                    borderColor: "var(--acc-border)",
                    color: "var(--acc)",
                  }
                : {
                    backgroundColor: "rgba(255,255,255,0.06)",
                    borderColor: "rgba(255,255,255,0.12)",
                    color: "#f5f5f7",
                  }
            }
          >
            <Mic2 className="h-3.5 w-3.5" />
            <span className="hidden sm:inline">Lyrics</span>
          </button>
          <button
            onClick={toggleTvAudio}
            disabled={connecting}
            className="inline-flex items-center gap-1.5 rounded-lg border px-3 py-1.5 text-xs font-semibold backdrop-blur-md transition opacity-75 hover:opacity-100"
            style={
              listening
                ? {
                    backgroundColor: "var(--acc-soft)",
                    borderColor: "var(--acc-border)",
                    color: "var(--acc)",
                  }
                : {
                    backgroundColor: "rgba(255,255,255,0.06)",
                    borderColor: "rgba(255,255,255,0.12)",
                    color: "#f5f5f7",
                  }
            }
          >
            {connecting ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
            ) : listening ? (
              <Volume2 className="h-3.5 w-3.5" />
            ) : (
              <Headphones className="h-3.5 w-3.5" />
            )}
            {listening ? `Audio (${transport.toUpperCase()})` : "TV Audio"}
          </button>
          <button
            onClick={toggleFullscreen}
            title="Toggle Fullscreen (F)"
            aria-label="Toggle fullscreen"
            className="hidden sm:inline-flex items-center gap-1.5 rounded-lg border border-white/12 bg-white/6 hover:bg-white/14 px-2.5 py-1.5 text-xs font-semibold text-white/80 backdrop-blur-md transition opacity-70 hover:opacity-100 focus-visible:outline-2 focus-visible:outline-white"
          >
            {isFullscreen ? <Minimize2 className="h-3.5 w-3.5" /> : <Maximize2 className="h-3.5 w-3.5" />}
          </button>
          <button
            onClick={() => onExit(roomRef.current)}
            title="Exit TV Stage (Esc)"
            aria-label="Exit TV stage"
            className="inline-flex items-center gap-1.5 rounded-lg border border-white/12 bg-white/6 hover:bg-white/14 px-2.5 py-1.5 text-xs font-semibold text-white/80 backdrop-blur-md transition opacity-70 hover:opacity-100 focus-visible:outline-2 focus-visible:outline-white"
          >
            <Minimize2 className="h-3.5 w-3.5" />
            <span className="hidden sm:inline">Exit</span>
          </button>
        </div>
      </div>

      {/* Centered Now Playing Hero (reads lyricsCacheRef synchronously to eliminate 1-frame layout flash) */}
      {(() => {
        const cacheKey = current
          ? `${current.track.playback_id || current.track.id}:${current.track.title}`
          : "";
        const lyrics =
          lyricsState && lyricsState.trackKey === currentTrackKey
            ? lyricsState.data
            : cacheKey
            ? lyricsCacheRef.current.get(cacheKey) || null
            : null;
        const hasLyrics = Boolean(
          showLyrics && lyrics?.found && !lyrics.instrumental && lyrics.lines.length > 0
        );
        return (
          <div className="relative z-10 my-auto py-3 w-full max-w-7xl mx-auto flex flex-col gap-4">
            {current ? (
              hasLyrics && lyrics ? (
                <div className="grid grid-cols-1 lg:grid-cols-[minmax(0,0.9fr)_minmax(0,1.2fr)] items-center gap-6 lg:gap-10 xl:gap-12">
                  <div className="flex flex-col gap-4 min-w-0">
                    <div className="flex flex-col sm:flex-row lg:flex-col items-center sm:items-center lg:items-start gap-4 lg:gap-5">
                      {current.track.artwork_url ? (
                        <div
                          ref={artworkBoxRef}
                          className="h-40 w-40 sm:h-48 sm:w-48 lg:h-52 lg:w-52 xl:h-64 xl:w-64 max-h-[30vh] max-w-[30vh] [@media(max-height:800px)]:max-h-[23vh] [@media(max-height:800px)]:max-w-[23vh] rounded-2xl overflow-hidden shrink-0 border border-white/15 will-change-transform"
                          style={{
                            boxShadow: "0 28px 60px rgba(0, 0, 0, 0.72), 0 0 48px var(--glow-2)",
                          }}
                        >
                          <img
                            src={current.track.artwork_url}
                            alt=""
                            className="h-full w-full object-cover"
                          />
                        </div>
                      ) : (
                        <div
                          ref={artworkBoxRef}
                          className="h-40 w-40 sm:h-48 sm:w-48 lg:h-52 lg:w-52 xl:h-64 xl:w-64 max-h-[30vh] max-w-[30vh] [@media(max-height:800px)]:max-h-[23vh] [@media(max-height:800px)]:max-w-[23vh] rounded-2xl bg-white/5 border border-white/10 flex items-center justify-center shrink-0"
                        >
                          <Disc3 className="h-16 w-16 text-white/25" />
                        </div>
                      )}

                      <div className="min-w-0 w-full text-center sm:text-left">
                        <h1 className="text-2xl sm:text-3xl lg:text-4xl xl:text-[2.75rem] font-extrabold tracking-tight leading-[1.08] line-clamp-2">
                          {current.track.title}
                        </h1>
                        <p className="text-base sm:text-lg lg:text-xl text-white/75 mt-1.5 truncate">
                          {current.track.artist}
                        </p>
                        <div className="mt-2 flex flex-wrap items-center justify-center sm:justify-start gap-2 text-sm text-white/60">
                          <span className="inline-flex items-center gap-1.5">
                            <span
                              className="h-2 w-2 rounded-full"
                              style={{ backgroundColor: sourceDotColor(current.track.source) }}
                            />
                            {sourceName(current.track.source)}
                          </span>
                          <span className="opacity-50">•</span>
                          <span>
                            by <strong className="text-white font-semibold">{current.added_by}</strong>
                          </span>
                          {current.is_fallback && (
                            <>
                              <span className="opacity-50">•</span>
                              <span
                                className="rounded px-2 py-0.5 text-xs font-semibold"
                                style={{
                                  backgroundColor: "var(--acc-soft)",
                                  color: "var(--acc)",
                                }}
                              >
                                Auto-DJ
                              </span>
                            </>
                          )}
                        </div>
                      </div>
                    </div>

                    <TvProgress position={position} durationSec={room.playback.duration_sec || 0} />
                  </div>

                  <TvLyrics
                    key={currentTrackKey}
                    lyrics={lyrics}
                    position={position}
                    durationSec={room.playback.duration_sec || current.track.duration_sec || 0}
                    isPlaying={room.playback.state === "playing"}
                    transport={transport}
                    getLatencyMs={getLatencyMs}
                  />
                </div>
              ) : (
                <>
                  <div className="flex flex-col sm:flex-row items-center sm:items-center gap-6 sm:gap-9">
                    {current.track.artwork_url ? (
                      <div
                        ref={artworkBoxRef}
                        className="h-44 w-44 sm:h-56 sm:w-56 lg:h-64 lg:w-64 xl:h-72 xl:w-72 max-h-[38vh] max-w-[38vh] rounded-2xl overflow-hidden shrink-0 border border-white/15 will-change-transform"
                        style={{
                          boxShadow: "0 28px 60px rgba(0, 0, 0, 0.72), 0 0 48px var(--glow-2)",
                        }}
                      >
                        <img
                          src={current.track.artwork_url}
                          alt=""
                          className="h-full w-full object-cover"
                        />
                      </div>
                    ) : (
                      <div
                        ref={artworkBoxRef}
                        className="h-44 w-44 sm:h-56 sm:w-56 lg:h-64 lg:w-64 xl:h-72 xl:w-72 max-h-[38vh] max-w-[38vh] rounded-2xl bg-white/5 border border-white/10 flex items-center justify-center shrink-0"
                      >
                        <Disc3 className="h-20 w-20 text-white/25" />
                      </div>
                    )}

                    <div className="min-w-0 flex-1 text-center sm:text-left">
                      <h1 className="text-3xl sm:text-5xl lg:text-6xl font-extrabold tracking-tight leading-[1.08] line-clamp-2">
                        {current.track.title}
                      </h1>
                      <p className="text-lg sm:text-2xl lg:text-3xl text-white/75 mt-2.5 truncate">
                        {current.track.artist}
                      </p>
                      <div className="mt-4 flex flex-wrap items-center justify-center sm:justify-start gap-2.5 text-sm text-white/60">
                        <span className="inline-flex items-center gap-1.5">
                          <span
                            className="h-2 w-2 rounded-full"
                            style={{ backgroundColor: sourceDotColor(current.track.source) }}
                          />
                          {sourceName(current.track.source)}
                        </span>
                        <span className="opacity-50">•</span>
                        <span>
                          by <strong className="text-white font-semibold">{current.added_by}</strong>
                        </span>
                        {current.is_fallback && (
                          <>
                            <span className="opacity-50">•</span>
                            <span
                              className="rounded px-2 py-0.5 text-xs font-semibold"
                              style={{
                                backgroundColor: "var(--acc-soft)",
                                color: "var(--acc)",
                              }}
                            >
                              Auto-DJ
                            </span>
                          </>
                        )}
                      </div>
                    </div>
                  </div>

                  <TvProgress position={position} durationSec={room.playback.duration_sec || 0} />
                </>
              )
            ) : (
              <div className="py-12 text-center sm:text-left space-y-2">
                <h1 className="text-3xl sm:text-5xl font-extrabold tracking-tight text-white/90">
                  Waiting for music
                </h1>
                <p className="text-base sm:text-lg text-white/55">
                  Scan the code below to add tracks from Spotify, YouTube Music, or SoundCloud.
                </p>
              </div>
            )}
          </div>
        );
      })()}

      {/* Single Clean Bottom Strip: Auto-scrolling Up Next + Compact QR */}
      <div className="relative z-10 max-w-[90rem] w-full mx-auto flex items-end justify-between gap-6 pt-5 border-t border-white/10">
        <div className="min-w-0 flex-1 space-y-2.5">
          <div className="flex items-center gap-2.5 text-[11px] font-bold uppercase tracking-[0.14em] text-white/50">
            <span>Up Next</span>
            {room.queue.length > 0 && (
              <span className="font-mono tabular-nums text-white/35">
                {room.queue.length} in queue
              </span>
            )}
          </div>

          {upNext.length > 0 ? (
            <div
              ref={upNextScrollRef}
              className="max-h-[152px] overflow-y-hidden pr-1"
              style={{
                maskImage: upNextOverflows
                  ? "linear-gradient(to bottom, black 0%, black 80%, transparent 100%)"
                  : undefined,
                WebkitMaskImage: upNextOverflows
                  ? "linear-gradient(to bottom, black 0%, black 80%, transparent 100%)"
                  : undefined,
              }}
            >
              <div className="grid grid-cols-1 md:grid-cols-2 gap-x-6 gap-y-2.5 pb-4">
                {upNext.map((item, idx) => (
                  <div key={item.queue_item_id} className="flex items-center gap-2.5 min-w-0">
                    <span className="w-5 shrink-0 font-mono tabular-nums text-xs font-semibold text-white/35">
                      {String(idx + 1).padStart(2, "0")}
                    </span>
                    {item.track.artwork_url ? (
                      <img
                        src={item.track.artwork_url}
                        alt=""
                        className="h-11 w-11 rounded-md object-cover shrink-0 border border-white/12"
                      />
                    ) : (
                      <div className="h-11 w-11 rounded-md bg-white/8 shrink-0 border border-white/10" />
                    )}
                    <div className="min-w-0 flex-1">
                      <div className="truncate text-sm lg:text-base font-semibold text-white/95">
                        {item.track.title}
                      </div>
                      <div className="truncate text-xs lg:text-sm text-white/55">
                        {item.track.artist} • {item.added_by}
                      </div>
                    </div>
                  </div>
                ))}
              </div>
            </div>
          ) : room.fallback?.next_track ? (
            <div className="flex items-center gap-3 min-w-0">
              {room.fallback.next_track.artwork_url ? (
                <img
                  src={room.fallback.next_track.artwork_url}
                  alt=""
                  className="h-10 w-10 rounded-md object-cover shrink-0 border border-white/12"
                />
              ) : (
                <div className="h-10 w-10 rounded-md bg-white/8 shrink-0 border border-white/10" />
              )}
              <div className="min-w-0 flex-1">
                <div className="truncate text-sm sm:text-base font-semibold text-white/95">
                  {room.fallback.next_track.title}
                </div>
                <div className="truncate text-xs sm:text-sm text-white/55">
                  {room.fallback.next_track.artist} • Auto-DJ ({room.fallback.name})
                </div>
              </div>
            </div>
          ) : (
            <p className="text-sm text-white/45">Queue empty — scan to add the next track</p>
          )}
        </div>

        <div className="shrink-0 rounded-xl bg-white text-[#070709] p-3 flex flex-col items-center gap-1.5 shadow-2xl">
          <QRCodeSVG value={joinUrl} size={112} level="M" />
          <div className="font-mono text-base font-black tracking-[0.2em]">{room.room_code}</div>
        </div>
      </div>
    </div>
  );
}
