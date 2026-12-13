import React from 'react';

interface BackgroundLayerProps {
  theme: 'dark' | 'light';
}

/**
 * Full-bleed designer WebP backgrounds with soft calming blur and scale-up edge
 * clipping so no blurred halo leaks along viewport edges, while FilmGrainLayer
 * sits crisply above as a separate unblurred layer.
 */
export const BackgroundLayer: React.FC<BackgroundLayerProps> = ({ theme }) => {
  const isDark = theme === 'dark';

  return (
    <div className="mesh-backdrop fixed inset-0 overflow-hidden" aria-hidden="true">
      {/* Dark theme wallpaper — soft 18px blur + 1.08x scale to hide edge falloff */}
      <div
        className="absolute inset-0 transition-opacity duration-300 ease-out"
        style={{
          backgroundImage: 'url("/backgrounds/bg-dark.webp")',
          backgroundSize: 'cover',
          backgroundPosition: 'center',
          backgroundRepeat: 'no-repeat',
          filter: 'blur(18px)',
          transform: 'scale(1.08)',
          willChange: 'opacity',
          opacity: isDark ? 1 : 0,
        }}
      />

      {/* Light theme wallpaper — gentle 10px blur + 1.06x scale to hide edge falloff */}
      <div
        className="absolute inset-0 transition-opacity duration-300 ease-out"
        style={{
          backgroundImage: 'url("/backgrounds/bg-light.webp")',
          backgroundSize: 'cover',
          backgroundPosition: 'center',
          backgroundRepeat: 'no-repeat',
          filter: 'blur(10px)',
          transform: 'scale(1.06)',
          willChange: 'opacity',
          opacity: isDark ? 0 : 1,
        }}
      />

      {/* Subtle readability veil — keeps soft tones alive while preserving crisp contrast */}
      <div
        className="absolute inset-0 transition-colors duration-300 ease-out"
        style={{
          backgroundColor: isDark ? 'rgba(4, 7, 16, 0.28)' : 'rgba(255, 255, 255, 0.22)',
        }}
      />
    </div>
  );
};
