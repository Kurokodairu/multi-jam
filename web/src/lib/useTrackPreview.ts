import { useCallback, useEffect, useRef, useState, type RefObject } from "react";
import type { Track } from "../types";

export function canPreviewTrack(track: Track): boolean {
  if (track.is_preview_only) return false;
  const src = track.playback_source || (track.source === "soundcloud" ? "soundcloud" : track.source === "ytmusic" ? "ytmusic" : null);
  const id = track.playback_id || (src ? track.id : null);
  return Boolean(src && id);
}

export function trackPreviewKey(track: Track): string {
  return `${track.source}:${track.playback_id || track.id}`;
}

export function useTrackPreview(roomAudioRef?: RefObject<HTMLAudioElement | null>) {
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const seqRef = useRef(0);
  const mutedByPreviewRef = useRef(false);
  const [previewKey, setPreviewKey] = useState<string | null>(null);

  const restoreRoomMute = useCallback(() => {
    if (mutedByPreviewRef.current && roomAudioRef?.current) {
      roomAudioRef.current.muted = false;
    }
    mutedByPreviewRef.current = false;
  }, [roomAudioRef]);

  const stopPreview = useCallback(() => {
    ++seqRef.current;
    const el = audioRef.current;
    if (el) {
      el.pause();
      el.removeAttribute("src");
      el.load();
    }
    restoreRoomMute();
    setPreviewKey(null);
  }, [restoreRoomMute]);

  useEffect(() => {
    return () => {
      ++seqRef.current;
      const el = audioRef.current;
      if (el) {
        el.pause();
        el.removeAttribute("src");
        el.load();
      }
      if (mutedByPreviewRef.current && roomAudioRef?.current) {
        roomAudioRef.current.muted = false;
      }
      mutedByPreviewRef.current = false;
    };
  }, [roomAudioRef]);

  const togglePreview = useCallback(
    (track: Track) => {
      if (!canPreviewTrack(track)) return;
      const key = trackPreviewKey(track);
      if (previewKey === key) {
        stopPreview();
        return;
      }
      const seq = ++seqRef.current;
      if (!audioRef.current) {
        audioRef.current = new Audio();
      }
      const el = audioRef.current;
      el.onended = () => {
        if (seqRef.current === seq) {
          restoreRoomMute();
          setPreviewKey(null);
        }
      };
      el.onerror = () => {
        if (seqRef.current === seq) {
          restoreRoomMute();
          setPreviewKey(null);
        }
      };
      const src = track.playback_source || (track.source === "soundcloud" ? "soundcloud" : "ytmusic");
      const id = track.playback_id || track.id;
      if (roomAudioRef?.current && !roomAudioRef.current.paused && !roomAudioRef.current.muted) {
        roomAudioRef.current.muted = true;
        mutedByPreviewRef.current = true;
      }
      el.src = `/api/preview?source=${encodeURIComponent(src)}&id=${encodeURIComponent(id)}`;
      setPreviewKey(key);
      el.play().catch(() => {
        if (seqRef.current === seq) {
          restoreRoomMute();
          setPreviewKey(null);
        }
      });
    },
    [previewKey, restoreRoomMute, roomAudioRef, stopPreview]
  );

  return { previewKey, togglePreview, stopPreview };
}
