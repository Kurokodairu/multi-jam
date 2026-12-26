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

export class PartyAudioReceiver {
  private audioEl: HTMLAudioElement;
  private pc: RTCPeerConnection | null = null;
  private whepSessionUrl: string | null = null;
  private hls: Hls | null = null;
  private opSeq = 0;
  private onUnexpectedDrop?: (reason: string) => void;
  private audioListenersAttached = false;
  private watchdogTimer: ReturnType<typeof setInterval> | null = null;
  private lastTime = 0;
  private stalledTicks = 0;
  private wakeLock: { release: () => Promise<void> } | null = null;
  private visibilityHandler: (() => void) | null = null;
  private webrtcLatencyMs: number | null = null;
  private prevJitterDelay = 0;
  private prevJitterEmitted = 0;
  public activeTransport: ActiveTransport = "off";

  constructor(audioEl: HTMLAudioElement, onUnexpectedDrop?: (reason: string) => void) {
    this.audioEl = audioEl;
    this.audioEl.preload = "none";
    this.onUnexpectedDrop = onUnexpectedDrop;
  }

  private async acquireWakeLock() {
    try {
      const nav = navigator as Navigator & {
        wakeLock?: { request: (type: "screen") => Promise<{ release: () => Promise<void> }> };
      };
      if (nav.wakeLock && !this.wakeLock) {
        this.wakeLock = await nav.wakeLock.request("screen");
      }
    } catch {
      // Wake Lock is best-effort (unsupported or blocked when backgrounded)
    }
  }

  private releaseWakeLock() {
    if (this.wakeLock) {
      this.wakeLock.release().catch(() => {});
      this.wakeLock = null;
    }
    if (this.visibilityHandler) {
      document.removeEventListener("visibilitychange", this.visibilityHandler);
      this.visibilityHandler = null;
    }
  }

