import type Hls from "hls.js";
import type { Track } from "../types";

export type AudioTransport = "auto" | "webrtc" | "hls" | "mp3";
export type ActiveTransport = "off" | "webrtc" | "hls" | "mp3";

export function isIOSDevice(): boolean {
  if (typeof navigator === "undefined") return false;
  return (
    /iPad|iPhone|iPod/.test(navigator.userAgent) ||
    (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1)
  );
}

interface WakeLockSentinelLike {
  released?: boolean;
  release: () => Promise<void>;
  addEventListener?: (event: "release", handler: () => void) => void;
}

export class ScreenWakeLock {
  private sentinel: WakeLockSentinelLike | null = null;
  private visibilityHandler: (() => void) | null = null;
  private active = false;
  private requesting = false;

  async acquire(): Promise<void> {
    this.active = true;
    if (!this.visibilityHandler && typeof document !== "undefined") {
      this.visibilityHandler = () => {
        if (document.visibilityState === "visible" && this.active) {
          void this.request();
        }
      };
      document.addEventListener("visibilitychange", this.visibilityHandler);
    }
    await this.request();
  }

  private async request(): Promise<void> {
    if (this.requesting || !this.active) return;
    try {
      const nav = navigator as Navigator & {
        wakeLock?: { request: (type: "screen") => Promise<WakeLockSentinelLike> };
      };
      if (!nav.wakeLock) return;
      if (this.sentinel && !this.sentinel.released) return;
      this.requesting = true;
      const sentinel = await nav.wakeLock.request("screen");
      if (!this.active) {
        sentinel.release().catch(() => {});
        return;
      }
      this.sentinel = sentinel;
      sentinel.addEventListener?.("release", () => {
        if (this.sentinel === sentinel) this.sentinel = null;
      });
    } catch {
      // Wake Lock is best-effort (unsupported or blocked when backgrounded)
    } finally {
      this.requesting = false;
    }
  }

  release(): void {
    this.active = false;
    if (this.sentinel) {
      const s = this.sentinel;
      this.sentinel = null;
      s.release().catch(() => {});
    }
    if (this.visibilityHandler && typeof document !== "undefined") {
      document.removeEventListener("visibilitychange", this.visibilityHandler);
      this.visibilityHandler = null;
    }
  }
}

function withTimeout<T>(promise: Promise<T>, ms: number, label: string): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error(`${label} timed out`)), ms);
    promise.then(
      (val) => {
        clearTimeout(timer);
        resolve(val);
      },
      (err) => {
        clearTimeout(timer);
        reject(err);
      }
    );
  });
}

export class SupersededError extends Error {
  constructor() {
    super("Connection superseded");
    this.name = "SupersededError";
  }
}

export function isSupersededError(err: unknown): boolean {
  return err instanceof SupersededError || (err instanceof Error && err.message === "Connection superseded");
}

// Remember unreachable WebRTC (e.g. outside LAN with UDP 8189 blocked) for 5 min so reconnects skip straight to HLS/MP3
const WEBRTC_COOLDOWN_MS = 5 * 60 * 1000;
// Valid 8-sample 8kHz mono PCM silent WAV so iOS Safari/WebKit unlocks audio playback reliably
const SILENT_WAV_URI =
  "data:audio/wav;base64,UklGRjQAAABXQVZFZm10IBAAAAABAAEAQB8AAIA+AAACABAAZGF0YRAAAAAAAAAAAAAAAAAAAAAAAAAA";

