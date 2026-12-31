import { Suspense, lazy, useEffect, useRef, useState } from "react";
import {
  ArrowUp,
  Check,
  CheckCircle2,
  ChevronsUp,
  Copy,
  Disc3,
  Headphones,
  History,
  ListStart,
  Loader2,
  Pause,
  Play,
  Plus,
  QrCode,
  Radio,
  RefreshCw,
  Shuffle,
  SkipForward,
  Sparkles,
  Trash2,
  Tv,
  Users,
  Volume2,
  VolumeX,
  WifiOff,
} from "lucide-react";
import type { QueueItem, ResolveResult, RoomMessage, RoomState, Track } from "./types";
import { api, formatTime } from "./lib/api";
import {
  ActiveTransport,
  AudioTransport,
  PartyAudioReceiver,
  clearMediaSession,
  isSupersededError,
  updateMediaSession,
} from "./lib/audioPlayer";
import { copyText } from "./lib/copyText";
import { canPreviewTrack, trackPreviewKey, useTrackPreview } from "./lib/useTrackPreview";
import { paletteToStyle, useArtworkTheme } from "./lib/artworkTheme";
import { PlaybackProgress } from "./components/PlaybackProgress";
import { usePositionStore } from "./lib/position";

const ConfirmMatchModal = lazy(() =>
  import("./components/ConfirmMatchModal").then((m) => ({ default: m.ConfirmMatchModal }))
);
const QrModal = lazy(() =>
  import("./components/QrModal").then((m) => ({ default: m.QrModal }))
);
const PlaylistsPanel = lazy(() =>
  import("./components/PlaylistsPanel").then((m) => ({ default: m.PlaylistsPanel }))
);
const TvView = lazy(() =>
  import("./components/TvView").then((m) => ({ default: m.TvView }))
);

interface StoredSession {
  memberId: string;
  memberToken: string;
}

function loadRoomSession(code: string): StoredSession | null {
  try {
    const raw = localStorage.getItem(`dj_session_${code.toUpperCase()}`);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (parsed?.memberId && parsed?.memberToken) return parsed;
  } catch {
    // ignore
  }
  return null;
}

function saveRoomSession(code: string, session: StoredSession): void {
  try {
    localStorage.setItem(`dj_session_${code.toUpperCase()}`, JSON.stringify(session));
  } catch {
    // ignore
  }
}

function clearRoomSession(code: string): void {
  try {
    localStorage.removeItem(`dj_session_${code.toUpperCase()}`);
  } catch {
    // ignore
  }
}

function sourceDotColor(source: Track["source"]): string {
  if (source === "spotify") return "#1ed760";
  if (source === "soundcloud") return "#ff5500";
  return "#ff3333";
}

function sourceLabel(source: Track["source"]): string {
  if (source === "spotify") return "Spotify";
  if (source === "soundcloud") return "SoundCloud";
  return "YT Music";
}

