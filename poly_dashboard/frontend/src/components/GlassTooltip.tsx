import React, { useCallback, useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { HelpCircle } from 'lucide-react';

interface GlassTooltipProps {
  text: string;
  children?: React.ReactNode;
  maxWidth?: number;
}

interface TooltipCoords {
  left: number;
  top?: number;
  bottom?: number;
  placement: 'top' | 'bottom';
  arrowLeft: number;
}

/**
 * Portal-based glass tooltip rendered directly into document.body at z-index 9999.
 * Automatically flips downward when near the top of the viewport (< 150px) so
 * TopBar, card backdrop-filter, or overflow-hidden containers NEVER clip it.
 */
export const GlassTooltip: React.FC<GlassTooltipProps> = ({
  text,
  children,
  maxWidth = 256,
}) => {
  const triggerRef = useRef<HTMLSpanElement>(null);
  const [open, setOpen] = useState(false);
  const [coords, setCoords] = useState<TooltipCoords | null>(null);

  const computePosition = useCallback(() => {
    const el = triggerRef.current;
    if (!el || typeof window === 'undefined') return;
    const rect = el.getBoundingClientRect();
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const pad = 12;
    const effectiveW = Math.min(maxWidth, vw - pad * 2);

    const openDown = rect.top < 150;
    const triggerCenterX = rect.left + rect.width / 2;
    const left = Math.max(pad, Math.min(vw - effectiveW - pad, triggerCenterX - effectiveW / 2));
    const arrowLeft = Math.max(14, Math.min(effectiveW - 14, triggerCenterX - left));

    if (openDown) {
      setCoords({
        left,
        top: rect.bottom + 10,
        placement: 'bottom',
        arrowLeft,
      });
    } else {
      setCoords({
        left,
        bottom: vh - rect.top + 10,
        placement: 'top',
        arrowLeft,
      });
    }
  }, [maxWidth]);

  const handleOpen = () => {
    computePosition();
    setOpen(true);
  };

  const handleClose = () => {
    setOpen(false);
  };

  useEffect(() => {
    if (!open) return;
    const onScrollOrResize = () => computePosition();
    window.addEventListener('scroll', onScrollOrResize, true);
    window.addEventListener('resize', onScrollOrResize);
    return () => {
      window.removeEventListener('scroll', onScrollOrResize, true);
      window.removeEventListener('resize', onScrollOrResize);
    };
  }, [open, computePosition]);

  return (
    <>
      <span
        ref={triggerRef}
        tabIndex={0}
        aria-label={text}
        onMouseEnter={handleOpen}
        onMouseLeave={handleClose}
        onFocus={handleOpen}
        onBlur={handleClose}
        className="inline-flex items-center justify-center text-slate-400 hover:text-slate-600 dark:text-slate-500 dark:hover:text-slate-200 cursor-help transition-colors focus:outline-none"
      >
        {children ?? <HelpCircle size={13} strokeWidth={2} />}
      </span>

      {open &&
        coords &&
        typeof document !== 'undefined' &&
        createPortal(
          <div
            role="tooltip"
            className="glass-dropdown px-3.5 py-2.5 text-[11.5px] font-normal leading-relaxed text-slate-800 dark:text-slate-100 pointer-events-none select-none"
            style={{
              position: 'fixed',
              zIndex: 9999,
              left: `${coords.left}px`,
              top: coords.top !== undefined ? `${coords.top}px` : undefined,
              bottom: coords.bottom !== undefined ? `${coords.bottom}px` : undefined,
              width: `${Math.min(maxWidth, window.innerWidth - 24)}px`,
            }}
          >
            <span
              aria-hidden="true"
              className="block w-2 h-2 rotate-45 bg-white/90 dark:bg-[#0e1526] border-slate-300/70 dark:border-white/15"
              style={{
                position: 'absolute',
                left: `${coords.arrowLeft - 4}px`,
                ...(coords.placement === 'bottom'
                  ? { top: '-4px', borderTopWidth: '1px', borderLeftWidth: '1px' }
                  : { bottom: '-4px', borderBottomWidth: '1px', borderRightWidth: '1px' }),
              }}
            />
            {text}
          </div>,
          document.body
        )}
    </>
  );
};