export class PartyAudioReceiver {
  private audioEl: HTMLAudioElement;
  private pc: RTCPeerConnection | null = null;
  private whepSessionUrl: string | null = null;
  private hls: Hls | null = null;
  private opSeq = 0;
  private onUnexpectedDrop?: (reason: string) => void;
  private onExternalPause?: (paused: boolean) => void;
  private audioListenersAttached = false;
  private watchdogTimer: ReturnType<typeof setInterval> | null = null;
  private connectAbortCtrl: AbortController | null = null;
  private pendingIceReject: ((err: Error) => void) | null = null;
  private lastTime = 0;
  private stalledTicks = 0;
  private wakeLock = new ScreenWakeLock();
  private webrtcLatencyMs: number | null = null;
  private webrtcFailedUntil = 0;
  private prevJitterDelay = 0;
  private prevJitterEmitted = 0;
  private isConnecting = false;
  private dropNotified = false;
  public activeTransport: ActiveTransport = "off";

  constructor(
    audioEl: HTMLAudioElement,
    onUnexpectedDrop?: (reason: string) => void,
    onExternalPause?: (paused: boolean) => void
  ) {
    this.audioEl = audioEl;
    this.audioEl.preload = "none";
    this.onUnexpectedDrop = onUnexpectedDrop;
    this.onExternalPause = onExternalPause;
  }

  public isBoundTo(el: HTMLAudioElement): boolean {
    return this.audioEl === el;
  }

  public resetTransportCache(): void {
    this.webrtcFailedUntil = 0;
  }

  public getWebRtcLatencyMs(): number | null {
    return this.webrtcLatencyMs;
  }

  public getHlsLatencyMs(): number | null {
    const lat = this.hls?.latency;
    if (typeof lat === "number" && Number.isFinite(lat) && lat > 0) {
      return Math.round(lat * 1000);
    }
    return null;
  }

  private notifyDrop(reason: string): void {
    if (this.dropNotified || this.activeTransport === "off" || this.isConnecting) return;
    this.dropNotified = true;
    this.stopWatchdog();
    this.onUnexpectedDrop?.(reason);
  }

  private async pollWebRtcLatency() {
    if (!this.pc || this.activeTransport !== "webrtc") return;
    try {
      const stats = await this.pc.getStats();
      let jitterSec: number | null = null;
      let rttSec = 0;
      stats.forEach((report) => {
        if (report.type === "inbound-rtp" && report.kind === "audio") {
          const delay = Number(report.jitterBufferDelay || 0);
          const emitted = Number(report.jitterBufferEmittedCount || 0);
          const dDelay = delay - this.prevJitterDelay;
          const dEmitted = emitted - this.prevJitterEmitted;
          if (dEmitted > 0 && dDelay >= 0) {
            jitterSec = dDelay / dEmitted;
          } else if (emitted > 0 && delay >= 0) {
            jitterSec = delay / emitted;
          }
          this.prevJitterDelay = delay;
          this.prevJitterEmitted = emitted;
        } else if (
          report.type === "candidate-pair" &&
          report.state === "succeeded" &&
          report.nominated === true &&
          typeof report.currentRoundTripTime === "number"
        ) {
          rttSec = report.currentRoundTripTime;
        }
      });
      if (jitterSec !== null) {
        // Measured WebRTC jitter buffer + one-way RTT + ~120ms server Opus/MediaMTX pipeline
        const est = Math.round((jitterSec + rttSec / 2) * 1000 + 120);
        this.webrtcLatencyMs = Math.max(80, Math.min(1200, est));
      }
    } catch {
      // ignore stats errors
    }
  }

