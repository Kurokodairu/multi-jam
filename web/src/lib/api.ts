import type {
  LyricsResponse,
  PlaylistDetail,
  PlaylistSummary,
  ResolveResult,
  RoomSessionResponse,
  RoomState,
  SpotifyMe,
  Track,
} from "../types";

async function jsonFetch<T>(url: string, init?: RequestInit, memberToken?: string): Promise<T> {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    ...((init?.headers as Record<string, string>) || {}),
  };
  if (memberToken) {
    headers["X-Member-Token"] = memberToken;
  }

  const method = (init?.method || "GET").toUpperCase();
  const maxAttempts = method === "GET" ? 2 : 1;

  let lastErr: unknown = null;
  for (let attempt = 0; attempt < maxAttempts; attempt++) {
    try {
      const res = await fetch(url, {
        credentials: "include",
        ...init,
        headers,
      });
      if (!res.ok) {
        if (attempt + 1 < maxAttempts && [502, 503, 504].includes(res.status)) {
          await new Promise((r) => setTimeout(r, 450));
          continue;
        }
        let msg = `Request failed (${res.status})`;
        try {
          const err = await res.json();
          if (err.detail) msg = String(err.detail);
        } catch {
          // ignore
        }
        const errObj = new Error(msg) as Error & { status?: number };
        errObj.status = res.status;
        throw errObj;
      }
      return (await res.json()) as T;
    } catch (err) {
      if ((err as { name?: string })?.name === "AbortError") throw err;
      lastErr = err;
      const status = (err as { status?: number })?.status;
      if (attempt + 1 < maxAttempts && !status) {
        await new Promise((r) => setTimeout(r, 450));
        continue;
      }
      throw err;
    }
  }
  throw lastErr;
}

export const api = {
  createRoom(hostName: string) {
    return jsonFetch<RoomSessionResponse>("/api/rooms", {
      method: "POST",
      body: JSON.stringify({ host_name: hostName }),
    });
  },

  joinRoom(code: string, name: string) {
    return jsonFetch<RoomSessionResponse>(`/api/rooms/${encodeURIComponent(code)}/join`, {
      method: "POST",
      body: JSON.stringify({ name }),
    });
  },

  getRoom(code: string, signal?: AbortSignal) {
    return jsonFetch<RoomState>(`/api/rooms/${encodeURIComponent(code)}`, { signal });
  },

  search(q: string, source: "all" | "ytmusic" | "soundcloud" = "all", signal?: AbortSignal) {
    const params = new URLSearchParams({ q, source });
    return jsonFetch<{ mode: "search" | "url"; results: Track[]; resolve?: ResolveResult }>(
      `/api/search?${params.toString()}`,
      { signal }
    );
  },

  getRecommendations(code: string, signal?: AbortSignal) {
    return jsonFetch<{ seed_title?: string | null; results: Track[] }>(
      `/api/rooms/${encodeURIComponent(code)}/recommendations`,
      { signal }
    );
  },

  addToQueue(
    code: string,
    memberToken: string,
    payload: {
      track?: Track;
      url?: string;
      play_next?: boolean;
    }
  ) {
    return jsonFetch<{ queued: boolean; resolve: ResolveResult }>(
      `/api/rooms/${encodeURIComponent(code)}/queue`,
      {
        method: "POST",
        body: JSON.stringify(payload),
      },
      memberToken
    );
  },

  removeFromQueue(code: string, itemId: string, memberToken: string) {
    return jsonFetch<{ removed: boolean }>(
      `/api/rooms/${encodeURIComponent(code)}/queue/${encodeURIComponent(itemId)}`,
      { method: "DELETE" },
      memberToken
    );
  },

  reorderQueue(code: string, memberToken: string, orderedIds: string[]) {
    return jsonFetch<{ ok: boolean }>(
      `/api/rooms/${encodeURIComponent(code)}/queue/reorder`,
      {
        method: "POST",
        body: JSON.stringify({ ordered_ids: orderedIds }),
      },
      memberToken
    );
  },

  control(
    code: string,
    memberToken: string,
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
  ) {
    return jsonFetch<{ ok: boolean }>(
      `/api/rooms/${encodeURIComponent(code)}/control`,
      {
        method: "POST",
        body: JSON.stringify({ action, value }),
      },
      memberToken
    );
  },

  voteSkip(code: string, memberToken: string) {
    return jsonFetch<{ skipped: boolean }>(
      `/api/rooms/${encodeURIComponent(code)}/vote-skip`,
      { method: "POST" },
      memberToken
    );
  },

  setFallbackPlaylist(
    code: string,
    memberToken: string,
    payload: {
      url?: string;
      source?: "spotify" | "ytmusic" | "soundcloud";
      playlist_id?: string;
      shuffle?: boolean;
      mode?: "playlist" | "vibe";
    }
  ) {
    return jsonFetch<{ ok: boolean; name: string; track_count: number; mode?: "playlist" | "vibe" }>(
      `/api/rooms/${encodeURIComponent(code)}/fallback`,
      { method: "POST", body: JSON.stringify(payload) },
      memberToken
    );
  },

  updateFallbackPlaylist(code: string, memberToken: string, shuffle: boolean) {
    return jsonFetch<{ ok: boolean }>(
      `/api/rooms/${encodeURIComponent(code)}/fallback`,
      { method: "PATCH", body: JSON.stringify({ shuffle }) },
      memberToken
    );
  },

  clearFallbackPlaylist(code: string, memberToken: string) {
    return jsonFetch<{ ok: boolean }>(
      `/api/rooms/${encodeURIComponent(code)}/fallback`,
      { method: "DELETE" },
      memberToken
    );
  },

  spotifyMe() {
    return jsonFetch<SpotifyMe>("/api/spotify/me");
  },

  spotifyLogout() {
    return jsonFetch<{ ok: boolean }>("/api/spotify/logout", { method: "POST" });
  },

  spotifyMyPlaylists() {
    return jsonFetch<PlaylistSummary[]>("/api/spotify/playlists");
  },

  importPlaylist(url: string) {
    return jsonFetch<{
      kind: "playlist" | "profile";
      detail?: PlaylistDetail;
      playlists?: PlaylistSummary[];
    }>("/api/playlists/import", {
      method: "POST",
      body: JSON.stringify({ url }),
    });
  },

  getPlaylistDetail(source: string, playlistId: string) {
    return jsonFetch<PlaylistDetail>(
      `/api/playlists/${encodeURIComponent(source)}/${encodeURIComponent(playlistId)}`
    );
  },

  getLyrics(
    params: { title: string; artist?: string; duration?: number; videoId?: string | null },
    signal?: AbortSignal
  ) {
    const q = new URLSearchParams({ title: params.title });
    if (params.artist) q.set("artist", params.artist);
    if (params.duration && params.duration > 0) q.set("duration", String(Math.round(params.duration)));
    if (params.videoId) q.set("video_id", params.videoId);
    return jsonFetch<LyricsResponse>(`/api/lyrics?${q.toString()}`, { signal });
  },
};

export function formatTime(sec: number): string {
  const s = Math.max(0, Math.floor(sec || 0));
  const m = Math.floor(s / 60);
  const rem = s % 60;
  return `${m}:${rem.toString().padStart(2, "0")}`;
}