export function App() {
  const [nickname, setNickname] = useState(() => {
    try {
      return localStorage.getItem("dj_nickname_v1") || "";
    } catch {
      return "";
    }
  });
  const [initialUrlRoom] = useState(() => {
    const params = new URLSearchParams(window.location.search);
    return (params.get("room") || "").trim().toUpperCase();
  });
  const [joinCode, setJoinCode] = useState(initialUrlRoom);
  // Keep lobby layout stable while typing/deleting so the room code input never unmounts and closes mobile keyboards
  const [joinFirst] = useState(() => Boolean(initialUrlRoom));

  const [room, setRoom] = useState<RoomState | null>(null);
  const position = usePositionStore();
  const showRoom = (next: RoomState) => {
    position.set(next.playback.position_sec);
    setRoom(next);
  };
  const [memberId, setMemberId] = useState<string>("");
  const [memberToken, setMemberToken] = useState<string>("");
  const [wsConnected, setWsConnected] = useState(false);

  const [lobbyError, setLobbyError] = useState<string | null>(null);
  const [busyLobby, setBusyLobby] = useState(false);

  const [tab, setTab] = useState<"queue" | "search" | "playlists">("queue");
  const [tvMode, setTvMode] = useState(() => window.location.pathname === "/tv");
  const [showQr, setShowQr] = useState(false);
  const [toast, setToast] = useState<string | null>(null);

  // Vibe recommendations (shown inside Search when query is empty)
  const [vibeRecs, setVibeRecs] = useState<Track[]>([]);
  const [vibeSeed, setVibeSeed] = useState<string | null>(null);
  const [loadingVibe, setLoadingVibe] = useState(false);

  // Search state (instant debounced search-as-you-type + progressive per-source streaming + local cache)
  const [searchQuery, setSearchQuery] = useState("");
  const [searchSource, setSearchSource] = useState<"all" | "ytmusic" | "soundcloud">("all");
  const [searchResults, setSearchResults] = useState<Track[]>([]);
  const [searching, setSearching] = useState(false);
  const [searchedQuery, setSearchedQuery] = useState("");
  const [searchError, setSearchError] = useState<string | null>(null);
  const [addingId, setAddingId] = useState<string | null>(null);
  const [confirmModal, setConfirmModal] = useState<ResolveResult | null>(null);
  const [fallbackUrlInput, setFallbackUrlInput] = useState("");
  const [settingFallback, setSettingFallback] = useState(false);
  const [showAutoDjInput, setShowAutoDjInput] = useState(false);
  const [showHistory, setShowHistory] = useState(false);
  const [historyItems, setHistoryItems] = useState<QueueItem[]>([]);
  const [loadingHistory, setLoadingHistory] = useState(false);
  const [copiedSetlist, setCopiedSetlist] = useState(false);
  const [confirmClearQueue, setConfirmClearQueue] = useState(false);
  const [skipping, setSkipping] = useState(false);
  const [volumeDraft, setVolumeDraft] = useState<number | null>(null);
  const volumeDraftRef = useRef<number | null>(null);
  const lastVolumeSentAtRef = useRef(0);
  const searchCacheRef = useRef<Map<string, Track[]>>(new Map());
  const searchAbortRef = useRef<AbortController | null>(null);
  const vibeAbortRef = useRef<AbortController | null>(null);
  const toastTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const clearQueueTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const autoRejoinAbortRef = useRef<AbortController | null>(null);
  const manualLobbyActionRef = useRef(false);
  volumeDraftRef.current = volumeDraft;

  const cacheSearch = (key: string, val: Track[]) => {
    if (searchCacheRef.current.size >= 50) {
      const oldest = searchCacheRef.current.keys().next().value;
      if (oldest) searchCacheRef.current.delete(oldest);
    }
    searchCacheRef.current.set(key, val);
  };

  // Audio receiver state
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const receiverRef = useRef<PartyAudioReceiver | null>(null);
  const { previewKey, togglePreview, stopPreview } = useTrackPreview(audioRef);
  const [listening, setListening] = useState(false);
  const [audioPausedExternally, setAudioPausedExternally] = useState(false);
  const [connectingAudio, setConnectingAudio] = useState(false);
  const [activeTransport, setActiveTransport] = useState<ActiveTransport>("off");
  const [preferredTransport, setPreferredTransport] = useState<AudioTransport>("auto");
  const reconnectTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const audioRetryAttemptRef = useRef(0);
  const roomRef = useRef<RoomState | null>(null);
  const preferredTransportRef = useRef<AudioTransport>("auto");
  const listeningRef = useRef(false);

  roomRef.current = room;
  preferredTransportRef.current = preferredTransport;
  listeningRef.current = listening;

  const currentTrackArt = room?.playback.current_item?.track.artwork_url || null;
  const palette = useArtworkTheme(currentTrackArt);

  const showToast = (msg: string) => {
    if (toastTimerRef.current) clearTimeout(toastTimerRef.current);
    setToast(msg);
    toastTimerRef.current = setTimeout(() => {
      toastTimerRef.current = null;
      setToast(null);
    }, 3500);
  };

  useEffect(() => {
    return () => {
      if (toastTimerRef.current) clearTimeout(toastTimerRef.current);
      if (clearQueueTimerRef.current) clearTimeout(clearQueueTimerRef.current);
      vibeAbortRef.current?.abort();
    };
  }, []);

  useEffect(() => {
    try {
      if (nickname) localStorage.setItem("dj_nickname_v1", nickname);
    } catch {
      // ignore storage errors in restricted/private mode
    }
  }, [nickname]);

  // Handle ?spotify_error=... or returning to a room with an existing saved session
  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const spErr = params.get("spotify_error");
    if (spErr) {
      showToast(`Spotify login: ${spErr}`);
    }
    const code = params.get("room")?.trim().toUpperCase();
    if (code && !room) {
      setJoinCode(code);
      const saved = loadRoomSession(code);
      if (saved) {
        const ctrl = new AbortController();
        autoRejoinAbortRef.current = ctrl;
        api
          .getRoom(code, ctrl.signal)
          .then((r) => {
            if (ctrl.signal.aborted || manualLobbyActionRef.current) return;
            setMemberId(saved.memberId);
            setMemberToken(saved.memberToken);
            showRoom(r);
          })
          .catch((err) => {
            const status = (err as { status?: number })?.status;
            // Only clear saved host/member session when the room is actually gone (404)
            if (!ctrl.signal.aborted && !manualLobbyActionRef.current && status === 404) {
              clearRoomSession(code);
            }
          });
        return () => ctrl.abort();
      }
    }
  }, []);

  // Disconnect phone audio cleanly whenever entering TV mode so <audio> unmount never leaves a stale receiver
  useEffect(() => {
    if (!tvMode) return;
    if (reconnectTimerRef.current) {
      clearTimeout(reconnectTimerRef.current);
      reconnectTimerRef.current = null;
    }
    audioRetryAttemptRef.current = 0;
    const prev = receiverRef.current;
    receiverRef.current = null;
    if (prev) {
      prev.disconnectSync();
    }
    stopPreview();
    clearMediaSession();
    setListening(false);
    setAudioPausedExternally(false);
    setActiveTransport("off");
    setWsConnected(false);
  }, [tvMode]);

  // WebSocket sync with exponential backoff, pong watchdog, and automatic exit if room no longer exists (404)
  useEffect(() => {
    if (!room?.room_code || !memberToken || tvMode) return;
    let closed = false;
    let ws: WebSocket | null = null;
    let retryTimer: ReturnType<typeof setTimeout> | null = null;
    let pingTimer: ReturnType<typeof setInterval> | null = null;
    let attempt = 0;
    let lastMsgAt = Date.now();

    const connect = () => {
      if (closed) return;
      const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
      // Authenticate via first JSON frame so long-lived member tokens stay out of proxy/access logs
      ws = new WebSocket(`${proto}//${window.location.host}/ws/${room.room_code}?ticks=1`);

      ws.onopen = () => {
        attempt = 0;
        lastMsgAt = Date.now();
        ws?.send(
          JSON.stringify({
            type: "auth",
            token: memberToken,
            name: nickname.trim() || "Guest",
          })
        );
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
          if ("type" in msg) {
            if (msg.type === "tick") position.set(msg.position_sec);
          } else showRoom(msg);
        } catch {
          // ignore
        }
      };

      ws.onclose = async (ev) => {
        setWsConnected(false);
        if (pingTimer) clearInterval(pingTimer);
        if (closed) return;

        if (ev.code === 4404 || ev.code === 4401) {
          clearRoomSession(room.room_code);
          receiverRef.current?.disconnectSync();
          clearMediaSession();
          setListening(false);
          setAudioPausedExternally(false);
          setActiveTransport("off");
          setRoom(null);
          setLobbyError(ev.reason || "That party room has ended. Start a new room or rejoin.");
          return;
        }

        try {
          await api.getRoom(room.room_code);
        } catch (err) {
          if (closed) return;
          const status = (err as { status?: number })?.status;
          if (status === 404) {
            clearRoomSession(room.room_code);
            await receiverRef.current?.disconnect();
            clearMediaSession();
            setListening(false);
            setActiveTransport("off");
            setRoom(null);
            setLobbyError("That party room has ended.");
            return;
          }
        }
        if (closed) return;

        const delay = Math.min(15000, 1000 * Math.pow(1.8, attempt++)) + Math.random() * 500;
        retryTimer = setTimeout(connect, delay);
      };
    };

    const wakeWs = () => {
      if (closed || (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING))) {
        return;
      }
      if (retryTimer) clearTimeout(retryTimer);
      attempt = 0;
      connect();
    };
    const onOnline = () => wakeWs();
    const onVis = () => {
      if (document.visibilityState === "visible") wakeWs();
    };
    window.addEventListener("online", onOnline);
    document.addEventListener("visibilitychange", onVis);

    connect();
    return () => {
      closed = true;
      window.removeEventListener("online", onOnline);
      document.removeEventListener("visibilitychange", onVis);
      if (retryTimer) clearTimeout(retryTimer);
      if (pingTimer) clearInterval(pingTimer);
      ws?.close();
    };
  }, [room?.room_code, memberToken, tvMode]);

  const isHost = Boolean(room && memberId && room.host_id === memberId);
  const canControl = Boolean(isHost || room?.open_controls);

  const safeControl = async (
    action:
      | "play"
      | "pause"
      | "skip"
      | "seek"
      | "crossfade"
      | "volume"
      | "fair_queue"
      | "open_controls"
      | "transfer_host"
      | "claim_host"
      | "clear_queue"
      | "clear_member_tracks"
      | "kick_member",
    value?: number | string | boolean
  ): Promise<boolean> => {
    if (!room || !memberToken) return false;
    try {
      await api.control(room.room_code, memberToken, action, value);
      return true;
    } catch (err) {
      showToast(err instanceof Error ? err.message : "Action failed");
      return false;
    }
  };

  const fetchHistory = async (code: string) => {
    setLoadingHistory(true);
    try {
      const fresh = await api.getRoom(code);
      setHistoryItems(fresh.history || []);
    } catch {
      // ignore
    } finally {
      setLoadingHistory(false);
    }
  };

  const fetchVibeRecs = async (code: string) => {
    vibeAbortRef.current?.abort();
    const ctrl = new AbortController();
    vibeAbortRef.current = ctrl;
    setLoadingVibe(true);
    try {
      const data = await api.getRecommendations(code, ctrl.signal);
      if (ctrl.signal.aborted) return;
      setVibeRecs(data.results || []);
      setVibeSeed(data.seed_title || null);
    } catch {
      // ignore
    } finally {
      if (!ctrl.signal.aborted) setLoadingVibe(false);
    }
  };

  useEffect(() => {
    if (!room?.room_code || tab !== "search") return;
    fetchVibeRecs(room.room_code);
  }, [room?.room_code, room?.playback.current_item?.track.id, tab]);

  useEffect(() => {
    if (!listening || !room) return;
    updateMediaSession(room.playback.current_item?.track, room.playback.state, {
      onPlay: canControl ? () => void safeControl("play") : undefined,
      onPause: canControl ? () => void safeControl("pause") : undefined,
      onSkip: canControl ? () => void safeControl("skip") : undefined,
    });
  }, [listening, room?.playback.current_item?.queue_item_id, room?.playback.state, canControl]);

  const scheduleAudioReconnect = (reason: string) => {
    if (!listeningRef.current || !roomRef.current) return;
    const attempt = audioRetryAttemptRef.current++;
    const delayMs = Math.min(10000, 1500 * Math.pow(1.6, attempt));
    if (attempt === 0) {
      showToast(`Audio dropped (${reason}) — reconnecting...`);
    }
    if (reconnectTimerRef.current) clearTimeout(reconnectTimerRef.current);
    reconnectTimerRef.current = setTimeout(async () => {
      const curRoom = roomRef.current;
      if (!listeningRef.current || !curRoom || !receiverRef.current) return;
      try {
        const mode = await receiverRef.current.connect(
          curRoom.stream_endpoints,
          preferredTransportRef.current
        );
        audioRetryAttemptRef.current = 0;
        setAudioPausedExternally(false);
        setActiveTransport(mode);
        showToast(`Audio reconnected (${mode.toUpperCase()})`);
      } catch (err) {
        if (!isSupersededError(err) && listeningRef.current) scheduleAudioReconnect("retry");
      }
    }, delayMs);
  };

  useEffect(() => {
    const onOnline = () => {
      if (listeningRef.current) {
        receiverRef.current?.resetTransportCache();
        audioRetryAttemptRef.current = 0;
        scheduleAudioReconnect("network back online");
      }
    };
    window.addEventListener("online", onOnline);
    return () => {
      window.removeEventListener("online", onOnline);
      if (reconnectTimerRef.current) clearTimeout(reconnectTimerRef.current);
    };
  }, []);

  const toggleListen = async (overrideTransport?: AudioTransport) => {
    if (!room || !audioRef.current) return;
    if (!receiverRef.current || !receiverRef.current.isBoundTo(audioRef.current)) {
      receiverRef.current?.disconnectSync();
      receiverRef.current = new PartyAudioReceiver(
        audioRef.current,
        scheduleAudioReconnect,
        (paused) => setAudioPausedExternally(paused)
      );
    }

    // Resume directly if OS / lock screen paused the local audio element
    if (listening && audioPausedExternally && !overrideTransport) {
      setAudioPausedExternally(false);
      audioRef.current.play().catch(() => {
        void toggleListen(preferredTransport);
      });
      return;
    }

    if (reconnectTimerRef.current) {
      clearTimeout(reconnectTimerRef.current);
      reconnectTimerRef.current = null;
    }

    if (listening && !overrideTransport) {
      audioRetryAttemptRef.current = 0;
      receiverRef.current.disconnectSync();
      receiverRef.current.resetTransportCache();
      clearMediaSession();
      setListening(false);
      setAudioPausedExternally(false);
      setActiveTransport("off");
      return;
    }

    stopPreview();
    setConnectingAudio(true);
    setAudioPausedExternally(false);
    audioRetryAttemptRef.current = 0;
    try {
      const mode = await receiverRef.current.connect(
        room.stream_endpoints,
        overrideTransport || preferredTransport
      );
      setActiveTransport(mode);
      setListening(true);
      showToast(
        mode === "webrtc"
          ? "Audio connected via WebRTC (<0.5s)"
          : mode === "hls"
          ? "Audio connected via LL-HLS (iOS lock-safe)"
          : "Audio connected via Direct MP3"
      );
    } catch (err) {
      if (isSupersededError(err)) return;
      showToast(err instanceof Error ? err.message : "Could not connect audio");
      clearMediaSession();
      setListening(false);
      setAudioPausedExternally(false);
      setActiveTransport("off");
    } finally {
      setConnectingAudio(false);
    }
  };

  const handleCreateRoom = async () => {
    manualLobbyActionRef.current = true;
    autoRejoinAbortRef.current?.abort();
    setBusyLobby(true);
    setLobbyError(null);
    try {
      const res = await api.createRoom(nickname.trim() || "DJ Host");
      saveRoomSession(res.room.room_code, {
        memberId: res.member_id,
        memberToken: res.member_token,
      });
      setMemberId(res.member_id);
      setMemberToken(res.member_token);
      showRoom(res.room);
      const basePath = tvMode ? "/tv" : "/";
      window.history.replaceState({}, "", `${basePath}?room=${res.room.room_code}`);
    } catch (err) {
      setLobbyError(err instanceof Error ? err.message : "Failed to create room");
    } finally {
      setBusyLobby(false);
    }
  };

  const handleJoinRoom = async (e: React.FormEvent) => {
    e.preventDefault();
    const code = joinCode.trim().toUpperCase();
    if (!code) return;
    manualLobbyActionRef.current = true;
    autoRejoinAbortRef.current?.abort();
    setBusyLobby(true);
    setLobbyError(null);
    try {
      const res = await api.joinRoom(code, nickname.trim() || "Guest");
      saveRoomSession(res.room.room_code, {
        memberId: res.member_id,
        memberToken: res.member_token,
      });
      setMemberId(res.member_id);
      setMemberToken(res.member_token);
      showRoom(res.room);
      const basePath = tvMode ? "/tv" : "/";
      window.history.replaceState({}, "", `${basePath}?room=${res.room.room_code}`);
    } catch (err) {
      setLobbyError(err instanceof Error ? err.message : "Room not found");
    } finally {
      setBusyLobby(false);
    }
  };

  const handleQueueTrack = async (track: Track, playNext = false) => {
    if (!room || !memberToken) return;
    const res = await api.addToQueue(room.room_code, memberToken, {
      track,
      play_next: playNext,
    });
    if (res.queued) {
      showToast(`Queued "${track.title}"`);
    } else if (res.resolve.status === "needs_confirm") {
      setConfirmModal(res.resolve);
    } else {
      showToast(res.resolve.reason || "Track is unavailable");
    }
  };

  // Live debounced instant search as you type (300ms debounce, progressive YT + SoundCloud merge)
  useEffect(() => {
    if (!room || tab !== "search") return;
    const q = searchQuery.trim();
    if (q.length < 2 || q.startsWith("http://") || q.startsWith("https://") || q.startsWith("spotify:")) {
      searchAbortRef.current?.abort();
      setSearching(false);
      if (!q) {
        setSearchResults([]);
        setSearchedQuery("");
        setSearchError(null);
      }
      return;
    }

    const cacheKey = `${searchSource}:${q.toLowerCase()}`;
    const cached = searchCacheRef.current.get(cacheKey);
    if (cached) {
      setSearchResults(cached);
      setSearchedQuery(q);
      setSearchError(null);
      setSearching(false);
      return;
    }

    const timer = setTimeout(() => {
      searchAbortRef.current?.abort();
      const ctrl = new AbortController();
      searchAbortRef.current = ctrl;
      setSearching(true);
      setSearchError(null);

      if (searchSource === "all") {
        let ytTracks: Track[] = searchCacheRef.current.get(`ytmusic:${q.toLowerCase()}`) || [];
        let scTracks: Track[] = searchCacheRef.current.get(`soundcloud:${q.toLowerCase()}`) || [];
        let pending = 2;
        let failed = 0;

        const flush = () => {
          if (ctrl.signal.aborted) return;
          const merged = [...ytTracks, ...scTracks];
          setSearchResults(merged);
          if (pending === 0) {
            setSearchedQuery(q);
            if (failed === 2) {
              setSearchError("Search failed — please try again.");
            } else if (failed === 0 && merged.length > 0) {
              cacheSearch(cacheKey, merged);
            }
            setSearching(false);
          }
        };

        const runOne = (src: "ytmusic" | "soundcloud") => {
          const singleKey = `${src}:${q.toLowerCase()}`;
          const hit = searchCacheRef.current.get(singleKey);
          if (hit) {
            if (src === "ytmusic") ytTracks = hit;
            else scTracks = hit;
            pending--;
            flush();
            return;
          }
          api
            .search(q, src, ctrl.signal)
            .then((d) => {
              if (ctrl.signal.aborted) return;
              const list = d.results || [];
              if (list.length > 0) cacheSearch(singleKey, list);
              if (src === "ytmusic") ytTracks = list;
              else scTracks = list;
            })
            .catch(() => {
              if (!ctrl.signal.aborted) failed++;
            })
            .finally(() => {
              pending--;
              flush();
            });
        };

        runOne("ytmusic");
        runOne("soundcloud");
      } else {
        api
          .search(q, searchSource, ctrl.signal)
          .then((d) => {
            if (ctrl.signal.aborted) return;
            const list = d.results || [];
            if (list.length > 0) cacheSearch(cacheKey, list);
            setSearchResults(list);
            setSearchedQuery(q);
          })
          .catch(() => {
            if (!ctrl.signal.aborted) {
              setSearchedQuery(q);
              setSearchError("Search failed — please try again.");
            }
          })
          .finally(() => {
            if (!ctrl.signal.aborted) setSearching(false);
          });
      }
    }, 300);

    return () => {
      clearTimeout(timer);
      searchAbortRef.current?.abort();
      setSearching(false);
    };
  }, [searchQuery, searchSource, room?.room_code, tab]);

  const handleSearch = async (e: React.FormEvent) => {
    e.preventDefault();
    const q = searchQuery.trim();
    if (!q || !room) return;
    searchAbortRef.current?.abort();
    const ctrl = new AbortController();
    searchAbortRef.current = ctrl;
    setSearching(true);
    setSearchError(null);
    try {
      const data = await api.search(q, searchSource, ctrl.signal);
      if (data.mode === "url" && data.resolve) {
        if (data.resolve.status === "matched" && data.resolve.track) {
          await handleQueueTrack(data.resolve.track);
          setSearchQuery("");
          setSearchedQuery("");
        } else if (data.resolve.status === "needs_confirm") {
          setConfirmModal(data.resolve);
        } else {
          showToast(data.resolve.reason || "Could not load that link");
        }
      } else {
        const list = data.results || [];
        if (list.length > 0) cacheSearch(`${searchSource}:${q.toLowerCase()}`, list);
        setSearchResults(list);
        setSearchedQuery(q);
        setSearchError(null);
      }
    } catch (err) {
      if ((err as { name?: string })?.name !== "AbortError") {
        showToast(err instanceof Error ? err.message : "Search failed");
      }
    } finally {
      if (!ctrl.signal.aborted) setSearching(false);
    }
  };

  const moveQueueItem = async (index: number, direction: -1 | 1) => {
    if (!room || !canControl || !memberToken) return;
    const target = index + direction;
    if (target < 0 || target >= room.queue.length) return;
    const ids = room.queue.map((q) => q.queue_item_id);
    [ids[index], ids[target]] = [ids[target], ids[index]];
    try {
      await api.reorderQueue(room.room_code, memberToken, ids);
    } catch (err) {
      showToast(err instanceof Error ? err.message : "Reorder failed");
    }
  };

  const moveQueueItemToTop = async (index: number) => {
    if (!room || !canControl || !memberToken || index <= 0) return;
    const ids = room.queue.map((q) => q.queue_item_id);
    const [picked] = ids.splice(index, 1);
    ids.unshift(picked);
    try {
      await api.reorderQueue(room.room_code, memberToken, ids);
    } catch (err) {
      showToast(err instanceof Error ? err.message : "Reorder failed");
    }
  };

  const copySetlist = async () => {
    if (!historyItems.length) return;
    const text = historyItems
      .map((it, i) => `${i + 1}. ${it.track.artist} — ${it.track.title}`)
      .join("\n");
    const ok = await copyText(text);
    if (ok) {
      setCopiedSetlist(true);
      setTimeout(() => setCopiedSetlist(false), 1800);
      showToast("Setlist copied!");
    } else {
      showToast("Could not copy setlist");
    }
  };

  // ---- TV STAGE VIEW (/tv?room=CODE) ----
  const tvRoomCode = room?.room_code || initialUrlRoom;
  if (tvMode && tvRoomCode) {
    return (
      <Suspense
        fallback={
          <div className="min-h-screen bg-[#060608] flex items-center justify-center gap-3 text-zinc-400">
            <Loader2 className="h-5 w-5 animate-spin" /> Loading TV Stage...
          </div>
        }
      >
        <TvView
          roomCode={tvRoomCode}
          initialRoom={room}
          onExit={(latestRoom) => {
            if (latestRoom) showRoom(latestRoom);
            setTvMode(false);
            window.history.replaceState({}, "", `/?room=${tvRoomCode}`);
          }}
        />
      </Suspense>
    );
  }

  // ---- DARK OLED LOBBY ----
  if (!room) {
    return (
      <div className="min-h-screen flex items-center justify-center p-4 bg-[#060608] text-[#f5f5f7]">
        <div className="w-full max-w-sm space-y-6">
          <div className="text-center">
            <div className="mx-auto inline-flex h-12 w-12 items-center justify-center rounded-xl border border-white/15 bg-[#111115] text-white">
              <Disc3 className="h-6 w-6" />
            </div>
          </div>

          <div className="rounded-2xl border border-white/10 bg-[#111115] p-5 space-y-4 shadow-2xl">
            <div>
              <label
                htmlFor="lobby-name"
                className="block text-[10px] font-bold uppercase tracking-[0.12em] text-[#92929e] mb-1.5"
              >
                Your Name
              </label>
              <input
                id="lobby-name"
                value={nickname}
                onChange={(e) => setNickname(e.target.value)}
                placeholder="Enter name"
                maxLength={40}
                className="w-full rounded-lg border border-white/12 bg-[#070709] px-3 py-2.5 text-base sm:text-sm text-white placeholder:text-zinc-600 focus:border-white/40 focus:outline-none"
              />
            </div>

            {joinFirst ? (
              <>
                <form onSubmit={handleJoinRoom} className="space-y-3">
                  <div>
                    <label
                      htmlFor="lobby-room-code"
                      className="block text-[10px] font-bold uppercase tracking-[0.12em] text-[#92929e] mb-1.5"
                    >
                      Room Code
                    </label>
                    <input
                      id="lobby-room-code"
                      value={joinCode}
                      onChange={(e) => setJoinCode(e.target.value.toUpperCase())}
                      placeholder="CODE"
                      maxLength={6}
                      className="w-full rounded-lg border border-white/12 bg-[#070709] px-3 py-2.5 text-center font-mono text-lg font-bold uppercase tracking-[0.22em] focus:border-white/40 focus:outline-none"
                    />
                  </div>
                  <button
                    type="submit"
                    disabled={busyLobby || !joinCode.trim()}
                    className="w-full flex items-center justify-center gap-2 rounded-lg bg-white hover:bg-zinc-200 disabled:opacity-50 py-2.5 text-sm font-bold text-[#070709] transition"
                  >
                    {busyLobby ? <Loader2 className="h-4 w-4 animate-spin" /> : <Radio className="h-4 w-4" />}
                    {joinCode.trim() ? `Join Room ${joinCode.trim()}` : "Join Room"}
                  </button>
                </form>
                <button
                  type="button"
                  onClick={handleCreateRoom}
                  disabled={busyLobby}
                  className="w-full rounded-lg border border-white/10 bg-[#19191f] hover:bg-[#22222a] py-2 text-xs font-semibold text-zinc-300"
                >
                  Or Start a New Room as Host
                </button>
              </>
            ) : (
              <>
                <button
                  onClick={handleCreateRoom}
                  disabled={busyLobby}
                  className="w-full flex items-center justify-center gap-2 rounded-lg bg-white hover:bg-zinc-200 disabled:opacity-50 py-2.5 text-sm font-bold text-[#070709] transition"
                >
                  {busyLobby ? <Loader2 className="h-4 w-4 animate-spin" /> : <Radio className="h-4 w-4" />}
                  Start Party (Host)
                </button>

                <div className="relative flex items-center py-0.5">
                  <div className="flex-grow border-t border-white/10" />
                  <span className="mx-3 text-[10px] font-semibold text-[#92929e] uppercase tracking-widest">
                    or join
                  </span>
                  <div className="flex-grow border-t border-white/10" />
                </div>

                <form onSubmit={handleJoinRoom} className="flex gap-2">
                  <input
                    aria-label="Room code"
                    value={joinCode}
                    onChange={(e) => setJoinCode(e.target.value.toUpperCase())}
                    placeholder="CODE"
                    maxLength={6}
                    className="flex-1 min-w-0 rounded-lg border border-white/12 bg-[#070709] px-3 py-2 text-center font-mono text-base sm:text-sm font-bold uppercase tracking-[0.2em] focus:border-white/40 focus:outline-none"
                  />
                  <button
                    type="submit"
                    disabled={busyLobby || !joinCode.trim()}
                    className="rounded-lg border border-white/12 bg-[#19191f] hover:bg-[#22222a] disabled:opacity-40 px-4 font-semibold text-xs text-white"
                  >
                    Join
                  </button>
                </form>
              </>
            )}

            {lobbyError && <p className="text-xs text-rose-400 text-center">{lobbyError}</p>}
          </div>
        </div>
      </div>
    );
  }

  // ---- ADAPTIVE PHONE REMOTE VIEW ----
  const current = room.playback.current_item;
  const onlineCount = room.members.filter((m) => m.online).length;
  const nextFadeSec = () => {
    const cur = Math.round(room.playback.crossfade_sec);
    const steps = [0, 2, 4, 6, 8, 10, 12];
    const next = steps.find((s) => s > cur) ?? steps[0];
    void safeControl("crossfade", next);
  };

  return (
    <div
      style={{
        ...paletteToStyle(palette),
        background: "radial-gradient(circle at 50% 0%, var(--glow-2) 0%, transparent 42%), var(--bg)",
      }}
      className="min-h-screen pb-[calc(5rem+env(safe-area-inset-bottom))] text-[#f5f5f7] theme-transition"
    >
      <audio ref={audioRef} playsInline className="hidden" />

      {/* Compact Sticky Top Bar */}
      <header className="sticky top-0 z-30 border-b border-white/8 bg-[#070709]/85 backdrop-blur-md pt-[env(safe-area-inset-top)]">
        <div className="mx-auto flex max-w-xl items-center justify-between gap-1.5 sm:gap-2 px-2.5 sm:px-3.5 py-2.5">
          <div className="flex items-center gap-1.5 sm:gap-2 min-w-0 overflow-hidden">
            <span
              className="h-2 w-2 rounded-full shrink-0 theme-transition"
              style={{
                backgroundColor: "var(--acc)",
                boxShadow: "0 0 9px var(--acc)",
              }}
            />
            <span className="font-mono text-xs sm:text-sm font-extrabold tracking-[0.12em] sm:tracking-[0.16em] shrink-0">
              {room.room_code}
            </span>
            {isHost && (
              <span
                className="rounded px-1.5 py-0.5 text-[9px] sm:text-[9.5px] font-bold uppercase tracking-wider border theme-transition shrink-0"
                style={{
                  backgroundColor: "var(--acc-soft)",
                  borderColor: "var(--acc-border)",
                  color: "var(--acc)",
                }}
              >
                Host
              </span>
            )}
            {!wsConnected && (
              <span className="inline-flex items-center gap-1 rounded bg-rose-500/15 border border-rose-500/30 px-1.5 py-0.5 text-[9.5px] font-semibold text-rose-300 truncate min-w-0">
                <WifiOff className="h-3 w-3 shrink-0" />
                <span className="hidden xs:inline sm:inline">Syncing</span>
              </span>
            )}
          </div>

          <div className="flex items-center gap-1 sm:gap-1.5 shrink-0">
            <button
              onClick={() => toggleListen()}
              disabled={connectingAudio}
              title={
                listening
                  ? audioPausedExternally
                    ? "Resume speaker audio"
                    : "Disconnect speaker audio"
                  : "Play party audio on this device"
              }
              className="inline-flex items-center gap-1 rounded-lg border px-2 sm:px-2.5 py-1.5 text-[11px] font-semibold transition"
              style={
                listening
                  ? {
                      backgroundColor: "var(--acc-soft)",
                      borderColor: "var(--acc-border)",
                      color: "var(--acc)",
                    }
                  : {
                      backgroundColor: "var(--surf)",
                      borderColor: "var(--line-strong)",
                      color: "var(--fg)",
                    }
              }
            >
              {connectingAudio ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : listening && audioPausedExternally ? (
                <Play className="h-3.5 w-3.5" />
              ) : listening ? (
                <Volume2 className="h-3.5 w-3.5" />
              ) : (
                <Headphones className="h-3.5 w-3.5" />
              )}
              {listening ? (audioPausedExternally ? "Resume" : "Live") : "Audio"}
            </button>

            <button
              onClick={() => {
                setTvMode(true);
                window.history.replaceState({}, "", `/tv?room=${room.room_code}`);
              }}
              title="Open TV Stage Display"
              className="inline-flex items-center gap-1 rounded-lg border border-white/15 bg-[#111115] hover:bg-[#19191f] px-2 sm:px-2.5 py-1.5 text-[11px] font-semibold text-white"
            >
              <Tv className="h-3.5 w-3.5" />
              <span className="hidden sm:inline">TV</span>
            </button>

            <button
              onClick={() => setShowQr(true)}
              title="Invite QR & Room Members"
              className="inline-flex items-center gap-1 rounded-lg border border-white/15 bg-[#111115] hover:bg-[#19191f] px-2 sm:px-2.5 py-1.5 text-[11px] font-semibold text-white"
            >
              <QrCode className="h-3.5 w-3.5" />
              <span className="inline-flex items-center gap-0.5 text-[#92929e] font-mono tabular-nums">
                <Users className="h-3 w-3" />
                {onlineCount}
              </span>
            </button>
          </div>
        </div>
      </header>

      <main className="mx-auto max-w-xl px-3.5 pt-3 space-y-3">
        {/* Compact Speaker Stream Strip (shown when listening on this device) */}
        {listening && (
          <div className="flex items-center justify-between gap-2 rounded-xl border border-white/10 bg-[#111115]/90 px-3 py-2 text-[11px]">
            <div className="flex items-center gap-2 min-w-0">
              <span
                className="h-1.5 w-1.5 rounded-full shrink-0"
                style={{ backgroundColor: "var(--acc)" }}
              />
              <span className="truncate text-zinc-200 font-medium">
                {activeTransport === "webrtc"
                  ? "WebRTC Live (<0.5s)"
                  : activeTransport === "hls"
                  ? "LL-HLS (iOS Lock-Safe)"
                  : "Direct MP3 Stream"}
              </span>
            </div>
            <select
              value={preferredTransport}
              disabled={connectingAudio}
              onChange={(e) => {
                const next = e.target.value as AudioTransport;
                setPreferredTransport(next);
                void toggleListen(next);
              }}
              aria-label="Audio stream transport"
              className="rounded-md border border-white/15 bg-[#070709] px-2 py-1 text-[16px] sm:text-[11px] text-zinc-200 focus:outline-none disabled:opacity-50"
            >
              <option value="auto">Auto</option>
              {room.stream_endpoints.whep && <option value="webrtc">WebRTC</option>}
              {room.stream_endpoints.hls && <option value="hls">LL-HLS</option>}
              <option value="mp3">MP3</option>
            </select>
          </div>
        )}

        {/* Adaptive Now-Playing Deck */}
        <section
          className="rounded-xl border border-white/10 p-3 space-y-2.5 theme-transition"
          style={{
            background: "linear-gradient(155deg, var(--surf-tint) 0%, var(--surf) 58%)",
          }}
        >
          {current ? (
            <div className="flex items-center gap-3">
              {current.track.artwork_url ? (
                <img
                  src={current.track.artwork_url}
                  alt=""
                  className="h-14 w-14 rounded-lg object-cover shrink-0 border border-white/12 bg-[#19191f]"
                />
              ) : (
                <div className="h-14 w-14 rounded-lg bg-[#19191f] border border-white/10 flex items-center justify-center shrink-0">
                  <Disc3 className="h-6 w-6 text-zinc-500" />
                </div>
              )}

              <div className="min-w-0 flex-1">
                <div className="flex items-center gap-1.5">
                  <h2 className="truncate text-[15px] font-bold tracking-tight text-white">
                    {current.track.title}
                  </h2>
                  {current.track.exact_match && current.track.source === "spotify" && (
                    <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-emerald-400" />
                  )}
                </div>
                <div className="flex items-center gap-1.5 text-xs text-[#92929e] truncate mt-0.5">
                  <span
                    className="h-1.5 w-1.5 rounded-full shrink-0"
                    style={{ backgroundColor: sourceDotColor(current.track.source) }}
                  />
                  <span className="truncate">{current.track.artist}</span>
                  <span className="opacity-50">•</span>
                  <span className="shrink-0">{current.added_by}</span>
                </div>
                {current.is_fallback && (
                  <span
                    className="mt-1 inline-block rounded px-1.5 py-0.5 text-[9.5px] font-bold uppercase tracking-wider"
                    style={{
                      backgroundColor: "var(--acc-soft)",
                      color: "var(--acc)",
                    }}
                  >
                    Auto-DJ
                  </span>
                )}
              </div>
            </div>
          ) : (
            <div className="py-4 text-center text-xs text-[#92929e]">
              {room.playback.state === "loading"
                ? "Loading next track..."
                : "Queue is empty — search or load a playlist to start."}
            </div>
          )}

          {/* Seek Bar (controllers only) or Sleek Progress Bar (guests) */}
          {current && (
            <PlaybackProgress
              trackKey={current.queue_item_id}
              position={position}
              durationSec={room.playback.duration_sec}
              canControl={canControl}
              onSeek={async (sec) => {
                await safeControl("seek", sec);
              }}
              status={
                room.playback.is_crossfading
                  ? "Crossfading..."
                  : room.playback.state === "loading"
                  ? "Loading..."
                  : room.queue.length > 0 || room.fallback
                  ? "Next Ready"
                  : "Live"
              }
            />
          )}

          {/* Transport Controls */}
          {canControl ? (
            <div className="space-y-2 pt-0.5">
              <div className="grid grid-cols-[1fr_1.3fr_auto] gap-1.5">
                <button
                  onClick={() => safeControl(room.playback.state === "playing" ? "pause" : "play")}
                  className="inline-flex items-center justify-center gap-1.5 rounded-lg py-2 px-3 text-xs font-bold theme-transition hover:opacity-90"
                  style={{
                    backgroundColor: "var(--acc)",
                    color: "var(--acc-fg)",
                  }}
                >
                  {room.playback.state === "playing" ? (
                    <>
                      <Pause className="h-3.5 w-3.5" /> Pause
                    </>
                  ) : (
                    <>
                      <Play className="h-3.5 w-3.5" /> Play
                    </>
                  )}
                </button>

                <button
                  onClick={async () => {
                    if (skipping || room.playback.is_crossfading) return;
                    setSkipping(true);
                    try {
                      await safeControl("skip");
                    } finally {
                      setTimeout(() => setSkipping(false), 1200);
                    }
                  }}
                  disabled={!current || skipping || room.playback.is_crossfading}
                  className="inline-flex items-center justify-center gap-1.5 rounded-lg border border-white/15 bg-[#19191f] hover:bg-[#22222a] disabled:opacity-40 py-2 px-3 text-xs font-bold text-white transition"
                >
                  {skipping || room.playback.is_crossfading ? (
                    <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  ) : (
                    <SkipForward className="h-3.5 w-3.5" />
                  )}
                  {room.playback.is_crossfading
                    ? "Fading..."
                    : skipping
                    ? "Skipping..."
                    : "Fade Skip"}
                </button>

                <button
                  onClick={nextFadeSec}
                  title="Tap to cycle crossfade length (0-12s)"
                  className="rounded-lg border border-white/15 bg-[#19191f] hover:bg-[#22222a] px-3 py-2 font-mono tabular-nums text-xs font-bold text-white transition"
                >
                  {Math.round(room.playback.crossfade_sec)}s
                </button>
              </div>

              {/* Compact Volume Bar (local draft prevents thumb jitter & snap-back during drag) */}
              <div className="flex items-center gap-2 pt-0.5 text-[11px] text-[#92929e]">
                <button
                  type="button"
                  aria-label={room.playback.volume === 0 ? "Unmute" : "Mute"}
                  onMouseDown={(e) => e.preventDefault()}
                  onClick={() => {
                    volumeDraftRef.current = null;
                    setVolumeDraft(null);
                    void safeControl("volume", room.playback.volume > 0 ? 0 : 1);
                  }}
                  className="p-2 -ml-1.5 rounded-md text-[#92929e] hover:text-white"
                  title="Toggle Mute"
                >
                  {room.playback.volume === 0 ? (
                    <VolumeX className="h-4 w-4" />
                  ) : (
                    <Volume2 className="h-4 w-4" />
                  )}
                </button>
                <input
                  type="range"
                  min={0}
                  max={1}
                  step={0.05}
                  value={volumeDraft !== null ? volumeDraft : room.playback.volume}
                  onChange={(e) => {
                    const next = Number(e.target.value);
                    setVolumeDraft(next);
                    const now = Date.now();
                    if (now - lastVolumeSentAtRef.current >= 120) {
                      lastVolumeSentAtRef.current = now;
                      void safeControl("volume", next);
                    }
                  }}
                  onPointerUp={() => {
                    const v = volumeDraftRef.current;
                    if (v === null) return;
                    void safeControl("volume", v).finally(() => setVolumeDraft(null));
                  }}
                  onPointerCancel={() => setVolumeDraft(null)}
                  onBlur={() => {
                    const v = volumeDraftRef.current;
                    if (v === null) return;
                    void safeControl("volume", v).finally(() => setVolumeDraft(null));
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
                      const v = Number((e.target as HTMLInputElement).value);
                      void safeControl("volume", v).finally(() => setVolumeDraft(null));
                    }
                  }}
                  aria-label="Master volume"
                  className="dj-range flex-1 h-6"
                />
                <span className="font-mono tabular-nums w-9 text-right text-[10px]">
                  {Math.round((volumeDraft !== null ? volumeDraft : room.playback.volume) * 100)}%
                </span>
              </div>
            </div>
          ) : (
            <div className="flex items-center justify-between gap-2 pt-1">
              <span className="text-[11px] text-[#92929e] min-w-0 truncate">
                Crossfade {Math.round(room.playback.crossfade_sec)}s • Host: {room.host_name}
              </span>
              {current && (() => {
                const voted = current.skip_votes.includes(memberId);
                return (
                  <button
                    onClick={async () => {
                      try {
                        await api.voteSkip(room.room_code, memberToken);
                      } catch (err) {
                        showToast(err instanceof Error ? err.message : "Vote skip failed");
                      }
                    }}
                    className="shrink-0 inline-flex items-center gap-1.5 rounded-lg border px-3 py-1.5 text-xs font-semibold theme-transition"
                    style={
                      voted
                        ? {
                            backgroundColor: "var(--acc-soft)",
                            borderColor: "var(--acc-border)",
                            color: "var(--acc)",
                          }
                        : {
                            backgroundColor: "#19191f",
                            borderColor: "rgba(255,255,255,0.15)",
                            color: "#ffffff",
                          }
                    }
                  >
                    {voted ? <Check className="h-3.5 w-3.5" /> : <SkipForward className="h-3.5 w-3.5" />}
                    {voted ? "Voted" : "Vote Skip"} ({current.skip_votes.length}/{room.vote_skip_threshold})
                  </button>
                );
              })()}
            </div>
          )}

          {/* Host Toggles */}
          {isHost && (
            <div className="grid grid-cols-2 gap-1.5 pt-2 border-t border-white/8">
              <button
                onClick={() => safeControl("fair_queue", !room.fair_queue)}
                className="rounded-lg border py-1.5 px-2 text-[11px] font-semibold theme-transition"
                style={
                  room.fair_queue
                    ? {
                        backgroundColor: "var(--acc-soft)",
                        borderColor: "var(--acc-border)",
                        color: "var(--acc)",
                      }
                    : {
                        backgroundColor: "transparent",
                        borderColor: "var(--line)",
                        color: "var(--dim)",
                      }
                }
              >
                Fair Queue: {room.fair_queue ? "ON" : "OFF"}
              </button>
              <button
                onClick={() => safeControl("open_controls", !room.open_controls)}
                className="rounded-lg border py-1.5 px-2 text-[11px] font-semibold theme-transition"
                style={
                  room.open_controls
                    ? {
                        backgroundColor: "var(--acc-soft)",
                        borderColor: "var(--acc-border)",
                        color: "var(--acc)",
                      }
                    : {
                        backgroundColor: "transparent",
                        borderColor: "var(--line)",
                        color: "var(--dim)",
                      }
                }
              >
                Controls: {room.open_controls ? "Open" : "Host"}
              </button>
            </div>
          )}
        </section>

        {/* Segmented Tabs */}
        <div className="grid grid-cols-3 gap-1 rounded-xl border border-white/10 bg-[#111115] p-1">
          {(
            [
              { id: "queue", label: `Queue (${room.queue.length})` },
              { id: "search", label: "Search" },
              { id: "playlists", label: "Playlists" },
            ] as const
          ).map((t) => {
            const active = tab === t.id;
            return (
              <button
                key={t.id}
                onClick={() => setTab(t.id)}
                className={`rounded-lg py-2 text-xs font-bold transition ${
                  active ? "bg-[#19191f] text-white" : "text-[#92929e] hover:text-white"
                }`}
              >
                {t.label}
              </button>
            );
          })}
        </div>

        {/* QUEUE TAB */}
        {tab === "queue" && (
          <div className="space-y-2.5">
            {/* Queue utility bar: Played Setlist (F2) + Clear Queue (F5) */}
            <div className="flex items-center justify-between gap-2 px-0.5">
              <button
                type="button"
                onClick={() => {
                  const next = !showHistory;
                  setShowHistory(next);
                  if (next) void fetchHistory(room.room_code);
                }}
                className="inline-flex items-center gap-1.5 rounded-md border px-2.5 py-1 text-[11px] font-semibold transition"
                style={
                  showHistory
                    ? {
                        backgroundColor: "var(--acc-soft)",
                        borderColor: "var(--acc-border)",
                        color: "var(--acc)",
                      }
                    : {
                        backgroundColor: "#111115",
                        borderColor: "rgba(255,255,255,0.1)",
                        color: "#92929e",
                      }
                }
              >
                <History className="h-3.5 w-3.5" />
                Played
              </button>

              {isHost && room.queue.length > 0 && (
                <button
                  type="button"
                  onClick={() => {
                    if (confirmClearQueue) {
                      if (clearQueueTimerRef.current) clearTimeout(clearQueueTimerRef.current);
                      setConfirmClearQueue(false);
                      void safeControl("clear_queue");
                    } else {
                      setConfirmClearQueue(true);
                      if (clearQueueTimerRef.current) clearTimeout(clearQueueTimerRef.current);
                      clearQueueTimerRef.current = setTimeout(() => setConfirmClearQueue(false), 3000);
                    }
                  }}
                  className={`inline-flex items-center gap-1 rounded-md border px-2.5 py-1 text-[11px] font-semibold transition ${
                    confirmClearQueue
                      ? "border-rose-500/60 bg-rose-500/20 text-rose-200"
                      : "border-white/10 bg-[#111115] text-[#92929e] hover:text-rose-300"
                  }`}
                >
                  <Trash2 className="h-3 w-3" />
                  {confirmClearQueue ? "Clear all?" : "Clear"}
                </button>
              )}
            </div>

            {showHistory && (
              <div className="rounded-xl border border-white/10 bg-[#111115] overflow-hidden">
                <div className="flex items-center justify-between gap-2 border-b border-white/8 px-3 py-2">
                  <span className="text-[10.5px] font-bold uppercase tracking-wider text-[#92929e]">
                    Played Setlist ({historyItems.length})
                  </span>
                  <div className="flex items-center gap-1.5">
                    {historyItems.length > 0 && (
                      <button
                        type="button"
                        onClick={() => void copySetlist()}
                        className="inline-flex items-center gap-1 rounded-md border border-white/12 bg-[#19191f] hover:bg-[#22222a] px-2 py-1 text-[10.5px] font-semibold text-zinc-200"
                      >
                        {copiedSetlist ? <Check className="h-3 w-3 text-emerald-400" /> : <Copy className="h-3 w-3" />}
                        {copiedSetlist ? "Copied" : "Copy"}
                      </button>
                    )}
                    <button
                      type="button"
                      onClick={() => void fetchHistory(room.room_code)}
                      disabled={loadingHistory}
                      aria-label="Refresh played tracks"
                      className="p-1 text-[#92929e] hover:text-white"
                    >
                      <RefreshCw className={`h-3 w-3 ${loadingHistory ? "animate-spin" : ""}`} />
                    </button>
                  </div>
                </div>
                {loadingHistory && historyItems.length === 0 ? (
                  <div className="py-5 text-center text-xs text-[#92929e]">Loading played tracks...</div>
                ) : historyItems.length === 0 ? (
                  <div className="py-5 text-center text-xs text-[#92929e]">No tracks finished yet.</div>
                ) : (
                  <div className="max-h-64 overflow-y-auto divide-y divide-white/8">
                    {historyItems.map((item) => (
                      <div key={`h:${item.queue_item_id}`} className="flex items-center gap-2.5 px-3 py-2">
                        {item.track.artwork_url ? (
                          <img
                            src={item.track.artwork_url}
                            alt=""
                            loading="lazy"
                            className="h-9 w-9 rounded-md object-cover shrink-0 bg-[#19191f]"
                          />
                        ) : (
                          <div className="h-9 w-9 rounded-md bg-[#19191f] shrink-0" />
                        )}
                        <div className="min-w-0 flex-1">
                          <div className="truncate text-xs font-semibold text-white">{item.track.title}</div>
                          <div className="truncate text-[10.5px] text-[#92929e]">
                            {item.track.artist} • {item.added_by}
                          </div>
                        </div>
                        <button
                          type="button"
                          title="Re-queue track"
                          aria-label={`Re-queue ${item.track.title}`}
                          onClick={async () => {
                            try {
                              await handleQueueTrack(item.track);
                            } catch (err) {
                              showToast(err instanceof Error ? err.message : "Failed to re-queue");
                            }
                          }}
                          className="shrink-0 rounded-lg border border-white/15 bg-[#19191f] hover:bg-[#22222a] p-1.5 text-white"
                        >
                          <Plus className="h-3.5 w-3.5" />
                        </button>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            )}

            {room.queue.length === 0 ? (
              <div className="rounded-xl border border-dashed border-white/12 bg-[#111115]/50 p-5 text-center space-y-2.5">
                <p className="text-xs text-[#92929e]">
                  {room.fallback
                    ? `Queue is empty — Auto-DJ is playing "${room.fallback.name}". Added tracks play next.`
                    : "Queue is empty."}
                </p>
                <button
                  onClick={() => setTab("search")}
                  className="inline-flex items-center gap-1.5 rounded-lg px-3.5 py-2 text-xs font-bold theme-transition"
                  style={{ backgroundColor: "var(--acc)", color: "var(--acc-fg)" }}
                >
                  <Plus className="h-3.5 w-3.5" /> Add a Song
                </button>
              </div>
            ) : (
              <div className="divide-y divide-white/8 rounded-xl border border-white/10 bg-[#111115] overflow-hidden">
                {room.queue.map((item, idx) => {
                  const canRemove = canControl || item.added_by_id === memberId;
                  return (
                    <div key={item.queue_item_id} className="flex items-center gap-2.5 px-3 py-2.5">
                      {item.track.artwork_url ? (
                        <img
                          src={item.track.artwork_url}
                          alt=""
                          className="h-10 w-10 rounded-md object-cover shrink-0 bg-[#19191f]"
                        />
                      ) : (
                        <div className="h-10 w-10 rounded-md bg-[#19191f] shrink-0" />
                      )}
                      <div className="min-w-0 flex-1">
                        <div className="truncate text-[13px] font-semibold text-white">
                          {item.track.title}
                        </div>
                        <div className="flex items-center gap-1.5 truncate text-[11px] text-[#92929e] mt-0.5">
                          <span
                            className="h-1.5 w-1.5 rounded-full shrink-0"
                            style={{ backgroundColor: sourceDotColor(item.track.source) }}
                          />
                          <span className="truncate">{item.track.artist}</span>
                          <span className="opacity-50">•</span>
                          <span className="shrink-0">{item.added_by}</span>
                        </div>
                      </div>
                      <span className="font-mono tabular-nums text-[11px] text-[#92929e] shrink-0">
                        {formatTime(item.track.duration_sec)}
                      </span>
                      <div className="flex items-center gap-1 shrink-0">
                        {canControl && idx > 1 && (
                          <button
                            onClick={() => void moveQueueItemToTop(idx)}
                            title="Send to top"
                            aria-label={`Send ${item.track.title} to top`}
                            className="p-2 rounded-md text-[#92929e] hover:bg-white/8 hover:text-white"
                          >
                            <ChevronsUp className="h-3.5 w-3.5" />
                          </button>
                        )}
                        {canControl && idx > 0 && (
                          <button
                            onClick={() => moveQueueItem(idx, -1)}
                            title="Move up"
                            aria-label={`Move ${item.track.title} up`}
                            className="p-2 rounded-md text-[#92929e] hover:bg-white/8 hover:text-white"
                          >
                            <ArrowUp className="h-3.5 w-3.5" />
                          </button>
                        )}
                        {canRemove && (
                          <button
                            onClick={async () => {
                              try {
                                await api.removeFromQueue(room.room_code, item.queue_item_id, memberToken);
                              } catch (err) {
                                showToast(err instanceof Error ? err.message : "Could not remove track");
                              }
                            }}
                            title="Remove"
                            aria-label={`Remove ${item.track.title}`}
                            className="p-2 rounded-md text-[#92929e] hover:bg-white/8 hover:text-rose-400"
                          >
                            <Trash2 className="h-3.5 w-3.5" />
                          </button>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>
            )}

            {/* Compact Auto-DJ Bar (Playlist or Endless Vibe) */}
            <div className="rounded-xl border border-white/10 bg-[#111115] px-3 py-2.5 space-y-2">
              <div className="flex items-center justify-between gap-2 text-xs">
                <div className="min-w-0 truncate text-[#92929e]">
                  {room.fallback ? (
                    room.fallback.mode === "vibe" ? (
                      <>
                        Auto-DJ: <strong className="text-white font-semibold">Endless Vibe</strong>
                      </>
                    ) : (
                      <>
                        Auto-DJ:{" "}
                        <strong className="text-white font-semibold">{room.fallback.name}</strong>{" "}
                        <span className="font-mono text-[11px]">({room.fallback.total_tracks})</span>
                      </>
                    )
                  ) : (
                    <span>Auto-DJ: Off</span>
                  )}
                </div>

                {room.fallback && isHost ? (
                  <div className="flex items-center gap-1.5 shrink-0">
                    {room.fallback.mode !== "vibe" && (
                      <button
                        onClick={async () => {
                          try {
                            await api.updateFallbackPlaylist(room.room_code, memberToken, !room.fallback!.shuffle);
                          } catch (err) {
                            showToast(err instanceof Error ? err.message : "Failed to toggle shuffle");
                          }
                        }}
                        className="inline-flex items-center gap-1 rounded-md px-2 py-1 font-mono text-[10.5px] font-bold uppercase tracking-wider theme-transition"
                        style={
                          room.fallback.shuffle
                            ? { backgroundColor: "var(--acc-soft)", color: "var(--acc)" }
                            : { backgroundColor: "var(--surf-2)", color: "var(--dim)" }
                        }
                      >
                        <Shuffle className="h-3 w-3" />
                        {room.fallback.shuffle ? "Shuffle" : "Order"}
                      </button>
                    )}
                    <button
                      onClick={async () => {
                        try {
                          await api.clearFallbackPlaylist(room.room_code, memberToken);
                          showToast("Auto-DJ cleared");
                        } catch (err) {
                          showToast(err instanceof Error ? err.message : "Failed to clear Auto-DJ");
                        }
                      }}
                      className="p-2 rounded-md text-[#92929e] hover:text-rose-400"
                      title="Clear Auto-DJ"
                      aria-label="Clear Auto-DJ playlist"
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  </div>
                ) : isHost && !room.fallback ? (
                  <div className="flex items-center gap-2.5 shrink-0">
                    <button
                      disabled={settingFallback}
                      onClick={async () => {
                        setSettingFallback(true);
                        try {
                          await api.setFallbackPlaylist(room.room_code, memberToken, { mode: "vibe" });
                          showToast("Endless Vibe Auto-DJ enabled");
                        } catch (err) {
                          showToast(err instanceof Error ? err.message : "Could not enable Endless Vibe");
                        } finally {
                          setSettingFallback(false);
                        }
                      }}
                      className="inline-flex items-center gap-1 font-mono text-[10.5px] font-bold uppercase tracking-wider disabled:opacity-50"
                      style={{ color: "var(--acc)" }}
                    >
                      <Sparkles className="h-3 w-3" />
                      Endless Vibe
                    </button>
                    <button
                      onClick={() => setShowAutoDjInput((v) => !v)}
                      className="font-mono text-[10.5px] font-bold uppercase tracking-wider text-zinc-300 hover:text-white"
                    >
                      {showAutoDjInput ? "Close" : "+ Playlist"}
                    </button>
                  </div>
                ) : null}
              </div>

              {room.fallback?.next_track && (
                <div className="truncate text-[11px] text-[#92929e] pt-1 border-t border-white/6">
                  Next Auto-DJ: <span className="text-zinc-200">{room.fallback.next_track.title}</span> —{" "}
                  {room.fallback.next_track.artist}
                </div>
              )}

              {isHost && !room.fallback && showAutoDjInput && (
                <form
                  onSubmit={async (e) => {
                    e.preventDefault();
                    if (!fallbackUrlInput.trim()) return;
                    setSettingFallback(true);
                    try {
                      const res = await api.setFallbackPlaylist(room.room_code, memberToken, {
                        url: fallbackUrlInput.trim(),
                        shuffle: true,
                      });
                      setFallbackUrlInput("");
                      setShowAutoDjInput(false);
                      showToast(`Auto-DJ set to "${res.name}" (${res.track_count})`);
                    } catch (err) {
                      showToast(err instanceof Error ? err.message : "Could not load playlist");
                    } finally {
                      setSettingFallback(false);
                    }
                  }}
                  className="flex gap-1.5 pt-1"
                >
                  <input
                    value={fallbackUrlInput}
                    onChange={(e) => setFallbackUrlInput(e.target.value)}
                    placeholder="Paste Spotify, YT Music, or SoundCloud playlist URL..."
                    className="flex-1 min-w-0 rounded-lg border border-white/15 bg-[#070709] px-2.5 py-1.5 text-base sm:text-xs text-white placeholder:text-zinc-600 focus:border-white/40 focus:outline-none"
                  />
                  <button
                    type="submit"
                    disabled={settingFallback}
                    className="shrink-0 rounded-lg px-3 py-1.5 text-xs font-bold theme-transition disabled:opacity-50"
                    style={{ backgroundColor: "var(--acc)", color: "var(--acc-fg)" }}
                  >
                    {settingFallback ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : "Set"}
                  </button>
                </form>
              )}
            </div>
          </div>
        )}

        {/* SEARCH TAB */}
        {tab === "search" && (
          <div className="space-y-2.5">
            <form onSubmit={handleSearch} className="space-y-2">
              <div className="flex gap-1.5">
                <input
                  value={searchQuery}
                  onChange={(e) => setSearchQuery(e.target.value)}
                  placeholder="Search YT Music / SoundCloud or paste Spotify link..."
                  className="flex-1 min-w-0 rounded-lg border border-white/15 bg-[#111115] px-3 py-2 text-base sm:text-xs text-white placeholder:text-[#92929e] focus:outline-none"
                  style={{ borderColor: searchQuery ? "var(--acc-border)" : undefined }}
                />
                <button
                  type="submit"
                  disabled={searching}
                  className="rounded-lg px-3.5 text-xs font-bold theme-transition disabled:opacity-50"
                  style={{ backgroundColor: "var(--acc)", color: "var(--acc-fg)" }}
                >
                  {searching ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : "Go"}
                </button>
              </div>
              <div className="flex gap-1.5">
                {(
                  [
                    { id: "all", label: "All" },
                    { id: "ytmusic", label: "YT Music" },
                    { id: "soundcloud", label: "SoundCloud" },
                  ] as const
                ).map((f) => (
                  <button
                    key={f.id}
                    type="button"
                    onClick={() => setSearchSource(f.id)}
                    className="rounded-md px-2.5 py-1 text-[11px] font-semibold border transition"
                    style={
                      searchSource === f.id
                        ? {
                            backgroundColor: "var(--surf-2)",
                            borderColor: "var(--line-strong)",
                            color: "var(--fg)",
                          }
                        : {
                            backgroundColor: "transparent",
                            borderColor: "var(--line)",
                            color: "var(--dim)",
                          }
                    }
                  >
                    {f.label}
                  </button>
                ))}
              </div>
            </form>

            {/* Vibe Picks when query is empty */}
            {!searchQuery.trim() && (
              <div className="space-y-2">
                <div className="flex items-center justify-between px-0.5">
                  <div className="flex items-center gap-1.5 text-[10.5px] font-bold uppercase tracking-[0.12em] text-[#92929e]">
                    <Sparkles className="h-3 w-3" style={{ color: "var(--acc)" }} />
                    {vibeSeed ? `Up next ideas • ${vibeSeed}` : "Recommended"}
                  </div>
                  <button
                    type="button"
                    onClick={() => fetchVibeRecs(room.room_code)}
                    disabled={loadingVibe}
                    className="inline-flex items-center gap-1 p-1.5 -mr-1.5 rounded-md text-[11px] text-[#92929e] hover:text-white"
                  >
                    <RefreshCw className={`h-3 w-3 ${loadingVibe ? "animate-spin" : ""}`} /> Refresh
                  </button>
                </div>

                {vibeRecs.length > 0 ? (
                  <div className="divide-y divide-white/8 rounded-xl border border-white/10 bg-[#111115] overflow-hidden">
                    {vibeRecs.map((track) => {
                      const key = `vibe:${track.id}`;
                      const busy = addingId === key;
                      const previewable = canPreviewTrack(track);
                      const isPreviewing = previewable && previewKey === trackPreviewKey(track);
                      return (
                        <div key={key} className="flex items-center gap-2.5 px-3 py-2">
                          {previewable ? (
                            <button
                              type="button"
                              onClick={() => togglePreview(track)}
                              title={isPreviewing ? "Stop preview" : "Preview 15s"}
                              aria-label={isPreviewing ? `Stop preview of ${track.title}` : `Preview ${track.title}`}
                              className="relative h-10 w-10 rounded-md overflow-hidden shrink-0 bg-[#19191f] group"
                            >
                              {track.artwork_url && (
                                <img src={track.artwork_url} alt="" loading="lazy" className="h-full w-full object-cover" />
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
                            <div className="h-10 w-10 rounded-md bg-[#19191f] shrink-0" />
                          )}
                          <div className="min-w-0 flex-1">
                            <div className="truncate text-[13px] font-semibold text-white">
                              {track.title}
                            </div>
                            <div className="flex items-center gap-1.5 truncate text-[11px] text-[#92929e]">
                              <span
                                className="h-1.5 w-1.5 rounded-full shrink-0"
                                style={{ backgroundColor: sourceDotColor(track.source) }}
                              />
                              <span className="truncate">{track.artist}</span>
                              {track.duration_sec > 0 && (
                                <span className="font-mono tabular-nums shrink-0">
                                  • {formatTime(track.duration_sec)}
                                </span>
                              )}
                            </div>
                          </div>
                          <div className="flex items-center gap-1 shrink-0">
                            {canControl && (
                              <button
                                disabled={busy}
                                title="Play next"
                                aria-label={`Play ${track.title} next`}
                                onClick={async () => {
                                  setAddingId(key);
                                  try {
                                    await handleQueueTrack(track, true);
                                    setVibeRecs((prev) => prev.filter((t) => t.id !== track.id));
                                  } catch (err) {
                                    showToast(err instanceof Error ? err.message : "Failed to add song");
                                  } finally {
                                    setAddingId(null);
                                  }
                                }}
                                className="rounded-lg border border-white/12 bg-[#19191f] hover:bg-[#22222a] disabled:opacity-50 p-2 text-zinc-300 hover:text-white"
                              >
                                <ListStart className="h-3.5 w-3.5" />
                              </button>
                            )}
                            <button
                              disabled={busy}
                              aria-label={`Queue ${track.title}`}
                              onClick={async () => {
                                setAddingId(key);
                                try {
                                  await handleQueueTrack(track);
                                  setVibeRecs((prev) => prev.filter((t) => t.id !== track.id));
                                } catch (err) {
                                  showToast(err instanceof Error ? err.message : "Failed to add song");
                                } finally {
                                  setAddingId(null);
                                }
                              }}
                              className="rounded-lg border border-white/15 bg-[#19191f] hover:bg-[#22222a] disabled:opacity-50 p-2 text-white"
                            >
                              {busy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Plus className="h-3.5 w-3.5" />}
                            </button>
                          </div>
                        </div>
                      );
                    })}
                  </div>
                ) : (
                  <div className="rounded-xl border border-dashed border-white/12 p-5 text-center text-xs text-[#92929e]">
                    {loadingVibe
                      ? "Loading recommendations..."
                      : "Play or queue a track to see recommendations here."}
                  </div>
                )}
              </div>
            )}

            {/* Empty / Searching / Error state for Search (avoids premature "No matching tracks" while typing/pasting) */}
            {searchQuery.trim() && searchResults.length === 0 && (() => {
              const q = searchQuery.trim();
              const isUrl = q.startsWith("http://") || q.startsWith("https://") || q.startsWith("spotify:");
              const showEmpty = !searching && !searchError && !isUrl && q.length >= 2 && searchedQuery === q;
              if (!searching && !searchError && !isUrl && !showEmpty) return null;
              return (
                <div className="rounded-xl border border-dashed border-white/12 p-5 text-center text-xs text-[#92929e]">
                  {searching
                    ? "Searching..."
                    : isUrl
                    ? "Press Go to load this link."
                    : searchError
                    ? searchError
                    : "No matching tracks found."}
                </div>
              );
            })()}

            {/* Instant Search Results */}
            {searchQuery.trim() && searchResults.length > 0 && (
              <div className="divide-y divide-white/8 rounded-xl border border-white/10 bg-[#111115] overflow-hidden">
                {searchResults.map((track) => {
                  const key = `${track.source}:${track.id}`;
                  const busy = addingId === key;
                  const previewable = canPreviewTrack(track);
                  const isPreviewing = previewable && previewKey === trackPreviewKey(track);
                  return (
                    <div
                      key={key}
                      className={`flex items-center gap-2.5 px-3 py-2 ${track.is_preview_only ? "opacity-45" : ""}`}
                    >
                      {previewable ? (
                        <button
                          type="button"
                          onClick={() => togglePreview(track)}
                          title={isPreviewing ? "Stop preview" : "Preview 15s"}
                          aria-label={isPreviewing ? `Stop preview of ${track.title}` : `Preview ${track.title}`}
                          className="relative h-10 w-10 rounded-md overflow-hidden shrink-0 bg-[#19191f] group"
                        >
                          {track.artwork_url && (
                            <img src={track.artwork_url} alt="" className="h-full w-full object-cover" />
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
                          className="h-10 w-10 rounded-md object-cover shrink-0 bg-[#19191f]"
                        />
                      ) : (
                        <div className="h-10 w-10 rounded-md bg-[#19191f] shrink-0" />
                      )}
                      <div className="min-w-0 flex-1">
                        <div className="truncate text-[13px] font-semibold text-white">
                          {track.title}
                        </div>
                        <div className="flex items-center gap-1.5 truncate text-[11px] text-[#92929e]">
                          <span
                            className="h-1.5 w-1.5 rounded-full shrink-0"
                            style={{ backgroundColor: sourceDotColor(track.source) }}
                          />
                          <span className="truncate">{track.artist}</span>
                          <span className="font-mono tabular-nums shrink-0">
                            • {formatTime(track.duration_sec)}
                          </span>
                          <span className="hidden sm:inline text-[10px] opacity-70">
                            ({sourceLabel(track.source)})
                          </span>
                        </div>
                        {track.is_preview_only && (
                          <span className="text-[10px] text-amber-400">Go+ 30s Preview Only</span>
                        )}
                      </div>
                      <div className="flex items-center gap-1 shrink-0">
                        {canControl && (
                          <button
                            disabled={track.is_preview_only || busy}
                            title="Play next"
                            aria-label={`Play ${track.title} next`}
                            onClick={async () => {
                              setAddingId(key);
                              try {
                                await handleQueueTrack(track, true);
                              } catch (err) {
                                showToast(err instanceof Error ? err.message : "Failed to add song");
                              } finally {
                                setAddingId(null);
                              }
                            }}
                            className="rounded-lg border border-white/12 bg-[#19191f] hover:bg-[#22222a] disabled:opacity-40 p-2 text-zinc-300 hover:text-white"
                          >
                            <ListStart className="h-3.5 w-3.5" />
                          </button>
                        )}
                        <button
                          disabled={track.is_preview_only || busy}
                          aria-label={`Queue ${track.title}`}
                          onClick={async () => {
                            setAddingId(key);
                            try {
                              await handleQueueTrack(track);
                            } catch (err) {
                              showToast(err instanceof Error ? err.message : "Failed to add song");
                            } finally {
                              setAddingId(null);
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
            )}
          </div>
        )}

        {/* PLAYLISTS TAB */}
        {tab === "playlists" && (
          <Suspense
            fallback={
              <div className="flex items-center justify-center py-8 text-xs text-[#92929e] gap-2">
                <Loader2 className="h-4 w-4 animate-spin" /> Loading playlists...
              </div>
            }
          >
            <PlaylistsPanel
              roomCode={room.room_code}
              isHost={isHost}
              canControl={canControl}
              onQueueTrack={handleQueueTrack}
              previewKey={previewKey}
              onTogglePreview={togglePreview}
              onSetFallback={async (source, playlistId) => {
                const res = await api.setFallbackPlaylist(room.room_code, memberToken, {
                  source,
                  playlist_id: playlistId,
                  shuffle: true,
                });
                showToast(`Auto-DJ set to "${res.name}" (${res.track_count})`);
                setTab("queue");
              }}
              onError={(msg) => showToast(msg)}
            />
          </Suspense>
        )}
      </main>

      {confirmModal && (
        <Suspense
          fallback={
            <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70">
              <Loader2 className="h-6 w-6 animate-spin text-white/70" />
            </div>
          }
        >
          <ConfirmMatchModal
            resolve={confirmModal}
            onConfirm={async (candidate) => {
              setConfirmModal(null);
              try {
                await handleQueueTrack(candidate);
              } catch (err) {
                showToast(err instanceof Error ? err.message : "Failed to add confirmed track");
              }
            }}
            onClose={() => setConfirmModal(null)}
          />
        </Suspense>
      )}

      {showQr && (
        <Suspense
          fallback={
            <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70">
              <Loader2 className="h-6 w-6 animate-spin text-white/70" />
            </div>
          }
        >
          <QrModal
            room={room}
            memberId={memberId}
            isHost={isHost}
            onTransferHost={async (targetId) => {
              if (await safeControl("transfer_host", targetId)) {
                showToast("Host control handed over");
              }
            }}
            onClaimHost={async () => {
              if (await safeControl("claim_host")) {
                showToast("You are now the host");
              }
            }}
            onClearMemberTracks={async (targetId) => {
              if (await safeControl("clear_member_tracks", targetId)) {
                showToast("Cleared guest's queued tracks");
              }
            }}
            onKickMember={async (targetId) => {
              if (await safeControl("kick_member", targetId)) {
                showToast("Guest removed from room");
              }
            }}
            onClose={() => setShowQr(false)}
          />
        </Suspense>
      )}

      {toast && (
        <div
          role="status"
          aria-live="polite"
          className="fixed bottom-[calc(1.25rem+env(safe-area-inset-bottom))] left-1/2 -translate-x-1/2 z-50 rounded-full border border-white/15 bg-[#19191f] text-white px-4 py-2 text-xs font-semibold shadow-2xl"
        >
          {toast}
        </div>
      )}
    </div>
  );
}

export default App;
