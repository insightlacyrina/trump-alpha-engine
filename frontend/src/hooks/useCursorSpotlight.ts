import { useEffect } from 'react';

/**
 * Updates --mx and --my CSS variables on all `.hairline-track` elements
 * so radial spotlight illumination glides strictly along 1px borders
 * while keeping interior surfaces 100% matte flat.
 */
export function useCursorSpotlight(selector = '.hairline-track') {
  useEffect(() => {
    const prefersReduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    if (prefersReduced) return;

    let rafId = 0;
    let lastEvent: MouseEvent | null = null;

    const flush = () => {
      rafId = 0;
      if (!lastEvent) return;
      const { clientX, clientY } = lastEvent;
      document.querySelectorAll<HTMLElement>(selector).forEach((el) => {
        const rect = el.getBoundingClientRect();
        el.style.setProperty('--mx', `${clientX - rect.left}px`);
        el.style.setProperty('--my', `${clientY - rect.top}px`);
      });
    };

    const onMove = (e: MouseEvent) => {
      lastEvent = e;
      if (!rafId) rafId = window.requestAnimationFrame(flush);
    };

    window.addEventListener('mousemove', onMove, { passive: true });
    return () => {
      window.removeEventListener('mousemove', onMove);
      if (rafId) window.cancelAnimationFrame(rafId);
    };
  }, [selector]);
}
