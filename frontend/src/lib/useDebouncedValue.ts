import { useCallback, useEffect, useRef, useState } from "react";

export function useDebouncedValue<T>(
  value: T,
  delayMs: number,
  equals: (a: T, b: T) => boolean = Object.is,
): { debounced: T; isDebouncing: boolean; flush: () => void } {
  const [debounced, setDebounced] = useState<T>(value);
  const timerRef = useRef<number | null>(null);
  const latestRef = useRef<T>(value);

  useEffect(() => {
    latestRef.current = value;
  }, [value]);

  useEffect(() => {
    if (equals(debounced, value)) return undefined;
    const timer = window.setTimeout(() => {
      timerRef.current = null;
      setDebounced(value);
    }, delayMs);
    timerRef.current = timer;
    return () => {
      window.clearTimeout(timer);
      timerRef.current = null;
    };
  }, [value, delayMs, debounced, equals]);

  const flush = useCallback(() => {
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current);
      timerRef.current = null;
    }
    setDebounced(latestRef.current);
  }, []);

  return {
    debounced,
    isDebouncing: !equals(debounced, value),
    flush,
  };
}