  private startWatchdog() {
    this.stopWatchdog();
    this.dropNotified = false;
    this.lastTime = this.audioEl.currentTime;
    this.stalledTicks = 0;
    this.prevJitterDelay = 0;
    this.prevJitterEmitted = 0;
    if (this.activeTransport === "webrtc") {
      void this.pollWebRtcLatency();
    }

    void this.wakeLock.acquire();

    // Check every 4s for silently frozen HLS/MP3 streams (3 consecutive ticks = 12s frozen -> reconnect)
    this.watchdogTimer = setInterval(() => {
      if (this.activeTransport === "off" || this.audioEl.paused || this.dropNotified) return;
      if (this.activeTransport === "webrtc") {
        if (this.pc && (this.pc.connectionState === "failed" || this.pc.connectionState === "disconnected")) {
          this.notifyDrop(`WebRTC ${this.pc.connectionState}`);
        } else {
          void this.pollWebRtcLatency();
        }
        return;
      }
      const cur = this.audioEl.currentTime;
      if (this.audioEl.readyState < 2 || Math.abs(cur - this.lastTime) < 0.01) {
        this.stalledTicks++;
        if (this.stalledTicks >= 3) {
          this.stalledTicks = 0;
          this.notifyDrop("Stream stalled");
        }
      } else {
        this.stalledTicks = 0;
        this.lastTime = cur;
      }
    }, 4000);
  }

  private stopWatchdog() {
    if (this.watchdogTimer) {
      clearInterval(this.watchdogTimer);
      this.watchdogTimer = null;
    }
    this.wakeLock.release();
  }

  private attachAudioWatchers() {
    if (this.audioListenersAttached) return;
    this.audioListenersAttached = true;
    const handleDrop = (label: string) => () => {
      this.notifyDrop(label);
    };
    this.audioEl.addEventListener("error", handleDrop("Audio element error"));
    this.audioEl.addEventListener("ended", handleDrop("Audio stream ended"));
    this.audioEl.addEventListener("pause", () => {
      if (this.activeTransport !== "off" && !this.isConnecting && !this.dropNotified) {
        this.onExternalPause?.(true);
      }
    });
    this.audioEl.addEventListener("play", () => {
      if (this.activeTransport !== "off" && !this.isConnecting) {
        this.onExternalPause?.(false);
      }
    });
  }

  private primeAudioElement(): void {
    // Invoke play() synchronously inside the user gesture so iOS/mobile Chrome don't expire activation during fallback
    try {
      this.audioEl.srcObject = null;
      this.audioEl.src = SILENT_WAV_URI;
      const p = this.audioEl.play();
      if (p && typeof p.catch === "function") {
        p.catch(() => {});
      }
    } catch {
      // best-effort
    }
  }

  async connect(
    endpoints: { mp3: string; whep?: string; hls?: string },
    preferred: AudioTransport = "auto"
  ): Promise<ActiveTransport> {
    const myOp = ++this.opSeq;
    this.isConnecting = true;
    this.dropNotified = false;
    // Stay 100% synchronous before primeAudioElement() so mobile Safari keeps the user gesture token
    this.disconnectInternal();
    this.attachAudioWatchers();
    this.primeAudioElement();

    const ios = isIOSDevice();
    const skipWebRtc = preferred === "auto" && Date.now() < this.webrtcFailedUntil;
    const order: Array<"webrtc" | "hls" | "mp3"> = [];

    if (preferred === "auto") {
      if (ios) {
        if (endpoints.hls) order.push("hls");
        order.push("mp3");
        if (endpoints.whep && !skipWebRtc) order.push("webrtc");
      } else {
        if (endpoints.whep && !skipWebRtc) order.push("webrtc");
        if (endpoints.hls) order.push("hls");
        order.push("mp3");
      }
    } else {
      if (preferred === "webrtc") this.webrtcFailedUntil = 0;
      order.push(preferred);
      if (preferred !== "mp3") order.push("mp3");
    }

    let lastError: unknown = null;
    try {
      for (const mode of order) {
        if (myOp !== this.opSeq) throw new SupersededError();
        try {
          if (mode === "webrtc" && endpoints.whep) {
            await this.startWebRTC(endpoints.whep, myOp);
            if (myOp !== this.opSeq) throw new SupersededError();
            this.webrtcFailedUntil = 0;
            this.activeTransport = "webrtc";
            this.isConnecting = false;
            this.startWatchdog();
            return "webrtc";
          }
          if (mode === "hls" && endpoints.hls) {
            await this.startHLS(endpoints.hls, myOp);
            if (myOp !== this.opSeq) throw new SupersededError();
            this.activeTransport = "hls";
            this.isConnecting = false;
            this.startWatchdog();
            return "hls";
          }
          if (mode === "mp3") {
            await this.startMP3(endpoints.mp3, myOp);
            if (myOp !== this.opSeq) throw new SupersededError();
            this.activeTransport = "mp3";
            this.isConnecting = false;
            this.startWatchdog();
            return "mp3";
          }
        } catch (err) {
          // A newer connect/disconnect owns the audio element now; don't tear it down
          if (myOp !== this.opSeq || isSupersededError(err)) throw err;
          const isTransient = Boolean((err as { transient?: boolean })?.transient);
          const isNotAllowed = err instanceof Error && err.name === "NotAllowedError";
          if (mode === "webrtc" && preferred === "auto" && !isTransient && !isNotAllowed) {
            this.webrtcFailedUntil = Date.now() + WEBRTC_COOLDOWN_MS;
          }
          lastError = err;
          this.disconnectInternal();
        }
      }
    } finally {
      if (myOp === this.opSeq) {
        this.isConnecting = false;
      }
    }

    throw lastError instanceof Error ? lastError : new Error("Could not connect to audio stream");
  }

