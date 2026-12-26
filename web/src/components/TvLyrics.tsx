import { useEffect, useRef, useState } from "react";
import type { LyricLine, LyricsResponse } from "../types";
import type { PositionStore } from "../lib/position";

interface Props {
  lyrics: LyricsResponse;
  position: PositionStore;
  isPlaying: boolean;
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

export function TvLyrics({ lyrics, position, isPlaying, getLatencyMs }: Props) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const lineRefs = useRef<(HTMLDivElement | null)[]>([]);

  const isSynced = lyrics.sync_type === "word" || lyrics.sync_type === "line";
  const wordSync = lyrics.sync_type === "word";

  // Smooth drift-corrected playback clock (avoids 100ms snaps on 1s server ticks)
  const serverSecRef = useRef<number>(position.get());
  const serverAtRef = useRef<number>(performance.now());
  const smoothMsRef = useRef<number>(position.get() * 1000);
  const [nowMs, setNowMs] = useState<number>(() => position.get() * 1000);

  // Smooth damped scroll target
  const targetScrollRef = useRef<number>(0);
  const currentScrollRef = useRef<number>(0);

  useEffect(() => {
    const sync = () => {
      const sec = position.get();
      const now = performance.now();
      serverSecRef.current = sec;
      serverAtRef.current = now;
      const incomingMs = sec * 1000;
      // Only hard-snap on seeks / track changes (> 650ms jump); otherwise let RAF ease smoothly
      if (Math.abs(incomingMs - smoothMsRef.current) > 650 || !isPlaying) {
        smoothMsRef.current = incomingMs;
        setNowMs(incomingMs);
      }
    };
    sync();
    return position.subscribe(sync);
  }, [position, isPlaying]);

  // Reset scroll & clock when track lyrics change
  useEffect(() => {
    const startMs = position.get() * 1000;
    smoothMsRef.current = startMs;
    setNowMs(startMs);
    targetScrollRef.current = 0;
    currentScrollRef.current = 0;
    if (containerRef.current) containerRef.current.scrollTop = 0;
  }, [lyrics, position]);

  // Single 60fps loop for both smooth playback clock and silky damped scrolling
  useEffect(() => {
    if (!isSynced) return;
    let rafId = 0;
    let lastFrame = performance.now();

    const frame = (now: number) => {
      const dt = Math.min(0.05, Math.max(0.001, (now - lastFrame) / 1000));
      lastFrame = now;

      if (isPlaying) {
        const elapsedSinceTick = Math.min(1.5, Math.max(0, (now - serverAtRef.current) / 1000));
        const targetMs = (serverSecRef.current + elapsedSinceTick) * 1000;
        const advanced = smoothMsRef.current + dt * 1000;
        const drift = targetMs - advanced;

        if (Math.abs(drift) > 650) {
          smoothMsRef.current = targetMs;
        } else {
          // Gently pull toward server clock without ever snapping backwards
          smoothMsRef.current = Math.max(smoothMsRef.current, advanced + drift * Math.min(1, dt * 4.5));
        }
        setNowMs(smoothMsRef.current);
      }

      // Exponentially damped scroll toward active line (60fps, zero jerk)
      const container = containerRef.current;
      if (container) {
        const diff = targetScrollRef.current - currentScrollRef.current;
        if (Math.abs(diff) > 0.35) {
          const factor = 1 - Math.exp(-5.5 * dt);
          currentScrollRef.current += diff * factor;
          container.scrollTop = currentScrollRef.current;
        }
      }

      rafId = requestAnimationFrame(frame);
    };

    rafId = requestAnimationFrame(frame);
    return () => cancelAnimationFrame(rafId);
  }, [isSynced, isPlaying]);

  const displayMs = Math.max(0, nowMs - getLatencyMs());
  const activeIdx = isSynced ? findActiveLineIndex(lyrics.lines, displayMs) : -1;

  // Update scroll target whenever the active line changes
  useEffect(() => {
    if (!isSynced || activeIdx < 0) return;
    const container = containerRef.current;
    const el = lineRefs.current[activeIdx];
    if (!container || !el) return;
    const target = el.offsetTop - container.clientHeight * 0.38 + el.clientHeight / 2;
    targetScrollRef.current = Math.max(0, target);
  }, [activeIdx, isSynced]);

  return (
    <div className="relative flex flex-col min-w-0">
      <div
        ref={containerRef}
        className="relative h-64 sm:h-72 lg:h-[26rem] overflow-y-auto overflow-x-hidden no-scrollbar pl-2 pr-5 py-24 space-y-5 sm:space-y-6"
        style={{
          maskImage: "linear-gradient(180deg, transparent 0%, black 18%, black 78%, transparent 100%)",
          WebkitMaskImage: "linear-gradient(180deg, transparent 0%, black 18%, black 78%, transparent 100%)",
        }}
      >
        {lyrics.lines.map((line, i) => {
          const isActive = isSynced && i === activeIdx;
          const isPast = isSynced && activeIdx >= 0 && i < activeIdx;
          const dist = activeIdx >= 0 ? Math.abs(i - activeIdx) : 1;

          // Constant font size across all lines -> zero layout reflow while scrolling!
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
              className="text-2xl sm:text-3xl lg:text-[2.1rem] font-extrabold leading-snug tracking-tight origin-left will-change-transform break-words"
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
                  const pct = Math.max(0, Math.min(1, (displayMs - w.start_ms) / span)) * 100;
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
