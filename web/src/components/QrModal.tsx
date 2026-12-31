import { useEffect, useRef, useState } from "react";
import { QRCodeSVG } from "qrcode.react";
import { Check, Copy, Crown, Users, X } from "lucide-react";
import type { RoomState } from "../types";
import { copyText } from "../lib/copyText";

interface Props {
  room: RoomState;
  memberId: string;
  isHost: boolean;
  onTransferHost: (memberId: string) => void;
  onClaimHost: () => void;
  onClearMemberTracks?: (memberId: string) => void;
  onKickMember?: (memberId: string) => void;
  onClose: () => void;
}

export function QrModal({
  room,
  memberId,
  isHost,
  onTransferHost,
  onClaimHost,
  onClearMemberTracks,
  onKickMember,
  onClose,
}: Props) {
  const [copied, setCopied] = useState(false);
  const [copyFailed, setCopyFailed] = useState(false);
  const [confirmKickId, setConfirmKickId] = useState<string | null>(null);
  const copyTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const kickTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const joinUrl = `${window.location.origin}/?room=${room.room_code}`;

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      if (copyTimerRef.current) clearTimeout(copyTimerRef.current);
      if (kickTimerRef.current) clearTimeout(kickTimerRef.current);
    };
  }, [onClose]);

  const copyLink = async () => {
    const ok = await copyText(joinUrl);
    setCopied(ok);
    setCopyFailed(!ok);
    if (copyTimerRef.current) clearTimeout(copyTimerRef.current);
    copyTimerRef.current = setTimeout(() => {
      copyTimerRef.current = null;
      setCopied(false);
      setCopyFailed(false);
    }, 1800);
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/80 backdrop-blur-sm p-4"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label="Invite friends"
        className="w-full max-w-sm rounded-2xl border border-white/12 bg-[#111115] p-5 shadow-2xl"
      >
        <div className="flex items-center justify-between mb-4">
          <div>
            <h3 className="text-base font-bold text-white">Invite Friends</h3>
            <p className="text-[11px] text-[#92929e]">Scan to join & queue from any phone</p>
          </div>
          <button
            onClick={onClose}
            aria-label="Close invite dialog"
            className="rounded-lg p-2 text-[#92929e] hover:bg-white/8 hover:text-white"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="flex flex-col items-center rounded-xl bg-white p-4 mb-3">
          <QRCodeSVG value={joinUrl} size={184} level="M" />
          <div className="mt-2.5 text-center">
            <div className="text-[10px] font-bold uppercase tracking-[0.16em] text-zinc-500">Room Code</div>
            <div className="font-mono text-2xl font-black tracking-[0.22em] text-[#070709]">{room.room_code}</div>
          </div>
        </div>

        <button
          onClick={copyLink}
          className="w-full mb-4 flex items-center justify-center gap-2 rounded-lg border border-white/12 bg-[#19191f] hover:bg-[#22222a] px-3 py-2 text-xs font-semibold text-white"
        >
          {copied ? <Check className="h-3.5 w-3.5 shrink-0 text-emerald-400" /> : <Copy className="h-3.5 w-3.5 shrink-0" />}
          <span className="truncate">{copied ? "Copied Join Link" : copyFailed ? "Select URL manually" : joinUrl}</span>
        </button>

        <div className="border-t border-white/8 pt-3.5">
          <div className="flex items-center justify-between mb-2">
            <div className="flex items-center gap-1.5 text-[10.5px] font-bold uppercase tracking-wider text-[#92929e]">
              <Users className="h-3.5 w-3.5" />
              In Room ({room.members.filter((m) => m.online).length})
            </div>
            {!isHost && room.can_claim_host && (
              <button
                onClick={onClaimHost}
                className="text-xs font-semibold"
                style={{ color: "var(--acc)" }}
              >
                Take Over Host
              </button>
            )}
          </div>
          <div className="max-h-40 overflow-y-auto space-y-1">
            {room.members.map((m) => {
              const queuedByMember = room.queue.filter((it) => it.added_by_id === m.user_id).length;
              const confirmingKick = confirmKickId === m.user_id;
              return (
                <div
                  key={m.user_id}
                  className="flex items-center justify-between gap-2 rounded-lg bg-[#070709] px-3 py-2 text-xs"
                >
                  <div className="flex items-center gap-2 min-w-0">
                    <span
                      className={`h-1.5 w-1.5 rounded-full shrink-0 ${m.online ? "bg-emerald-400" : "bg-zinc-600"}`}
                    />
                    {m.is_host && <Crown className="h-3.5 w-3.5 text-amber-400 shrink-0" />}
                    <span className="truncate font-medium text-white">
                      {m.name} {m.user_id === memberId ? "(you)" : ""}
                    </span>
                  </div>
                  {isHost && !m.is_host && (
                    <div className="flex items-center gap-1 shrink-0">
                      {onClearMemberTracks && queuedByMember > 0 && (
                        <button
                          onClick={() => onClearMemberTracks(m.user_id)}
                          title={`Clear ${queuedByMember} queued song(s) by ${m.name}`}
                          className="text-[10.5px] rounded-md border border-white/12 bg-[#19191f] hover:bg-[#22222a] px-2 py-1 text-zinc-300 shrink-0"
                        >
                          Clear ({queuedByMember})
                        </button>
                      )}
                      <button
                        onClick={() => onTransferHost(m.user_id)}
                        className="text-[10.5px] rounded-md border border-white/12 bg-[#19191f] hover:bg-[#22222a] px-2 py-1 text-zinc-200 shrink-0"
                      >
                        Host
                      </button>
                      {onKickMember && (
                        <button
                          onClick={() => {
                            if (confirmingKick) {
                              if (kickTimerRef.current) clearTimeout(kickTimerRef.current);
                              setConfirmKickId(null);
                              onKickMember(m.user_id);
                            } else {
                              setConfirmKickId(m.user_id);
                              if (kickTimerRef.current) clearTimeout(kickTimerRef.current);
                              kickTimerRef.current = setTimeout(() => setConfirmKickId(null), 3000);
                            }
                          }}
                          className={`text-[10.5px] rounded-md border px-2 py-1 shrink-0 ${
                            confirmingKick
                              ? "border-rose-500/60 bg-rose-500/20 text-rose-200 font-bold"
                              : "border-white/12 bg-[#19191f] hover:bg-rose-500/15 hover:text-rose-300 text-zinc-400"
                          }`}
                        >
                          {confirmingKick ? "Kick?" : "Kick"}
                        </button>
                      )}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        </div>
      </div>
    </div>
  );
}