  private async startWebRTC(whepUrl: string, opId: number): Promise<void> {
    const pc = new RTCPeerConnection({
      iceServers: [{ urls: "stun:stun.l.google.com:19302" }],
    });
    this.pc = pc;
    pc.addTransceiver("audio", { direction: "recvonly" });

    let remoteStream: MediaStream | null = null;
    pc.ontrack = (ev) => {
      if (opId !== this.opSeq) return;
      remoteStream = ev.streams[0] || new MediaStream([ev.track]);
      this.audioEl.srcObject = remoteStream;
    };

    const offer = await pc.createOffer();
    if (opId !== this.opSeq) throw new SupersededError();
    await pc.setLocalDescription(offer);
    if (opId !== this.opSeq) throw new SupersededError();

    await new Promise<void>((resolve) => {
      if (pc.iceGatheringState === "complete") {
        resolve();
        return;
      }
      const timeout = setTimeout(resolve, 800);
      pc.onicegatheringstatechange = () => {
        if (pc.iceGatheringState === "complete") {
          clearTimeout(timeout);
          resolve();
        }
      };
    });
    if (opId !== this.opSeq) throw new SupersededError();

    const ctrl = new AbortController();
    this.connectAbortCtrl = ctrl;
    const res = await withTimeout(
      fetch(whepUrl, {
        method: "POST",
        headers: { "Content-Type": "application/sdp" },
        body: pc.localDescription?.sdp || offer.sdp,
        signal: ctrl.signal,
      }),
      4500,
      "WHEP offer"
    ).catch((e) => {
      ctrl.abort();
      if (opId !== this.opSeq) throw new SupersededError();
      const err = e instanceof Error ? e : new Error("WHEP offer failed");
      (err as { transient?: boolean }).transient = true;
      throw err;
    });
    if (this.connectAbortCtrl === ctrl) this.connectAbortCtrl = null;
    if (opId !== this.opSeq) {
      const loc = res.headers.get("Location");
      if (loc) fetch(loc, { method: "DELETE" }).catch(() => {});
      throw new SupersededError();
    }

    if (!res.ok) {
      const err = new Error(`WHEP failed (${res.status})`) as Error & { transient?: boolean };
      if ([404, 502, 503, 504].includes(res.status)) err.transient = true;
      throw err;
    }
    this.whepSessionUrl = res.headers.get("Location");
    const answerSdp = await res.text();
    if (opId !== this.opSeq) throw new SupersededError();
    await pc.setRemoteDescription({ type: "answer", sdp: answerSdp });
    if (opId !== this.opSeq) throw new SupersededError();

    // Start ICE connectivity timer after SDP answer arrives (aborted cleanly by disconnectInternal)
    if (pc.connectionState !== "connected") {
      await new Promise<void>((resolve, reject) => {
        const timer = setTimeout(() => {
          if (this.pendingIceReject === abortIce) this.pendingIceReject = null;
          reject(new Error("WebRTC ICE connect timeout"));
        }, 3200);
        const abortIce = (err: Error) => {
          clearTimeout(timer);
          if (this.pendingIceReject === abortIce) this.pendingIceReject = null;
          reject(err);
        };
        this.pendingIceReject = abortIce;
        pc.onconnectionstatechange = () => {
          if (pc.connectionState === "connected") {
            clearTimeout(timer);
            if (this.pendingIceReject === abortIce) this.pendingIceReject = null;
            resolve();
          } else if (pc.connectionState === "failed" || pc.connectionState === "closed") {
            clearTimeout(timer);
            if (this.pendingIceReject === abortIce) this.pendingIceReject = null;
            reject(new Error(`WebRTC ${pc.connectionState}`));
          }
        };
      });
    }

    if (opId !== this.opSeq) throw new SupersededError();
    if (remoteStream && this.audioEl.srcObject !== remoteStream) {
      this.audioEl.srcObject = remoteStream;
    }
    await withTimeout(this.audioEl.play(), 4000, "WebRTC audio play");
    if (opId !== this.opSeq) throw new SupersededError();

    // Monitor ongoing disconnects after initial connection succeeds
    pc.onconnectionstatechange = () => {
      if (
        this.activeTransport === "webrtc" &&
        (pc.connectionState === "failed" || pc.connectionState === "disconnected")
      ) {
        this.notifyDrop(`WebRTC ${pc.connectionState}`);
      }
    };
  }