  public getWebRtcLatencyMs(): number | null {
    return this.webrtcLatencyMs;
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
    this.lastTime = this.audioEl.currentTime;
    this.stalledTicks = 0;
    this.prevJitterDelay = 0;
    this.prevJitterEmitted = 0;
    if (this.activeTransport === "webrtc") {
      void this.pollWebRtcLatency();
    }

    this.acquireWakeLock();
    if (!this.visibilityHandler && typeof document !== "undefined") {
      this.visibilityHandler = () => {
        if (document.visibilityState === "visible" && this.activeTransport !== "off") {
          this.acquireWakeLock();
        }
      };
      document.addEventListener("visibilitychange", this.visibilityHandler);
    }

    // Check every 4s for silently frozen HLS/MP3 streams (3 consecutive ticks = 12s frozen -> reconnect)
    this.watchdogTimer = setInterval(() => {
      if (this.activeTransport === "off" || this.audioEl.paused) return;
      if (this.activeTransport === "webrtc") {
        if (this.pc && (this.pc.connectionState === "failed" || this.pc.connectionState === "disconnected")) {
          this.onUnexpectedDrop?.(`WebRTC ${this.pc.connectionState}`);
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
          this.onUnexpectedDrop?.("Stream stalled");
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
    this.releaseWakeLock();
  }

  private attachAudioWatchers() {
    if (this.audioListenersAttached) return;
    this.audioListenersAttached = true;
    const handleDrop = (label: string) => () => {
      if (this.activeTransport !== "off") {
        this.onUnexpectedDrop?.(label);
      }
    };
    this.audioEl.addEventListener("error", handleDrop("Audio element error"));
    this.audioEl.addEventListener("ended", handleDrop("Audio stream ended"));
  }

  async connect(
    endpoints: { mp3: string; whep?: string; hls?: string },
    preferred: AudioTransport = "auto"
  ): Promise<ActiveTransport> {
    const myOp = ++this.opSeq;
    await this.disconnectInternal();
    this.attachAudioWatchers();

    const ios = isIOSDevice();
    const order: Array<"webrtc" | "hls" | "mp3"> = [];

    if (preferred === "auto") {
      if (ios) {
        if (endpoints.hls) order.push("hls");
        order.push("mp3");
        if (endpoints.whep) order.push("webrtc");
      } else {
        if (endpoints.whep) order.push("webrtc");
        if (endpoints.hls) order.push("hls");
        order.push("mp3");
      }
    } else {
      order.push(preferred);
      if (preferred !== "mp3") order.push("mp3");
    }

    let lastError: unknown = null;
    for (const mode of order) {
      if (myOp !== this.opSeq) throw new Error("Connection superseded");
      try {
        if (mode === "webrtc" && endpoints.whep) {
          await this.startWebRTC(endpoints.whep, myOp);
          this.activeTransport = "webrtc";
          this.startWatchdog();
          return "webrtc";
        }
        if (mode === "hls" && endpoints.hls) {
          await this.startHLS(endpoints.hls, myOp);
          this.activeTransport = "hls";
          this.startWatchdog();
          return "hls";
        }
        if (mode === "mp3") {
          await this.startMP3(endpoints.mp3);
          this.activeTransport = "mp3";
          this.startWatchdog();
          return "mp3";
        }
      } catch (err) {
        // A newer connect/disconnect owns the audio element now; don't tear it down
        if (myOp !== this.opSeq) throw err;
        lastError = err;
        await this.disconnectInternal();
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
      remoteStream = ev.streams[0] || new MediaStream([ev.track]);
      this.audioEl.srcObject = remoteStream;
    };

    const connectedPromise = new Promise<void>((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error("WebRTC ICE connect timeout")), 6000);
      pc.onconnectionstatechange = () => {
        if (pc.connectionState === "connected") {
          clearTimeout(timer);
          resolve();
        } else if (pc.connectionState === "failed" || pc.connectionState === "closed") {
          clearTimeout(timer);
          reject(new Error(`WebRTC ${pc.connectionState}`));
        }
      };
    });

    const offer = await pc.createOffer();
    await pc.setLocalDescription(offer);

    await new Promise<void>((resolve) => {
      if (pc.iceGatheringState === "complete") {
        resolve();
        return;
      }
      const timeout = setTimeout(resolve, 1500);
      pc.onicegatheringstatechange = () => {
        if (pc.iceGatheringState === "complete") {
          clearTimeout(timeout);
          resolve();
        }
      };
    });

    const ctrl = new AbortController();
    const res = await withTimeout(
      fetch(whepUrl, {
        method: "POST",
        headers: { "Content-Type": "application/sdp" },
        body: pc.localDescription?.sdp || offer.sdp,
        signal: ctrl.signal,
      }),
      5000,
      "WHEP offer"
    ).catch((e) => {
      ctrl.abort();
      throw e;
    });

    if (!res.ok) {
      throw new Error(`WHEP failed (${res.status})`);
    }
    this.whepSessionUrl = res.headers.get("Location");
    const answerSdp = await res.text();
    await pc.setRemoteDescription({ type: "answer", sdp: answerSdp });

    // Require genuine ICE connectivity before declaring success (so unreachable UDP 8189 falls back cleanly)
    await connectedPromise;
    if (opId !== this.opSeq) throw new Error("Connection superseded");
    if (remoteStream && this.audioEl.srcObject !== remoteStream) {
      this.audioEl.srcObject = remoteStream;
    }
    await withTimeout(this.audioEl.play(), 4000, "WebRTC audio play");

    // Monitor ongoing disconnects after initial connection succeeds
    pc.onconnectionstatechange = () => {
      if (
        this.activeTransport === "webrtc" &&
        (pc.connectionState === "failed" || pc.connectionState === "disconnected")
      ) {
        this.onUnexpectedDrop?.(`WebRTC ${pc.connectionState}`);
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
      await withTimeout(this.audioEl.play(), 8000, "Safari LL-HLS play");
      return;
    }
    // Large library, only needed here: Safari plays HLS natively and most others use WebRTC
    const { default: Hls } = await import("hls.js");
    if (opId !== this.opSeq) throw new Error("Connection superseded");
    if (Hls.isSupported()) {
      const hls = new Hls({
        lowLatencyMode: true,
        liveSyncDurationCount: 2,
        liveMaxLatencyDurationCount: 5,
      });
      this.hls = hls;
      await new Promise<void>((resolve, reject) => {
        const timer = setTimeout(() => reject(new Error("HLS load timeout")), 7000);
        hls.on(Hls.Events.MANIFEST_PARSED, () => {
          clearTimeout(timer);
          resolve();
        });
        hls.on(Hls.Events.ERROR, (_ev, data) => {
          if (data.fatal) {
            clearTimeout(timer);
            reject(new Error(data.details || "Fatal HLS error"));
          }
        });
        hls.loadSource(hlsUrl);
        hls.attachMedia(this.audioEl);
      });
      await withTimeout(this.audioEl.play(), 5000, "HLS play");
      hls.on(Hls.Events.ERROR, (_ev, data) => {
        if (data.fatal && this.activeTransport === "hls") {
          this.onUnexpectedDrop?.(`HLS fatal: ${data.details}`);
        }
      });
      return;
    }
    throw new Error("HLS not supported in this browser");
  }

  private async startMP3(mp3Url: string): Promise<void> {
    this.audioEl.srcObject = null;
    const sep = mp3Url.includes("?") ? "&" : "?";
    this.audioEl.src = `${mp3Url}${sep}t=${Date.now()}`;
    await withTimeout(this.audioEl.play(), 6000, "Direct MP3 play");
  }

  async disconnect(): Promise<void> {
    ++this.opSeq;
    await this.disconnectInternal();
  }

  private async disconnectInternal(): Promise<void> {
    this.stopWatchdog();
    this.activeTransport = "off";
    this.webrtcLatencyMs = null;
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
      album: track.album || "DJ Site Party",
      artwork: track.artwork_url
        ? [{ src: track.artwork_url, sizes: "512x512", type: "image/jpeg" }]
        : [],
    });
  } else {
    navigator.mediaSession.metadata = new MediaMetadata({
      title: "DJ Site Party Radio",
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
