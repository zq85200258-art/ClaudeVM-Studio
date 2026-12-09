import type { Transition } from 'motion/react';

/**
 * Apple-style spring physics presets for Motion (`motion/react`).
 *
 * Calibrated from Framekit UI's Apple spring reference and SwiftUI's
 * `.snappy` / `.smooth` curves — fast, responsive, near-critically damped
 * with restrained or zero jarring bounce.
 */
export const SPRING_PILL: Transition = {
  type: 'spring',
  stiffness: 460,
  damping: 36,
  mass: 1,
};

export const SPRING_CONTROL: Transition = {
  type: 'spring',
  stiffness: 420,
  damping: 32,
  mass: 1,
};

export const SPRING_POPOVER: Transition = {
  type: 'spring',
  stiffness: 430,
  damping: 32,
  mass: 0.92,
};

export const SPRING_TOAST: Transition = {
  type: 'spring',
  stiffness: 420,
  damping: 30,
  mass: 0.88,
};

export const SPRING_SURFACE: Transition = {
  type: 'spring',
  stiffness: 380,
  damping: 36,
  mass: 0.8,
};

const HIGHLIGHT_SELECTOR = '.glass-card, .topbar, .rdp-dockbar, .glass-popover';

/**
 * Konsta-style restrained pointer-follow radial specular highlight across
 * glass surfaces. Runs outside React state via rAF for zero re-renders.
 */
export function attachGlassPointerHighlight(): () => void {
  if (typeof window === 'undefined' || typeof document === 'undefined') {
    return () => {};
  }
  const reduced = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
  if (reduced) return () => {};

  let activeEl: HTMLElement | null = null;
  let rafId = 0;
  let latestX = 0;
  let latestY = 0;
  let latestTarget: EventTarget | null = null;

  const clearActive = () => {
    if (activeEl) {
      activeEl.style.setProperty('--hl-o', '0');
      activeEl = null;
    }
  };

  const flush = () => {
    rafId = 0;
    const node = latestTarget instanceof Element ? latestTarget : null;
    const hit = (node?.closest(HIGHLIGHT_SELECTOR) as HTMLElement | null) ?? null;

    if (activeEl && activeEl !== hit) {
      activeEl.style.setProperty('--hl-o', '0');
    }
    activeEl = hit;
    if (!hit) return;

    const rect = hit.getBoundingClientRect();
    hit.style.setProperty('--mx', `${(latestX - rect.left).toFixed(1)}px`);
    hit.style.setProperty('--my', `${(latestY - rect.top).toFixed(1)}px`);
    hit.style.setProperty('--hl-o', '1');
  };

  const onPointerMove = (e: PointerEvent) => {
    if (e.pointerType === 'touch') return;
    latestX = e.clientX;
    latestY = e.clientY;
    latestTarget = e.target;
    if (!rafId) {
      rafId = window.requestAnimationFrame(flush);
    }
  };

  const onWindowLeave = () => {
    if (rafId) {
      window.cancelAnimationFrame(rafId);
      rafId = 0;
    }
    clearActive();
  };

  window.addEventListener('pointermove', onPointerMove, { passive: true });
  window.addEventListener('pointercancel', onWindowLeave, { passive: true });
  window.addEventListener('blur', onWindowLeave);
  document.addEventListener('mouseleave', onWindowLeave);

  return () => {
    if (rafId) window.cancelAnimationFrame(rafId);
    window.removeEventListener('pointermove', onPointerMove);
    window.removeEventListener('pointercancel', onWindowLeave);
    window.removeEventListener('blur', onWindowLeave);
    document.removeEventListener('mouseleave', onWindowLeave);
    clearActive();
  };
}
