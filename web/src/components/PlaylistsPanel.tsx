import { useEffect, useState } from "react";
import { ArrowLeft, Link2, ListMusic, ListStart, Loader2, LogIn, LogOut, Pause, Play, Plus, Repeat, Trash2 } from "lucide-react";
import type { PlaylistDetail, PlaylistSummary, SpotifyMe, Track } from "../types";
import { api, formatTime } from "../lib/api";
import { canPreviewTrack, trackPreviewKey } from "../lib/useTrackPreview";

const SAVED_PLAYLISTS_KEY = "dj_saved_playlists_v1";

interface Props {
  roomCode: string;
  isHost: boolean;
  canControl?: boolean;
  onQueueTrack: (track: Track, playNext?: boolean) => Promise<void>;
  onSetFallback?: (source: "spotify" | "ytmusic" | "soundcloud", playlistId: string) => Promise<void>;
  onError: (msg: string) => void;
  previewKey?: string | null;
  onTogglePreview?: (track: Track) => void;
}

function sourceDotColor(source: string): string {
  if (source === "spotify") return "#1ed760";
  if (source === "soundcloud") return "#ff5500";
  return "#ff3333";
}

export function PlaylistsPanel({
  roomCode,
  isHost,
  canControl = false,
  onQueueTrack,
  onSetFallback,
  onError,
  previewKey,
  onTogglePreview,
}: Props) {
  const [spotifyMe, setSpotifyMe] = useState<SpotifyMe | null>(null);
  const [spotifyPlaylists, setSpotifyPlaylists] = useState<PlaylistSummary[]>([]);
  const [savedPlaylists, setSavedPlaylists] = useState<PlaylistSummary[]>(() => {
    try {
      return JSON.parse(localStorage.getItem(SAVED_PLAYLISTS_KEY) || "[]");
    } catch {
      return [];
    }
  });

  const [importUrl, setImportUrl] = useState("");
  const [importing, setImporting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [activePlaylist, setActivePlaylist] = useState<PlaylistDetail | null>(null);
  const [loadingPlaylist, setLoadingPlaylist] = useState(false);
  const [addingTrackId, setAddingTrackId] = useState<string | null>(null);
  const [settingFallback, setSettingFallback] = useState(false);

  useEffect(() => {
    try {
      localStorage.setItem(SAVED_PLAYLISTS_KEY, JSON.stringify(savedPlaylists));
    } catch {
      // ignore storage errors in restricted/private mode
    }
  }, [savedPlaylists]);

  useEffect(() => {
    api
      .spotifyMe()
      .then((me) => {
        setSpotifyMe(me);
        if (me.connected) {
          api.spotifyMyPlaylists().then(setSpotifyPlaylists).catch(() => {});
        }
      })
      .catch(() => {});
  }, []);

  const handleImport = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!importUrl.trim()) return;
    setImporting(true);
    setError(null);
    try {
      const res = await api.importPlaylist(importUrl.trim());
      if (res.kind === "playlist" && res.detail) {
        const pl = res.detail.playlist;
        setSavedPlaylists((prev) => {
          const exists = prev.some((p) => p.source === pl.source && p.id === pl.id);
          return exists ? prev : [pl, ...prev];
        });
        setActivePlaylist(res.detail);
      }
      setImportUrl("");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not import playlist");
    } finally {
      setImporting(false);
    }
  };

  const openPlaylist = async (pl: PlaylistSummary) => {
    setLoadingPlaylist(true);
    setError(null);
    try {
      const idOrUrl = pl.source === "soundcloud" && pl.url ? pl.url : pl.id;
      const detail = await api.getPlaylistDetail(pl.source, idOrUrl);
      setActivePlaylist(detail);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not open playlist");
    } finally {
      setLoadingPlaylist(false);
    }
  };

  const removeSaved = (pl: PlaylistSummary) => {
    setSavedPlaylists((prev) => prev.filter((p) => !(p.source === pl.source && p.id === pl.id)));
  };

  if (activePlaylist) {
    return (
      <div className="space-y-2.5">
        <div className="flex items-center gap-2.5">
          <button
            onClick={() => setActivePlaylist(null)}
            aria-label="Back to playlists"
            className="rounded-lg border border-white/12 bg-[#111115] hover:bg-[#19191f] p-2 text-zinc-200"
          >
            <ArrowLeft className="h-4 w-4" />
          </button>
          <div className="min-w-0 flex-1">
            <h3 className="text-sm font-bold truncate text-white">{activePlaylist.playlist.name}</h3>
            <p className="text-[11px] text-[#92929e]">
              {activePlaylist.tracks.length} tracks • Tap + to queue
            </p>
          </div>
          {isHost && onSetFallback && (
            <button
              disabled={settingFallback}
              onClick={async () => {
                setSettingFallback(true);
                try {
                  const pl = activePlaylist.playlist;
                  const idOrUrl = pl.source === "soundcloud" && pl.url ? pl.url : pl.id;
                  await onSetFallback(pl.source, idOrUrl);
                } catch (err) {
                  onError(err instanceof Error ? err.message : "Could not set fallback playlist");
                } finally {
                  setSettingFallback(false);
                }
              }}
              className="shrink-0 inline-flex items-center gap-1.5 rounded-lg disabled:opacity-50 px-3 py-1.5 text-xs font-bold theme-transition"
              style={{ backgroundColor: "var(--acc)", color: "var(--acc-fg)" }}
            >
              {settingFallback ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Repeat className="h-3.5 w-3.5" />}
              Set Auto-DJ
            </button>
          )}
        </div>

        <div className="divide-y divide-white/8 rounded-xl border border-white/10 bg-[#111115] overflow-hidden">
          {activePlaylist.tracks.map((track, idx) => {
            const busy = addingTrackId === track.id;
            const previewable = Boolean(onTogglePreview && canPreviewTrack(track));
            const isPreviewing = previewable && previewKey === trackPreviewKey(track);
            return (
              <div
                key={`${track.source}:${track.id}:${idx}`}
                className={`flex items-center gap-2.5 px-3 py-2 ${track.is_preview_only ? "opacity-45" : ""}`}
              >
                {previewable ? (
                  <button
                    type="button"
                    onClick={() => onTogglePreview?.(track)}
                    title={isPreviewing ? "Stop preview" : "Preview 15s"}
                    aria-label={isPreviewing ? `Stop preview of ${track.title}` : `Preview ${track.title}`}
                    className="relative h-10 w-10 rounded-md overflow-hidden shrink-0 bg-[#19191f] group"
                  >
                    {track.artwork_url ? (
                      <img src={track.artwork_url} alt="" loading="lazy" className="h-full w-full object-cover" />
                    ) : (
                      <div className="h-full w-full flex items-center justify-center">
                        <ListMusic className="h-4 w-4 text-zinc-500" />
                      </div>
                    )}
                    <span
                      className={`absolute inset-0 flex items-center justify-center bg-black/55 transition ${
                        isPreviewing ? "opacity-100" : "opacity-0 group-hover:opacity-100"
                      }`}
                    >
                      {isPreviewing ? (
                        <Pause className="h-3.5 w-3.5 text-white fill-white" />
                      ) : (
                        <Play className="h-3.5 w-3.5 text-white fill-white" />
                      )}
                    </span>
                  </button>
                ) : track.artwork_url ? (
                  <img
                    src={track.artwork_url}
                    alt=""
                    loading="lazy"
                    className="h-10 w-10 rounded-md object-cover shrink-0 bg-[#19191f]"
                  />
                ) : (
                  <div className="h-10 w-10 rounded-md bg-[#19191f] flex items-center justify-center shrink-0">
                    <ListMusic className="h-4 w-4 text-zinc-500" />
                  </div>
                )}
                <div className="min-w-0 flex-1">
                  <div className="truncate text-[13px] font-semibold text-white">{track.title}</div>
                  <div className="truncate text-[11px] text-[#92929e]">
                    {track.artist}
                    {track.duration_sec > 0 ? ` • ${formatTime(track.duration_sec)}` : ""}
                    {track.is_preview_only ? " • Go+ Preview Only" : ""}
                  </div>
                </div>
                <div className="flex items-center gap-1 shrink-0">
                  {canControl && (
                    <button
                      disabled={busy || track.is_preview_only}
                      title="Play next"
                      aria-label={`Play ${track.title} next`}
                      onClick={async () => {
                        setAddingTrackId(track.id);
                        try {
                          await onQueueTrack(track, true);
                        } catch (err) {
                          onError(err instanceof Error ? err.message : "Failed to queue song");
                        } finally {
                          setAddingTrackId(null);
                        }
                      }}
                      className="rounded-lg border border-white/12 bg-[#19191f] hover:bg-[#22222a] disabled:opacity-40 p-2 text-zinc-300 hover:text-white"
                    >
                      <ListStart className="h-3.5 w-3.5" />
                    </button>
                  )}
                  <button
                    disabled={busy || track.is_preview_only}
                    aria-label={`Queue ${track.title}`}
                    onClick={async () => {
                      setAddingTrackId(track.id);
                      try {
                        await onQueueTrack(track);
                      } catch (err) {
                        onError(err instanceof Error ? err.message : "Failed to queue song");
                      } finally {
                        setAddingTrackId(null);
                      }
                    }}
                    className="rounded-lg border border-white/15 bg-[#19191f] hover:bg-[#22222a] disabled:opacity-40 p-2 text-white"
                  >
                    {busy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Plus className="h-3.5 w-3.5" />}
                  </button>
                </div>
              </div>
            );
          })}
        </div>
      </div>
    );
  }

  return (
    <div className="space-y-3">
      <form onSubmit={handleImport} className="rounded-xl border border-white/10 bg-[#111115] p-3.5 space-y-2.5">
        <div>
          <div className="font-bold text-xs flex items-center gap-1.5 text-white">
            <Link2 className="h-3.5 w-3.5" style={{ color: "var(--acc)" }} />
            Import Playlist
          </div>
        </div>
        <div className="flex gap-1.5">
          <input
            value={importUrl}
            onChange={(e) => setImportUrl(e.target.value)}
            placeholder="https://open.spotify.com/playlist/..."
            className="flex-1 min-w-0 rounded-lg border border-white/15 bg-[#070709] px-3 py-2 text-base sm:text-xs text-white placeholder:text-zinc-600 focus:border-white/40 focus:outline-none"
          />
          <button
            type="submit"
            disabled={importing}
            className="shrink-0 rounded-lg px-3.5 py-2 text-xs font-bold theme-transition disabled:opacity-50"
            style={{ backgroundColor: "var(--acc)", color: "var(--acc-fg)" }}
          >
            {importing ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : "Load"}
          </button>
        </div>
        {error && <p className="text-xs text-rose-400">{error}</p>}
      </form>

      {loadingPlaylist && (
        <div className="flex items-center justify-center py-6 text-[#92929e] gap-2 text-xs">
          <Loader2 className="h-4 w-4 animate-spin" /> Loading tracks...
        </div>
      )}

      {savedPlaylists.length > 0 && (
        <div className="space-y-1.5">
          <div className="text-[10px] font-bold uppercase tracking-[0.12em] text-[#92929e] px-0.5">
            Saved Playlists
          </div>
          <div className="divide-y divide-white/8 rounded-xl border border-white/10 bg-[#111115] overflow-hidden">
            {savedPlaylists.map((pl) => (
              <div key={`${pl.source}:${pl.id}`} className="flex items-center gap-2 px-3 py-2">
                <button
                  onClick={() => openPlaylist(pl)}
                  className="flex items-center gap-2.5 min-w-0 flex-1 text-left"
                >
                  {pl.artwork_url ? (
                    <img src={pl.artwork_url} alt="" className="h-10 w-10 rounded-md object-cover shrink-0" />
                  ) : (
                    <div className="h-10 w-10 rounded-md bg-[#19191f] flex items-center justify-center shrink-0">
                      <ListMusic className="h-4 w-4 text-zinc-400" />
                    </div>
                  )}
                  <div className="min-w-0">
                    <div className="truncate text-[13px] font-semibold text-white">{pl.name}</div>
                    <div className="flex items-center gap-1.5 text-[11px] text-[#92929e] uppercase">
                      <span
                        className="h-1.5 w-1.5 rounded-full"
                        style={{ backgroundColor: sourceDotColor(pl.source) }}
                      />
                      {pl.source}
                    </div>
                  </div>
                </button>
                <button
                  onClick={() => removeSaved(pl)}
                  className="p-1.5 text-[#92929e] hover:text-rose-400"
                  title="Remove saved playlist"
                >
                  <Trash2 className="h-3.5 w-3.5" />
                </button>
              </div>
            ))}
          </div>
        </div>
      )}

      {/* Optional Spotify OAuth (only shown when configured in .env) */}
      {(spotifyMe?.oauth_enabled || spotifyMe?.connected) && (
        <div className="rounded-xl border border-white/10 bg-[#111115] p-3.5">
          <div className="flex items-center justify-between gap-3">
            <div className="min-w-0">
              <div className="font-bold text-xs flex items-center gap-1.5 text-white">
                <span className="h-2 w-2 rounded-full bg-[#1ed760]" />
                Spotify Account
              </div>
              <p className="text-[11px] text-[#92929e] mt-0.5">
                {spotifyMe?.connected
                  ? `Connected as ${spotifyMe.profile?.display_name}`
                  : "Log in for private playlists & Liked Songs."}
              </p>
            </div>
            {spotifyMe?.connected ? (
              <button
                onClick={async () => {
                  try {
                    await api.spotifyLogout();
                    setSpotifyMe((s) => (s ? { ...s, connected: false, profile: null } : s));
                    setSpotifyPlaylists([]);
                  } catch (err) {
                    onError(err instanceof Error ? err.message : "Could not log out of Spotify");
                  }
                }}
                className="shrink-0 inline-flex items-center gap-1 rounded-lg border border-white/12 bg-[#19191f] hover:bg-[#22222a] px-2.5 py-1.5 text-[11px] font-semibold text-white"
              >
                <LogOut className="h-3.5 w-3.5" /> Logout
              </button>
            ) : (
              <a
                href={`/api/spotify/login?return_to=${encodeURIComponent(`/?room=${roomCode}`)}`}
                className="shrink-0 inline-flex items-center gap-1 rounded-lg bg-[#1ed760] hover:bg-[#19c255] px-3 py-1.5 text-[11px] font-bold text-[#070709]"
              >
                <LogIn className="h-3.5 w-3.5" /> Login
              </a>
            )}
          </div>

          {spotifyPlaylists.length > 0 && (
            <div className="mt-3 divide-y divide-white/8 rounded-lg border border-white/8 bg-[#070709] overflow-hidden">
              {spotifyPlaylists.map((pl) => (
                <button
                  key={pl.id}
                  onClick={() => openPlaylist(pl)}
                  className="w-full flex items-center gap-2.5 hover:bg-white/5 px-2.5 py-2 text-left transition"
                >
                  {pl.artwork_url ? (
                    <img src={pl.artwork_url} alt="" className="h-9 w-9 rounded-md object-cover shrink-0" />
                  ) : (
                    <div className="h-9 w-9 rounded-md bg-emerald-500/15 text-emerald-300 flex items-center justify-center shrink-0">
                      <ListMusic className="h-4 w-4" />
                    </div>
                  )}
                  <div className="min-w-0 flex-1">
                    <div className="truncate text-xs font-semibold text-white">{pl.name}</div>
                    <div className="truncate text-[10.5px] text-[#92929e]">
                      {pl.track_count != null ? `${pl.track_count} tracks` : "Spotify"}
                    </div>
                  </div>
                </button>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
