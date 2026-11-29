import { useCallback, useState } from 'react';

/** Keeps the causal exploration chain for the side pane and its collapsed spines. */
export function useHypertextStack() {
  const [stack, setStack] = useState<string[]>([]);

  const openId = useCallback((id: string, fromIndex: number) => {
    setStack((previous) => {
      const existing = previous.indexOf(id);
      if (existing !== -1) return previous.slice(0, existing + 1);
      return [...previous.slice(0, fromIndex + 1), id];
    });
  }, []);

  const focusIndex = useCallback((index: number) => {
    setStack((previous) => previous.slice(0, index + 1));
  }, []);

  const closeIndex = useCallback((index: number) => {
    setStack((previous) => previous.filter((_, position) => position !== index));
  }, []);

  const clear = useCallback(() => setStack([]), []);

  return { stack, openId, focusIndex, closeIndex, clear };
}
