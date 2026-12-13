import React, { useEffect, useMemo } from 'react';

let cachedGaussianGrainUrl: string | null = null;

/**
 * Generates a seamless 256x256 monochrome Gaussian noise tile strictly centered
 * around neutral 50% gray (128 ± gaussian * 26). Rendered at 2x Retina density
 * (128px x 128px) with mix-blend-mode: overlay so grain naturally reacts to
 * scene luminance — vanishing in deep obsidian shadows and shimmering gently
 * across glowing spheres, neon gradients, and glass highlights.
 */
function createLuminanceFilmGrainTile(size = 256): string {
  if (cachedGaussianGrainUrl) return cachedGaussianGrainUrl;
  if (typeof document === 'undefined') return '';

  const canvas = document.createElement('canvas');
  canvas.width = size;
  canvas.height = size;
  const ctx = canvas.getContext('2d');
  if (!ctx) return '';

  const img = ctx.createImageData(size, size);
  const data = img.data;

  // Deterministic Mulberry32 PRNG for clean, repeatable 35mm fine grain
  let seed = 0x51f15e57;
  const nextRand = () => {
    seed |= 0;
    seed = (seed + 0x6d2b79f5) | 0;
    let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };

  const sigma = 26;
  for (let i = 0; i < data.length; i += 4) {
    const u1 = Math.max(1e-7, nextRand());
    const u2 = nextRand();
    const gauss = Math.sqrt(-2.0 * Math.log(u1)) * Math.cos(2.0 * Math.PI * u2);
    const v = Math.max(0, Math.min(255, Math.round(128 + gauss * sigma)));
    data[i] = v;
    data[i + 1] = v;
    data[i + 2] = v;
    data[i + 3] = 255;
  }

  ctx.putImageData(img, 0, 0);
  cachedGaussianGrainUrl = canvas.toDataURL('image/png');
  return cachedGaussianGrainUrl;
}

export const FilmGrainLayer: React.FC = () => {
  const dataUrl = useMemo(() => createLuminanceFilmGrainTile(256), []);

  useEffect(() => {
    if (!dataUrl || typeof document === 'undefined') return;
    document.documentElement.style.setProperty('--polyhub-grain-url', `url("${dataUrl}")`);
  }, [dataUrl]);

  if (!dataUrl) return null;

  return (
    <div
      aria-hidden="true"
      className="film-grain-overlay"
      style={{
        backgroundImage: `url("${dataUrl}")`,
      }}
    />
  );
};
