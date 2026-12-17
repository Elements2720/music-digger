import {
  measureElement,
  observeElementRect,
  useVirtualizer,
} from "@tanstack/react-virtual";
import { useRef } from "react";
import type { ReactNode } from "react";

const JSDOM_FALLBACK_RECT = { width: 1024, height: 800 };

export interface VirtualListProps<T> {
  items: readonly T[];
  estimateSize: number;
  getItemKey: (item: T, index: number) => string | number;
  renderItem: (item: T, index: number) => ReactNode;
  className?: string;
  listRole?: "list" | "log";
  itemRole?: "listitem";
  overscan?: number;
  dataTestId?: string;
}

/**
 * Shared React 19 compatible (`useFlushSync: false`) virtualized scroll container.
 * Uses native DOM measurements in real browsers and falls back to an 800px viewport
 * in 0-height JSDOM environments so unit tests render visible rows without layout mocks.
 */
export function VirtualList<T>({
  items,
  estimateSize,
  getItemKey,
  renderItem,
  className = "",
  listRole,
  itemRole,
  overscan = 8,
  dataTestId,
}: VirtualListProps<T>) {
  const parentRef = useRef<HTMLDivElement | null>(null);

  // eslint-disable-next-line react-hooks/incompatible-library
  const virtualizer = useVirtualizer({
    count: items.length,
    getScrollElement: () => parentRef.current,
    estimateSize: () => estimateSize,
    getItemKey: (index) => getItemKey(items[index]!, index),
    overscan,
    useFlushSync: false,
    initialRect: JSDOM_FALLBACK_RECT,
    observeElementRect: (instance, cb) =>
      observeElementRect(instance, (rect) => {
        cb(rect.height > 0 || rect.width > 0 ? rect : JSDOM_FALLBACK_RECT);
      }),
    measureElement: (element, entry, instance) => {
      const measured = measureElement(element, entry, instance);
      return measured > 0 ? measured : estimateSize;
    },
  });

  const virtualItems = virtualizer.getVirtualItems();

  return (
    <div
      ref={parentRef}
      role={listRole}
      data-testid={dataTestId}
      className={className}
    >
      <div
        style={{
          height: `${virtualizer.getTotalSize()}px`,
          width: "100%",
          position: "relative",
        }}
      >
        {virtualItems.map((vItem) => {
          const item = items[vItem.index];
          if (item === undefined) return null;
          return (
            <div
              key={vItem.key}
              data-index={vItem.index}
              ref={virtualizer.measureElement}
              role={itemRole}
              style={{
                position: "absolute",
                top: 0,
                left: 0,
                width: "100%",
                transform: `translateY(${vItem.start}px)`,
              }}
            >
              {renderItem(item, vItem.index)}
            </div>
          );
        })}
      </div>
    </div>
  );
}