  private async startHLS(hlsUrl: string, opId: number): Promise<void> {
    this.audioEl.srcObject = null;
    // Chromium also claims native HLS support, but fails on MediaMTX's EXT-X-GAP
    // placeholder segments, so only Apple browsers play natively.
    const isApple = isIOSDevice() || navigator.vendor.startsWith("Apple");
    if (isApple && this.audioEl.canPlayType("application/vnd.apple.mpegurl")) {
      this.audioEl.src = hlsUrl;
      await withTimeout(this.audioEl.play(), 6500, "Safari LL-HLS play");
      if (opId !== this.opSeq) throw new SupersededError();
      return;
    }
    // Use hls.light (drops EME/subtitles/alt-audio not needed for unencrypted AAC LL-HLS)
    const { default: Hls } = await import("hls.js/light");
    if (opId !== this.opSeq) throw new SupersededError();
    if (Hls.isSupported()) {
      const hls = new Hls({
        lowLatencyMode: true,
        liveSyncDurationCount: 2,
        liveMaxLatencyDurationCount: 5,
      });
      this.hls = hls;
      await new Promise<void>((resolve, reject) => {
        const timer = setTimeout(() => {
          if (this.pendingIceReject === abortHls) this.pendingIceReject = null;
          reject(new Error("HLS load timeout"));
        }, 6500);
        const abortHls = (err: Error) => {
          clearTimeout(timer);
          if (this.pendingIceReject === abortHls) this.pendingIceReject = null;
          reject(err);
        };
        this.pendingIceReject = abortHls;
        hls.on(Hls.Events.MANIFEST_PARSED, () => {
          clearTimeout(timer);
          if (this.pendingIceReject === abortHls) this.pendingIceReject = null;
          resolve();
        });
        hls.on(Hls.Events.ERROR, (_ev, data) => {
          if (data.fatal) {
            clearTimeout(timer);
            if (this.pendingIceReject === abortHls) this.pendingIceReject = null;
            reject(new Error(data.details || "Fatal HLS error"));
          }
        });
        hls.loadSource(hlsUrl);
        hls.attachMedia(this.audioEl);
      });
      if (opId !== this.opSeq) throw new SupersededError();
      await withTimeout(this.audioEl.play(), 5000, "HLS play");
      if (opId !== this.opSeq) throw new SupersededError();
      hls.on(Hls.Events.ERROR, (_ev, data) => {
        if (data.fatal && this.activeTransport === "hls") {
          this.notifyDrop(`HLS fatal: ${data.details}`);
        }
      });
      return;
    }
    throw new Error("HLS not supported in this browser");
  }

