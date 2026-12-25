<p>
  <img src="docs/demo-room.png" width="49%" alt="A demo party room with a song playing and five more in the queue">
  <img src="docs/demo-tv.jpg" width="49%" alt="The same room in TV view, with a large cover and a QR code to join">
</p>

Spotify Jam for **YouTube Music, SoundCloud, and Spotify playlists**, self-hosted on Proxmox with live equal-power crossfading, loudness leveling, and dual WebRTC + iPhone LL-HLS streaming.

- **No Spotify playback hacks & no Google cookies required:** YouTube Music (`yt-dlp` + `bgutil-ytdlp-pot-provider`) and SoundCloud stream cookieless from your home server. SoundCloud Go+ 30-second previews are automatically blocked before queueing.
- **Strict "Never Wrong" Spotify Resolver:** Spotify links and playlists resolve via **Odesli (`song.link`) + exact ISRC lookup** against official YouTube Music Art Tracks (checking duration & version tags like `live`, `remix`, `sped up`). If there isn't a 100% exact match, guests get a **1-tap confirm picker with a 15s audio preview** — it never silently plays the wrong song.
- **Playlists for Host & Unlimited Guests:**
  - **Zero login:** anyone can paste a public Spotify, YouTube Music, or SoundCloud playlist URL (saved in their phone browser for future parties).
  - **Optional Spotify OAuth:** add `SPOTIFY_CLIENT_ID` / `SPOTIFY_CLIENT_SECRET` in `.env` so up to 5 regular friends can log in and browse their **private playlists & Liked Songs**.
- **Real DJ Crossfading & Speaker Streaming:**
  - 48 kHz dual-deck PCM mixer with EBU R128 loudness normalization (`-14 LUFS`) and equal-power crossfades (0–12 s) across all sources.
  - Streams via **MediaMTX** as **WebRTC (WHEP)** (<0.5 s latency on laptops/Android) + **LL-HLS** (native locked-screen playback on iPhone Safari / Home Screen PWA), plus a built-in direct MP3 fallback.

Put a new version live after pushing to `main`. This builds the image, sends it to the Docker VM and starts it there. It stops if a party is open, since deploying ends it. Put `DEPLOY_HOST`, `DEPLOY_DIR` and `DEPLOY_URL` in `deploy.env` first:
```bash
./deploy.sh
```

## Quick Start on Proxmox (Docker Compose)
```bash
cp .env.example .env
# Edit .env: set PUBLIC_URL (HTTPS recommended for iPhone LL-HLS & WebRTC) and PUBLIC_HOST (LAN IP or domain)
docker compose up -d --build
```

Open `http://<proxmox-ip>:8080` (or put Caddy/Nginx/Cloudflare Tunnel in front for HTTPS — **HTTPS is required for WebRTC and iOS Safari LL-HLS outside localhost**).

### Optional: Enable Spotify Login (Private Playlists & Liked Songs)
1. In the Spotify Developer Dashboard (Personal Tier, requires 1 Premium account), create an app and add up to 5 friends under **User Management**.
2. Add Redirect URI: `https://your-domain/api/spotify/callback` (or `http://127.0.0.1:8080/api/spotify/callback` for local testing).
3. Put `SPOTIFY_CLIENT_ID`, `SPOTIFY_CLIENT_SECRET`, and `PUBLIC_URL` in `.env`, then restart `docker compose up -d`.

## Local Development (Without Docker)
```bash
# 1. Backend (uses built-in direct MP3 stream when ENABLE_MEDIAMTX=false)
cd server
uv venv && uv pip install -e ".[dev]"
.venv/bin/uvicorn app.main:app --reload --port 8080

# 2. Frontend
cd web
npm install
npm run dev
```
