import { useEffect, useState, type CSSProperties } from "react";

export interface ArtworkPalette {
  acc: string;
  accFg: string;
  accSoft: string;
  accBorder: string;
  glow1: string;
  glow2: string;
  surfTint: string;
}

export const DEFAULT_PALETTE: ArtworkPalette = {
  acc: "#f4f4f6",
  accFg: "#070709",
  accSoft: "rgba(255, 255, 255, 0.12)",
  accBorder: "rgba(255, 255, 255, 0.30)",
  glow1: "rgba(210, 215, 230, 0.18)",
  glow2: "rgba(120, 125, 145, 0.14)",
  surfTint: "rgba(255, 255, 255, 0.045)",
};

const paletteCache = new Map<string, ArtworkPalette>();

function rgbToHsl(r: number, g: number, b: number): [number, number, number] {
  r /= 255;
  g /= 255;
  b /= 255;
  const max = Math.max(r, g, b);
  const min = Math.min(r, g, b);
  let h = 0;
  let s = 0;
  const l = (max + min) / 2;

  if (max !== min) {
    const d = max - min;
    s = l > 0.5 ? d / (2 - max - min) : d / (max + min);
    switch (max) {
      case r:
        h = (g - b) / d + (g < b ? 6 : 0);
        break;
      case g:
        h = (b - r) / d + 2;
        break;
      case b:
        h = (r - g) / d + 4;
        break;
    }
    h *= 60;
  }
  return [h, s, l];
}

function hslToRgb(h: number, s: number, l: number): [number, number, number] {
  const c = (1 - Math.abs(2 * l - 1)) * s;
  const x = c * (1 - Math.abs(((h / 60) % 2) - 1));
  const m = l - c / 2;
  let r = 0;
  let g = 0;
  let b = 0;
  if (h < 60) [r, g, b] = [c, x, 0];
  else if (h < 120) [r, g, b] = [x, c, 0];
  else if (h < 180) [r, g, b] = [0, c, x];
  else if (h < 240) [r, g, b] = [0, x, c];
  else if (h < 300) [r, g, b] = [x, 0, c];
  else [r, g, b] = [c, 0, x];
  return [
    Math.round((r + m) * 255),
    Math.round((g + m) * 255),
    Math.round((b + m) * 255),
  ];
}

function rgbHex(r: number, g: number, b: number): string {
  return (
    "#" +
    [r, g, b]
      .map((v) => Math.max(0, Math.min(255, v)).toString(16).padStart(2, "0"))
      .join("")
  );
}

function contrastText(r: number, g: number, b: number): string {
  const lin = [r, g, b].map((v) => {
    const s = v / 255;
    return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
  });
  const lum = 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2];
  return lum > 0.34 ? "#070709" : "#ffffff";
}

