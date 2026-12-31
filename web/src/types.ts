export type TrackSource = "ytmusic" | "soundcloud" | "spotify";

export interface Track {
  id: string;
  source: TrackSource;
  playback_source?: "ytmusic" | "soundcloud" | null;
  playback_id?: string | null;
  playback_url?: string | null;
  title: string;
  artist: string;
  album?: string | null;
  duration_sec: number;
  artwork_url?: string | null;
  source_url?: string | null;
  isrc?: string | null;
  exact_match: boolean;
  match_note?: string | null;
  is_preview_only: boolean;
  is_official_audio?: boolean;
}

export interface QueueItem {
  queue_item_id: string;
  track: Track;
  added_by: string;
  added_by_id: string;
  added_at: number;
  skip_votes: string[];
  is_fallback?: boolean;
}

export interface FallbackPlaylistState {
  name: string;
  source: TrackSource;
  total_tracks: number;
  shuffle: boolean;
  mode?: "playlist" | "vibe";
  next_track?: Track | null;
}

export interface ResolveResult {
  status: "matched" | "needs_confirm" | "unavailable";
  track?: Track | null;
  candidates: Track[];
  reason?: string | null;
}

export interface PlaylistSummary {
  id: string;
  source: TrackSource;
  name: string;
  owner?: string | null;
  track_count?: number | null;
  artwork_url?: string | null;
  url?: string | null;
  is_private?: boolean;
}

export interface PlaylistDetail {
  playlist: PlaylistSummary;
  tracks: Track[];
}

export interface RoomMember {
  user_id: string;
  name: string;
  is_host: boolean;
  online: boolean;
}

export interface PlaybackStatus {
  state: "idle" | "playing" | "paused" | "loading";
  current_item?: QueueItem | null;
  position_sec: number;
  duration_sec: number;
  crossfade_sec: number;
  volume: number;
  is_crossfading: boolean;
  next_ready: boolean;
}

export interface RoomState {
  room_code: string;
  host_id: string;
  host_name: string;
  host_online: boolean;
  can_claim_host: boolean;
  members: RoomMember[];
  playback: PlaybackStatus;
  queue: QueueItem[];
  /** Only in REST responses; left out of live updates to keep them small. */
  history?: QueueItem[];
  fallback?: FallbackPlaylistState | null;
  fair_queue: boolean;
  open_controls: boolean;
  vote_skip_threshold: number;
  stream_endpoints: {
    mp3: string;
    whep?: string;
    hls?: string;
  };
  spotify_oauth_enabled: boolean;
}

/** Sent every second while playing when nothing but the position changed. */
export interface PositionTick {
  type: "tick";
  position_sec: number;
}

/** Low-priority sub-bass level tick sent only to TV stage viewers. */
export interface VisualTick {
  type: "v";
  b: number;
}

export type RoomMessage = RoomState | PositionTick | VisualTick;

export interface RoomSessionResponse {
  room: RoomState;
  member_id: string;
  member_token: string;
}

export interface SpotifyMe {
  oauth_enabled: boolean;
  connected: boolean;
  profile?: {
    display_name: string;
    spotify_user_id?: string;
  } | null;
}

export interface LyricWord {
  text: string;
  start_ms: number;
  end_ms: number;
}

export interface LyricLine {
  text: string;
  start_ms: number;
  end_ms?: number | null;
  words: LyricWord[];
}

export interface LyricsResponse {
  found: boolean;
  instrumental: boolean;
  sync_type: "word" | "line" | "plain" | "none";
  source?: string | null;
  lines: LyricLine[];
}
