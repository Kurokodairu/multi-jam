import { useEffect, useRef, useState } from "react";
import type { LyricLine, LyricsResponse } from "../types";
import type { PositionStore } from "../lib/position";

interface Props {
  lyrics: LyricsResponse;
  position: PositionStore;
  isPlaying: boolean;
}

function findActiveLineIndex(lines: LyricLine[], nowMs: number): number {
  if (!lines.length) return -1;
  // Slightly anticipate by 120ms so lines feel crisp on beat
  const t = nowMs + 120;
  let active = -1;
  for (let i = 0; i < lines.length; i++) {
    if (lines[i].start_ms <= t) {
      active = i;
    } else {
      break;
    }
  }
  return active;
}

export function TvLyrics({ lyrics, position, isPlaying }: Props) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const lineRefs = useRef<(HTMLDivElement | null)[]>([]);
  const lastScrolledRef = useRef<number>(-2);

  // Smoothly interpolate playback position between once-a-second server ticks
  const anchorRef = useRef<{ sec: number; at: number }>({
    sec: position.get(),
    at: performance.now(),
  });
  const [nowMs, setNowMs] = useState(() => position.get() * 1000);

  useEffect(() => {
    const sync = () => {
      const sec = position.get();
      anchorRef.current = { sec, at: performance.now() };
      setNowMs(sec * 1000);
    };
    sync();
    return position.subscribe(sync);
  }, [position]);

  const isSynced = lyrics.sync_type === "word" || lyrics.sync_type === "line";

  useEffect(() => {
    if (!isSynced || !isPlaying) return;
    let rafId = 0;
    const tick = () => {
      const { sec, at } = anchorRef.current;
      // Cap extrapolation to 1.6s past last server tick in case of stalls
      const elapsed = Math.min(1.6, Math.max(0, (performance.now() - at) / 1000));
      setNowMs((sec + elapsed) * 1000);
      rafId = requestAnimationFrame(tick);
    };
    rafId = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(rafId);
  }, [isSynced, isPlaying]);

  const activeIdx = isSynced ? findActiveLineIndex(lyrics.lines, nowMs) : -1;

  // Reset scroll when lyrics change
  useEffect(() => {
    lastScrolledRef.current = -2;
    if (containerRef.current) containerRef.current.scrollTop = 0;
  }, [lyrics]);

  // Smoothly center the active line inside the lyrics stage
  useEffect(() => {
    if (!isSynced || activeIdx < 0 || activeIdx === lastScrolledRef.current) return;
    lastScrolledRef.current = activeIdx;
    const container = containerRef.current;
    const el = lineRefs.current[activeIdx];
    if (!container || !el) return;
    const target = el.offsetTop - container.clientHeight * 0.38 + el.clientHeight / 2;
    container.scrollTo({ top: Math.max(0, target), behavior: "smooth" });
  }, [activeIdx, isSynced]);

  const wordSync = lyrics.sync_type === "word";

  return (
    <div className="relative flex flex-col min-w-0">
      <div
        ref={containerRef}
        className="relative h-64 sm:h-72 lg:h-[26rem] overflow-y-auto no-scrollbar px-2 py-20 space-y-4 sm:space-y-5"
        style={{
          maskImage: "linear-gradient(180deg, transparent 0%, black 16%, black 80%, transparent 100%)",
          WebkitMaskImage: "linear-gradient(180deg, transparent 0%, black 16%, black 80%, transparent 100%)",
        }}
      >
        {lyrics.lines.map((line, i) => {
          const isActive = isSynced && i === activeIdx;
          const isPast = isSynced && activeIdx >= 0 && i < activeIdx;

          return (
            <div
              key={`${line.start_ms}-${i}`}
              ref={(node) => {
                lineRefs.current[i] = node;
              }}
              className={`transition-all duration-300 ease-out origin-left leading-snug tracking-tight ${
                !isSynced
                  ? "text-lg sm:text-xl lg:text-2xl font-semibold text-white/75"
                  : isActive
                    ? "text-2xl sm:text-3xl lg:text-4xl font-extrabold text-white scale-[1.02]"
                    : isPast
                      ? "text-xl sm:text-2xl lg:text-[1.7rem] font-bold text-white/25"
                      : "text-xl sm:text-2xl lg:text-[1.7rem] font-bold text-white/45"
              }`}
              style={
                isActive && !wordSync
                  ? { textShadow: "0 0 28px var(--glow-1)" }
                  : undefined
              }
            >
              {isActive && wordSync && line.words.length > 0 ? (
                line.words.map((w, wi) => {
                  const t = nowMs + 80;
                  const started = t >= w.start_ms;
                  const currentWord = t >= w.start_ms && t <= w.end_ms;
                  return (
                    <span
                      key={`${w.start_ms}-${wi}`}
                      className="transition-colors duration-150"
                      style={{
                        color: currentWord
                          ? "var(--acc)"
                          : started
                            ? "#ffffff"
                            : "rgba(255,255,255,0.38)",
                        textShadow: currentWord ? "0 0 22px var(--glow-1)" : undefined,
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