function extractFromImage(img: HTMLImageElement): ArtworkPalette {
  const canvas = document.createElement("canvas");
  canvas.width = 32;
  canvas.height = 32;
  const ctx = canvas.getContext("2d", { willReadFrequently: true });
  if (!ctx) return DEFAULT_PALETTE;

  ctx.drawImage(img, 0, 0, 32, 32);
  const { data } = ctx.getImageData(0, 0, 32, 32);

  // 18 hue buckets (20 deg each), weighted by saturation & mid-lightness
  const buckets = Array.from({ length: 18 }, () => ({ w: 0, r: 0, g: 0, b: 0 }));
  let totalChroma = 0;

  for (let i = 0; i < data.length; i += 4) {
    if (data[i + 3] < 128) continue;
    const r = data[i];
    const g = data[i + 1];
    const b = data[i + 2];
    const [h, s, l] = rgbToHsl(r, g, b);
    if (s < 0.14 || l < 0.07 || l > 0.94) continue;
    const idx = Math.floor(h / 20) % 18;
    const w = s * s * (1 - Math.abs(l - 0.52) * 1.15);
    if (w <= 0) continue;
    buckets[idx].w += w;
    buckets[idx].r += r * w;
    buckets[idx].g += g * w;
    buckets[idx].b += b * w;
    totalChroma += w;
  }

  buckets.sort((a, b) => b.w - a.w);

  // Monochrome or very low-chroma covers fall back cleanly to Stealth Silver
  if (totalChroma < 4 || buckets[0].w <= 0) {
    return DEFAULT_PALETTE;
  }

  const top = buckets[0];
  const [h1, s1, l1] = rgbToHsl(top.r / top.w, top.g / top.w, top.b / top.w);

  // Vibrant, legible accent on OLED dark surfaces
  const [ar, ag, ab] = hslToRgb(
    h1,
    Math.max(0.66, Math.min(0.94, s1 * 1.1)),
    Math.max(0.54, Math.min(0.65, l1 < 0.48 ? 0.58 : l1))
  );

  // Deep primary ambient glow
  const [gr1, gg1, gb1] = hslToRgb(h1, Math.min(0.9, s1 * 1.05), 0.42);

  // Secondary glow from second distinct hue bucket (or analogous shift)
  let gr2 = gr1;
  let gg2 = gg1;
  let gb2 = gb1;
  if (buckets[1].w > top.w * 0.18) {
    const sec = buckets[1];
    const [h2, s2] = rgbToHsl(sec.r / sec.w, sec.g / sec.w, sec.b / sec.w);
    [gr2, gg2, gb2] = hslToRgb(h2, Math.min(0.85, s2), 0.36);
  } else {
    [gr2, gg2, gb2] = hslToRgb((h1 + 32) % 360, Math.min(0.8, s1), 0.3);
  }

  return {
    acc: rgbHex(ar, ag, ab),
    accFg: contrastText(ar, ag, ab),
    accSoft: `rgba(${ar}, ${ag}, ${ab}, 0.16)`,
    accBorder: `rgba(${ar}, ${ag}, ${ab}, 0.44)`,
    glow1: `rgba(${gr1}, ${gg1}, ${gb1}, 0.38)`,
    glow2: `rgba(${gr2}, ${gg2}, ${gb2}, 0.28)`,
    surfTint: `rgba(${ar}, ${ag}, ${ab}, 0.075)`,
  };
}

export function extractArtworkPalette(artworkUrl?: string | null): Promise<ArtworkPalette> {
  if (!artworkUrl) return Promise.resolve(DEFAULT_PALETTE);
  const cached = paletteCache.get(artworkUrl);
  if (cached) return Promise.resolve(cached);

  return new Promise((resolve) => {
    const img = new Image();
    img.crossOrigin = "anonymous";
    const proxyUrl = `/api/art?url=${encodeURIComponent(artworkUrl)}`;
    let settled = false;

    const finish = (palette: ArtworkPalette, cacheResult = true) => {
      if (settled) return;
      settled = true;
      if (cacheResult) {
        paletteCache.set(artworkUrl, palette);
        if (paletteCache.size > 120) {
          const firstKey = paletteCache.keys().next().value;
          if (firstKey) paletteCache.delete(firstKey);
        }
      }
      resolve(palette);
    };

    img.onload = () => {
      try {
        finish(extractFromImage(img), true);
      } catch {
        finish(DEFAULT_PALETTE, false);
      }
    };
    img.onerror = () => finish(DEFAULT_PALETTE, false);
    img.src = proxyUrl;
  });
}

export function paletteToStyle(p: ArtworkPalette): CSSProperties {
  return {
    "--acc": p.acc,
    "--acc-fg": p.accFg,
    "--acc-soft": p.accSoft,
    "--acc-border": p.accBorder,
    "--glow-1": p.glow1,
    "--glow-2": p.glow2,
    "--surf-tint": p.surfTint,
  } as CSSProperties;
}

export function useArtworkTheme(artworkUrl?: string | null): ArtworkPalette {
  const [palette, setPalette] = useState<ArtworkPalette>(() =>
    artworkUrl ? paletteCache.get(artworkUrl) || DEFAULT_PALETTE : DEFAULT_PALETTE
  );

  useEffect(() => {
    if (!artworkUrl) {
      setPalette(DEFAULT_PALETTE);
      return;
    }
    const cached = paletteCache.get(artworkUrl);
    if (cached) {
      setPalette(cached);
      return;
    }
    let cancelled = false;
    extractArtworkPalette(artworkUrl).then((next) => {
      if (!cancelled) setPalette(next);
    });
    return () => {
      cancelled = true;
    };
  }, [artworkUrl]);

  return palette;
}
