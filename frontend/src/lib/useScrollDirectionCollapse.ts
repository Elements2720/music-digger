import { useCallback, useEffect, useState } from "react";

interface ScrollCheckpoint {
  lastY: number;
  anchorY: number;
}

/**
 * Tracks scroll direction across both window/document and nested scrollable
 * containers (e.g. VirtualList / overflow-y-auto panels) outside open dialogs.
 */
export function useScrollDirectionCollapse(pathname: string): {
  collapsed: boolean;
  setCollapsed: (next: boolean) => void;
} {
  const [state, setState] = useState<{ pathname: string; collapsed: boolean }>({
    pathname,
    collapsed: false,
  });

  const collapsed = state.pathname === pathname ? state.collapsed : false;

  const setCollapsed = useCallback(
    (next: boolean) => {
      setState((prev) =>
        prev.pathname === pathname && prev.collapsed === next
          ? prev
          : { pathname, collapsed: next },
      );
    },
    [pathname],
  );

  useEffect(() => {
    if (typeof window === "undefined") return undefined;

    const history = new WeakMap<EventTarget, ScrollCheckpoint>();
    const initialDocY = Math.max(
      0,
      window.scrollY !== 0
        ? window.scrollY
        : (document.documentElement?.scrollTop ??
          document.body?.scrollTop ??
          0),
    );
    history.set(document, { lastY: initialDocY, anchorY: initialDocY });

    const onScroll = (event: Event) => {
      const target = event.target;
      const targetEl = target instanceof Element ? target : null;
      if (targetEl?.closest('[role="dialog"]')) {
        return;
      }

      let key: EventTarget;
      let rawScrollTop: number;
      const isDocumentScroll =
        !(target instanceof Element) ||
        target === document.documentElement ||
        target === document.body;

      if (isDocumentScroll) {
        key = document;
        rawScrollTop =
          window.scrollY !== 0
            ? window.scrollY
            : (document.documentElement?.scrollTop ??
              document.body?.scrollTop ??
              0);
      } else {
        if (target.scrollHeight <= target.clientHeight + 24) {
          return;
        }
        key = target;
        rawScrollTop = target.scrollTop;
      }

      // Clamp negative iOS rubberband top bounce so overscroll never jitters state.
      const scrollTop = Math.max(0, rawScrollTop);
      const prev = history.get(key) ?? { lastY: 0, anchorY: 0 };
      const step = scrollTop - prev.lastY;

      let anchorY = prev.anchorY;
      if (step > 0 && prev.lastY < prev.anchorY) {
        anchorY = prev.lastY;
      } else if (step < 0 && prev.lastY > prev.anchorY) {
        anchorY = prev.lastY;
      }
      const delta = scrollTop - anchorY;

      if (scrollTop <= 20) {
        anchorY = scrollTop;
        setCollapsed(false);
      } else if (delta >= 14) {
        anchorY = scrollTop;
        setCollapsed(true);
      } else if (delta <= -10) {
        anchorY = scrollTop;
        setCollapsed(false);
      }

      history.set(key, { lastY: scrollTop, anchorY });
    };

    window.addEventListener("scroll", onScroll, {
      capture: true,
      passive: true,
    });
    return () => {
      window.removeEventListener("scroll", onScroll, { capture: true });
    };
  }, [pathname, setCollapsed]);

  return { collapsed, setCollapsed };
}
