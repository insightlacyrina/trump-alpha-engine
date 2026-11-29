import { useCallback, useEffect, useRef, useState } from 'react';

/**
 * Keeps critical explanatory copy hidden by default; reveals it with a
 * non-linear materialize transition only after continuous `delayMs` (default 3000ms)
 * hover over the target module.
 */
export function useDeepHoverHint(delayMs = 3000) {
  const [revealed, setRevealed] = useState(false);
  const timerRef = useRef<number | null>(null);

  const clear = useCallback(() => {
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current);
      timerRef.current = null;
    }
  }, []);

  const onMouseEnter = useCallback(() => {
    clear();
    timerRef.current = window.setTimeout(() => setRevealed(true), delayMs);
  }, [clear, delayMs]);

  const onMouseLeave = useCallback(() => {
    clear();
    setRevealed(false);
  }, [clear]);

  useEffect(() => clear, [clear]);

  return { revealed, bind: { onMouseEnter, onMouseLeave } };
}