  private async startMP3(mp3Url: string, opId: number): Promise<void> {
    this.audioEl.srcObject = null;
    const sep = mp3Url.includes("?") ? "&" : "?";
    this.audioEl.src = `${mp3Url}${sep}t=${Date.now()}`;
    if (opId !== this.opSeq) throw new SupersededError();
    await withTimeout(this.audioEl.play(), 6000, "Direct MP3 play");
    if (opId !== this.opSeq) throw new SupersededError();
  }

  disconnectSync(): void {
    ++this.opSeq;
    this.isConnecting = false;
    this.dropNotified = false;
    this.disconnectInternal();
  }

  async disconnect(): Promise<void> {
    this.disconnectSync();
  }

  private disconnectInternal(): void {
    this.stopWatchdog();
    this.activeTransport = "off";
    this.webrtcLatencyMs = null;
    if (this.connectAbortCtrl) {
      const c = this.connectAbortCtrl;
      this.connectAbortCtrl = null;
      c.abort();
    }
    if (this.pendingIceReject) {
      const rejectFn = this.pendingIceReject;
      this.pendingIceReject = null;
      rejectFn(new SupersededError());
    }
    this.audioEl.pause();
    this.audioEl.srcObject = null;
    this.audioEl.removeAttribute("src");
    this.audioEl.load();

    if (this.hls) {
      this.hls.destroy();
      this.hls = null;
    }
    if (this.pc) {
      this.pc.onconnectionstatechange = null;
      this.pc.close();
      this.pc = null;
    }
    if (this.whepSessionUrl) {
      fetch(this.whepSessionUrl, { method: "DELETE" }).catch(() => {});
      this.whepSessionUrl = null;
    }
  }
}

export function updateMediaSession(
  track: Track | null | undefined,
  state: "playing" | "paused" | "idle" | "loading",
  handlers?: { onPlay?: () => void; onPause?: () => void; onSkip?: () => void }
): void {
  if (typeof navigator === "undefined" || !("mediaSession" in navigator)) return;

  if (track) {
    navigator.mediaSession.metadata = new MediaMetadata({
      title: track.title,
      artist: track.artist,
      album: track.album || "Multi-Jam Party",
      artwork: track.artwork_url
        ? [{ src: track.artwork_url, sizes: "512x512", type: "image/jpeg" }]
        : [],
    });
  } else {
    navigator.mediaSession.metadata = new MediaMetadata({
      title: "Multi-Jam Party Radio",
      artist: "Waiting for next track...",
    });
  }

  navigator.mediaSession.playbackState =
    state === "playing" ? "playing" : state === "paused" ? "paused" : "none";

  try {
    navigator.mediaSession.setActionHandler("play", handlers?.onPlay || null);
    navigator.mediaSession.setActionHandler("pause", handlers?.onPause || null);
    navigator.mediaSession.setActionHandler("nexttrack", handlers?.onSkip || null);
  } catch {
    // ignore unsupported actions
  }
}

export function clearMediaSession(): void {
  if (typeof navigator === "undefined" || !("mediaSession" in navigator)) return;
  try {
    navigator.mediaSession.metadata = null;
    navigator.mediaSession.playbackState = "none";
    navigator.mediaSession.setActionHandler("play", null);
    navigator.mediaSession.setActionHandler("pause", null);
    navigator.mediaSession.setActionHandler("nexttrack", null);
  } catch {
    // ignore unsupported actions
  }
}
