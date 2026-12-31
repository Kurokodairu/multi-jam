import { useEffect, useState } from "react";
import { formatTime } from "../lib/api";
import { PositionStore, usePosition } from "../lib/position";

interface Props {
  position: PositionStore;
  durationSec: number;
  canControl: boolean;
  onSeek: (sec: number) => Promise<void>;
  status: string;
  trackKey?: string;
}

/** The only part of the room view that re-renders on every playback tick. */
export function PlaybackProgress({
  position,
  durationSec,
  canControl,
  onSeek,
  status,
  trackKey,
}: Props) {
  const positionSec = usePosition(position);
  const [scrubSec, setScrubSec] = useState<number | null>(null);
  const [seeking, setSeeking] = useState(false);
  const pct = durationSec > 0 ? Math.min(100, (positionSec / durationSec) * 100) : 0;

  // Never leave a stale scrub value if the track changes mid-drag
  useEffect(() => {
    setScrubSec(null);
  }, [trackKey]);

  const commitSeek = async (target: number) => {
    setSeeking(true);
    try {
      await onSeek(target);
    } finally {
      setSeeking(false);
      setScrubSec(null);
    }
  };

  return (
    <div className="space-y-1">
      {canControl && durationSec > 5 ? (
        <input
          type="range"
          min={0}
          max={Math.floor(durationSec)}
          step={1}
          disabled={seeking}
          value={
            scrubSec !== null
              ? scrubSec
              : Math.min(Math.floor(positionSec), Math.floor(durationSec))
          }
          onChange={(e) => setScrubSec(Number(e.target.value))}
          onPointerUp={() => {
            if (scrubSec === null) return;
            void commitSeek(scrubSec);
          }}
          onPointerCancel={() => setScrubSec(null)}
          onBlur={() => {
            if (scrubSec === null || seeking) return;
            void commitSeek(scrubSec);
          }}
          onKeyUp={(e) => {
            if (
              e.key === "ArrowLeft" ||
              e.key === "ArrowRight" ||
              e.key === "ArrowUp" ||
              e.key === "ArrowDown" ||
              e.key === "Home" ||
              e.key === "End" ||
              e.key === "PageUp" ||
              e.key === "PageDown"
            ) {
              const target = Number((e.target as HTMLInputElement).value);
              void commitSeek(target);
            }
          }}
          aria-label="Seek track position"
          className="dj-range w-full h-6 disabled:opacity-50"
        />
      ) : (
        <div className="h-1 w-full rounded-full bg-white/14 overflow-hidden">
          <div
            className="h-full rounded-full transition-all duration-500 ease-linear"
            style={{ width: `${pct}%`, backgroundColor: "var(--acc)" }}
          />
        </div>
      )}
      <div className="flex justify-between font-mono tabular-nums text-[10.5px] text-[#92929e]">
        <span>{formatTime(scrubSec !== null ? scrubSec : positionSec)}</span>
        <span className="uppercase tracking-wider">{seeking ? "Seeking..." : status}</span>
        <span>{formatTime(durationSec)}</span>
      </div>
    </div>
  );
}
