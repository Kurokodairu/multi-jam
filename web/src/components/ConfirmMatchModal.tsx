import { useEffect, useRef, useState } from "react";
import { Check, Pause, Play, ShieldAlert, X } from "lucide-react";
import type { ResolveResult, Track } from "../types";
import { formatTime } from "../lib/api";

interface Props {
  resolve: ResolveResult;
  onConfirm: (candidate: Track) => void;
  onClose: () => void;
}

export function ConfirmMatchModal({ resolve, onConfirm, onClose }: Props) {
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const previewSeqRef = useRef(0);
  const [previewKey, setPreviewKey] = useState<string | null>(null);

  const releasePreview = () => {
    ++previewSeqRef.current;
    const el = audioRef.current;
    if (el) {
      el.pause();
      el.removeAttribute("src");
      el.load();
    }
  };

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      releasePreview();
    };
  }, [onClose]);

  const togglePreview = (cand: Track) => {
    const key = `${cand.source}:${cand.id}`;
    if (previewKey === key) {
      releasePreview();
      setPreviewKey(null);
      return;
    }
    const seq = ++previewSeqRef.current;
    if (!audioRef.current) {
      audioRef.current = new Audio();
      audioRef.current.onended = () => {
        if (previewSeqRef.current === seq) setPreviewKey(null);
      };
    } else {
      audioRef.current.onended = () => {
        if (previewSeqRef.current === seq) setPreviewKey(null);
      };
    }
    const src = cand.playback_source || (cand.source === "soundcloud" ? "soundcloud" : "ytmusic");
    const id = cand.playback_id || cand.id;
    audioRef.current.src = `/api/preview?source=${encodeURIComponent(src)}&id=${encodeURIComponent(id)}`;
    setPreviewKey(key);
    audioRef.current.play().catch(() => {
      // Ignore AbortError from switching previews quickly
      if (previewSeqRef.current === seq) setPreviewKey(null);
    });
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-end sm:items-center justify-center bg-black/80 backdrop-blur-sm p-3"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label="Confirm exact track"
        className="w-full max-w-md rounded-2xl border border-white/12 bg-[#111115] shadow-2xl overflow-hidden"
      >
        <div className="flex items-start justify-between gap-3 border-b border-white/8 p-4">
          <div className="flex items-start gap-2.5">
            <div className="rounded-lg bg-amber-500/15 p-2 text-amber-400">
              <ShieldAlert className="h-4 w-4" />
            </div>
            <div>
              <h3 className="text-sm font-bold text-white">Confirm Exact Track</h3>
              <p className="text-[11px] text-[#92929e] mt-0.5">
                {resolve.reason || "Pick the exact version so we never play the wrong song."}
              </p>
            </div>
          </div>
          <button
            onClick={onClose}
            aria-label="Close dialog"
            className="rounded-lg p-2 text-[#92929e] hover:bg-white/8 hover:text-white"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        {resolve.track && (
          <div className="bg-[#070709] px-4 py-2.5 border-b border-white/8 flex items-center gap-3">
            {resolve.track.artwork_url && (
              <img
                src={resolve.track.artwork_url}
                alt=""
                className="h-10 w-10 rounded-md object-cover shrink-0"
              />
            )}
            <div className="min-w-0">
              <div className="text-[10px] uppercase tracking-wider text-[#1ed760] font-bold">
                Spotify Track
              </div>
              <div className="truncate font-semibold text-xs text-white">{resolve.track.title}</div>
              <div className="truncate text-[11px] text-[#92929e]">
                {resolve.track.artist}
                {resolve.track.duration_sec > 0 ? ` • ${formatTime(resolve.track.duration_sec)}` : ""}
              </div>
            </div>
          </div>
        )}

        <div className="max-h-[55vh] overflow-y-auto divide-y divide-white/8">
          {resolve.candidates.map((cand) => {
            const key = `${cand.source}:${cand.id}`;
            const isPlaying = previewKey === key;
            return (
              <div key={key} className="flex items-center gap-3 px-3.5 py-2.5 hover:bg-white/4">
                <button
                  onClick={() => togglePreview(cand)}
                  title="Preview 15s"
                  aria-label={isPlaying ? `Stop preview of ${cand.title}` : `Preview 15 seconds of ${cand.title}`}
                  className="relative h-11 w-11 shrink-0 rounded-md overflow-hidden bg-[#19191f] flex items-center justify-center group"
                >
                  {cand.artwork_url && (
                    <img
                      src={cand.artwork_url}
                      alt=""
                      className="absolute inset-0 h-full w-full object-cover opacity-70 group-hover:opacity-40"
                    />
                  )}
                  <span className="relative z-10 rounded-full bg-black/75 p-1.5 text-white">
                    {isPlaying ? <Pause className="h-3.5 w-3.5" /> : <Play className="h-3.5 w-3.5" />}
                  </span>
                </button>
                <div className="min-w-0 flex-1">
                  <div className="truncate text-xs font-semibold text-white">{cand.title}</div>
                  <div className="truncate text-[11px] text-[#92929e]">
                    {cand.artist} • {formatTime(cand.duration_sec)}
                  </div>
                  <div className="mt-0.5 flex items-center gap-1.5 text-[10px] text-[#92929e]">
                    <span
                      className="h-1.5 w-1.5 rounded-full"
                      style={{
                        backgroundColor: cand.source === "soundcloud" ? "#ff5500" : "#ff3333",
                      }}
                    />
                    <span>{cand.source === "soundcloud" ? "SoundCloud" : "YT Music"}</span>
                    {cand.is_official_audio && (
                      <span className="text-emerald-400 font-semibold">• Official</span>
                    )}
                  </div>
                </div>
                <button
                  onClick={() => {
                    releasePreview();
                    onConfirm(cand);
                  }}
                  className="shrink-0 inline-flex items-center gap-1 rounded-lg px-3 py-1.5 text-xs font-bold theme-transition"
                  style={{ backgroundColor: "var(--acc)", color: "var(--acc-fg)" }}
                >
                  <Check className="h-3.5 w-3.5" />
                  Yes
                </button>
              </div>
            );
          })}
        </div>
      </div>
    </div>
  );
}
