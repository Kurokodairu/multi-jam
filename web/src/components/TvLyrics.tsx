import { useEffect, useRef, useState } from "react";
import type { LyricLine, LyricsResponse } from "../types";
import type { ActiveTransport } from "../lib/audioPlayer";
import type { PositionStore } from "../lib/position";

interface Props {
  lyrics: LyricsResponse;
  position: PositionStore;
  durationSec: number;
  isPlaying: boolean;
  transport: ActiveTransport;
  getLatencyMs: () => number;
}

function findActiveLineIndex(lines: LyricLine[], nowMs: number): number {
  if (!lines.length) return -1;
  let active = -1;
  for (let i = 0; i < lines.length; i++) {
    if (lines[i].start_ms <= nowMs) {
      active = i;
    } else {
      break;
    }
  }
  return active;
}

export function TvLyrics({
  lyrics,
  position,
  durationSec,
  isPlaying,
  transport,
  getLatencyMs,
}: Props) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const lineRefs = useRef<(HTMLDivElement | null)[]>([]);
  const getLatencyRef = useRef(getLatencyMs);
  getLatencyRef.current = getLatencyMs;

  const isSynced = lyrics.sync_type === "word" || lyrics.sync_type === "line";
  const isPlain = lyrics.sync_type === "plain";
  const wordSync = lyrics.sync_type === "word";

  // Smooth drift-corrected playback clock + low-pass filtered latency (refs avoid unnecessary re-renders)
  const serverSecRef = useRef<number>(position.get());
  const serverAtRef = useRef<number>(performance.now());
  const smoothMsRef = useRef<number>(position.get() * 1000);
  const smoothLatencyRef = useRef<number>(getLatencyMs());
  const displayMsRef = useRef<number>(Math.max(0, position.get() * 1000 - smoothLatencyRef.current));

  const activeIdxRef = useRef<number>(isSynced ? findActiveLineIndex(lyrics.lines, displayMsRef.current) : -1);
  const [activeIdx, setActiveIdx] = useState<number>(() => activeIdxRef.current);
  // Only used for word-synced tracks (updated at ~30fps, never on line/plain tracks)
  const [wordClockMs, setWordClockMs] = useState<number>(() => displayMsRef.current);

  // Smooth damped scroll target
  const targetScrollRef = useRef<number>(0);
  const currentScrollRef = useRef<number>(0);
  const wakeLoopRef = useRef<(() => void) | null>(null);

  // Truncate stale line refs when switching to shorter lyrics
  useEffect(() => {
    lineRefs.current.length = lyrics.lines.length;
  }, [lyrics]);

  // Snap latency immediately when user toggles TV Audio transport (avoids 8-10s filter freeze)
  useEffect(() => {
    const nextLat = getLatencyRef.current();
    smoothLatencyRef.current = nextLat;
    const nextDisplay = Math.max(0, smoothMsRef.current - nextLat);
    displayMsRef.current = nextDisplay;
    if (isSynced) {
      const nextIdx = findActiveLineIndex(lyrics.lines, nextDisplay);
      activeIdxRef.current = nextIdx;
      setActiveIdx(nextIdx);
      if (wordSync) setWordClockMs(nextDisplay);
    }
    wakeLoopRef.current?.();
  }, [transport, isSynced, wordSync, lyrics]);

  const syncLineState = (nextDisplay: number) => {
    if (isSynced) {
      const nextIdx = findActiveLineIndex(lyrics.lines, nextDisplay);
      if (nextIdx !== activeIdxRef.current) {
        activeIdxRef.current = nextIdx;
        setActiveIdx(nextIdx);
      }
      if (wordSync) {
        setWordClockMs(nextDisplay);
      }
    }
  };

  useEffect(() => {
    const sync = () => {
      const sec = position.get();
      const now = performance.now();
      serverSecRef.current = sec;
      serverAtRef.current = now;
      const incomingMs = sec * 1000;
      // Only hard-snap on seeks / track changes (> 1200ms jump) or while paused
      if (Math.abs(incomingMs - smoothMsRef.current) > 1200 || !isPlaying) {
        smoothMsRef.current = incomingMs;
        const nextDisplay = Math.max(0, incomingMs - smoothLatencyRef.current);
        displayMsRef.current = nextDisplay;
        syncLineState(nextDisplay);
        wakeLoopRef.current?.();
      }
    };
    sync();
    return position.subscribe(sync);
  }, [position, isPlaying, lyrics, isSynced, wordSync]);

  // Reset scroll & clock when track lyrics change
  useEffect(() => {
    const startMs = position.get() * 1000;
    smoothMsRef.current = startMs;
    smoothLatencyRef.current = getLatencyRef.current();
    const initialDisplay = Math.max(0, startMs - smoothLatencyRef.current);
    displayMsRef.current = initialDisplay;
    const initialIdx = isSynced ? findActiveLineIndex(lyrics.lines, initialDisplay) : -1;
    activeIdxRef.current = initialIdx;
    setActiveIdx(initialIdx);
    if (wordSync) setWordClockMs(initialDisplay);
    targetScrollRef.current = 0;
    currentScrollRef.current = 0;
    if (containerRef.current) containerRef.current.scrollTop = 0;
    wakeLoopRef.current?.();
  }, [lyrics, position, isSynced, wordSync]);

  // On-demand RAF loop: pauses completely when not playing and scroll has settled
  useEffect(() => {
    if (!isSynced && !isPlain) return;
    let rafId = 0;
    let stopped = false;
    let lastFrame = performance.now();
    let lastWordRender = 0;

    const frame = (now: number) => {
      rafId = 0;
      if (stopped) return;
      const dt = Math.min(0.05, Math.max(0.001, (now - lastFrame) / 1000));
      lastFrame = now;

      if (isPlaying) {
        const elapsedSinceTick = Math.min(1.5, Math.max(0, (now - serverAtRef.current) / 1000));
        const targetMs = (serverSecRef.current + elapsedSinceTick) * 1000;
        const advanced = smoothMsRef.current + dt * 1000;
        const drift = targetMs - advanced;

        if (Math.abs(drift) > 1200) {
          smoothMsRef.current = targetMs;
        } else {
          smoothMsRef.current = Math.max(smoothMsRef.current, advanced + drift * Math.min(1, dt * 3.5));
        }

        // Low-pass filter latency slowly (0.35/s) so MP3/HLS chunk arrivals never pull displayMs backwards
        const rawLatency = getLatencyRef.current();
        smoothLatencyRef.current += (rawLatency - smoothLatencyRef.current) * Math.min(1, dt * 0.35);

        const candidateDisplay = Math.max(0, smoothMsRef.current - smoothLatencyRef.current);
        const nextDisplay =
          candidateDisplay < displayMsRef.current && displayMsRef.current - candidateDisplay < 1200
            ? displayMsRef.current
            : candidateDisplay;
        displayMsRef.current = nextDisplay;

        if (isSynced) {
          const nextIdx = findActiveLineIndex(lyrics.lines, nextDisplay);
          if (nextIdx !== activeIdxRef.current) {
            activeIdxRef.current = nextIdx;
            setActiveIdx(nextIdx);
          }
          if (wordSync && now - lastWordRender >= 33) {
            lastWordRender = now;
            setWordClockMs(nextDisplay);
          }
        }
      }

      let scrollMoving = false;
      const container = containerRef.current;
      if (container) {
        if (isPlain && durationSec > 10) {
          const maxScroll = Math.max(0, container.scrollHeight - container.clientHeight);
          const sec = displayMsRef.current / 1000;
          const progress = Math.max(0, Math.min(1, (sec - 6) / Math.max(1, durationSec - 14)));
          targetScrollRef.current = progress * maxScroll;
        }

        const diff = targetScrollRef.current - currentScrollRef.current;
        if (Math.abs(diff) > 0.35) {
          const factor = 1 - Math.exp(-5.0 * dt);
          currentScrollRef.current += diff * factor;
          container.scrollTop = currentScrollRef.current;
          scrollMoving = true;
        }
      }

      if (isPlaying || scrollMoving) {
        rafId = requestAnimationFrame(frame);
      }
    };

    const start = () => {
      if (stopped || rafId) return;
      lastFrame = performance.now();
      rafId = requestAnimationFrame(frame);
    };

    wakeLoopRef.current = start;
    start();

    return () => {
      stopped = true;
      wakeLoopRef.current = null;
      if (rafId) cancelAnimationFrame(rafId);
    };
  }, [isSynced, isPlain, wordSync, isPlaying, durationSec, lyrics]);

  // Update scroll target whenever the active line changes OR container resizes (e.g. fullscreen toggle)
  useEffect(() => {
    if (!isSynced) return;
    const recompute = () => {
      if (activeIdx < 0) {
        targetScrollRef.current = 0;
        wakeLoopRef.current?.();
        return;
      }
      const container = containerRef.current;
      const el = lineRefs.current[activeIdx];
      if (!container || !el) return;
      const target = el.offsetTop - container.clientHeight * 0.38 + el.clientHeight / 2;
      targetScrollRef.current = Math.max(0, target);
      wakeLoopRef.current?.();
    };
    recompute();
    const container = containerRef.current;
    const ro =
      typeof ResizeObserver !== "undefined" && container
        ? new ResizeObserver(() => recompute())
        : null;
    if (ro && container) ro.observe(container);
    window.addEventListener("resize", recompute);
    return () => {
      ro?.disconnect();
      window.removeEventListener("resize", recompute);
    };
  }, [activeIdx, isSynced]);

  return (
    <div className="relative flex flex-col min-w-0">
      <div
        ref={containerRef}
        className="relative h-56 sm:h-64 lg:h-[22rem] xl:h-[26rem] max-h-[42vh] overflow-y-auto overflow-x-hidden no-scrollbar pl-2 pr-5 py-16 space-y-4 lg:space-y-5"
        style={{
          maskImage: "linear-gradient(180deg, transparent 0%, black 18%, black 78%, transparent 100%)",
          WebkitMaskImage: "linear-gradient(180deg, transparent 0%, black 18%, black 78%, transparent 100%)",
        }}
      >
        {lyrics.lines.map((line, i) => {
          const isActive = isSynced && i === activeIdx;
          const isPast = isSynced && activeIdx >= 0 && i < activeIdx;
          const dist = activeIdx >= 0 ? Math.abs(i - activeIdx) : 1;

          // Constant font size across all lines -> zero layout reflow while scrolling
          const opacity = !isSynced
            ? 0.78
            : isActive
              ? 1
              : isPast
                ? Math.max(0.16, 0.34 - dist * 0.05)
                : Math.max(0.22, 0.52 - dist * 0.07);

          return (
            <div
              key={`${line.start_ms}-${i}`}
              ref={(node) => {
                lineRefs.current[i] = node;
              }}
              className={`text-2xl sm:text-3xl lg:text-3xl xl:text-4xl font-extrabold leading-snug tracking-tight origin-left break-words ${
                dist <= 2 ? "will-change-transform" : ""
              }`}
              style={{
                opacity,
                transform: isActive ? "scale(1)" : "scale(0.94)",
                transition: "transform 480ms cubic-bezier(0.22, 1, 0.36, 1), opacity 480ms ease",
                textShadow: isActive && !wordSync ? "0 0 28px var(--glow-1)" : undefined,
              }}
            >
              {isActive && wordSync && line.words.length > 0 ? (
                line.words.map((w, wi) => {
                  const span = Math.max(60, w.end_ms - w.start_ms);
                  const pct = Math.max(0, Math.min(1, (wordClockMs - w.start_ms) / span)) * 100;
                  const singing = pct > 0 && pct < 100;
                  return (
                    <span
                      key={`${w.start_ms}-${wi}`}
                      className="inline"
                      style={{
                        backgroundImage: `linear-gradient(90deg, #ffffff ${pct.toFixed(1)}%, rgba(255,255,255,0.34) ${Math.min(100, pct + 8).toFixed(1)}%)`,
                        WebkitBackgroundClip: "text",
                        backgroundClip: "text",
                        color: "transparent",
                        filter: singing ? "drop-shadow(0 0 12px var(--glow-1))" : undefined,
                      }}
                    >
                      {w.text}
                    </span>
                  );
                })
              ) : (
                line.text
              )}
            </div>
          );
        })}
      </div>
    </div>
  );
}
