/**
 * Storage wrapper for zustand `persist` that drops writes which would store
 * the value already stored.
 *
 * `persist` calls `storage.setItem` after every `set`, including ones that
 * touch no persisted field (the player's `currentTime` ticks several times a
 * second). Each call re-serializes the whole persisted state.
 *
 * Fields are compared by identity (`Object.is`), so this is only safe for
 * stores that replace persisted values instead of mutating them in place.
 *
 * Kept import-free so the node test runner can load it without a bundler.
 */

/** Structural mirror of zustand's `StorageValue`. */
type PersistedValue = { state: Record<string, unknown>; version?: number };

/** Structural mirror of zustand's `PersistStorage`, for any persisted state. */
type WritableStorage = {
  getItem: (name: string) => unknown;
  // `any` so a storage typed for one specific state shape satisfies this bound.
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  setItem: (name: string, value: any) => unknown;
  removeItem: (name: string) => unknown;
};

function isPersistedValue(value: unknown): value is PersistedValue {
  if (typeof value !== "object" || value === null) return false;
  const state = (value as { state?: unknown }).state;
  return typeof state === "object" && state !== null;
}

function sameFields(previous: PersistedValue, next: PersistedValue): boolean {
  if (!Object.is(previous.version, next.version)) return false;
  const nextKeys = Object.keys(next.state);
  if (nextKeys.length !== Object.keys(previous.state).length) return false;
  return nextKeys.every(
    (key) =>
      Object.hasOwn(previous.state, key) &&
      Object.is(previous.state[key], next.state[key]),
  );
}

export function skipUnchangedWrites<T extends WritableStorage>(
  storage: T | undefined,
): T | undefined;
export function skipUnchangedWrites(
  storage: WritableStorage | undefined,
): WritableStorage | undefined {
  // zustand's createJSONStorage returns undefined when storage is unavailable.
  if (storage === undefined) return undefined;
  const lastWritten = new Map<string, PersistedValue>();
  return {
    getItem: (name: string) => storage.getItem(name),
    setItem: (name: string, value: unknown) => {
      if (!isPersistedValue(value)) {
        lastWritten.delete(name);
        return storage.setItem(name, value);
      }
      const previous = lastWritten.get(name);
      if (previous !== undefined && sameFields(previous, value)) return undefined;
      // Remember only after the write succeeds, so a failed write is retried.
      const result = storage.setItem(name, value);
      lastWritten.set(name, { state: { ...value.state }, version: value.version });
      return result;
    },
    removeItem: (name: string) => {
      lastWritten.delete(name);
      return storage.removeItem(name);
    },
  };
}

export function swallowStorageErrors<T extends WritableStorage>(
  storage: T | undefined,
): T | undefined;
export function swallowStorageErrors(
  storage: WritableStorage | undefined,
): WritableStorage | undefined {
  if (storage === undefined) return undefined;
  return {
    getItem: (name: string) => {
      try {
        const val = storage.getItem(name);
        if (val && typeof (val as PromiseLike<unknown>).then === "function") {
          return (val as Promise<unknown>).catch(() => {
            try {
              storage.removeItem(name);
            } catch {
              /* ignore storage removal failures */
            }
            return null;
          });
        }
        return val;
      } catch {
        try {
          storage.removeItem(name);
        } catch {
          /* ignore storage removal failures */
        }
        return null;
      }
    },
    setItem: (name: string, value: unknown) => {
      try {
        const val = storage.setItem(name, value);
        if (val && typeof (val as PromiseLike<unknown>).then === "function") {
          return (val as Promise<unknown>).catch(() => undefined);
        }
        return val;
      } catch {
        return undefined;
      }
    },
    removeItem: (name: string) => {
      try {
        const val = storage.removeItem(name);
        if (val && typeof (val as PromiseLike<unknown>).then === "function") {
          return (val as Promise<unknown>).catch(() => undefined);
        }
        return val;
      } catch {
        return undefined;
      }
    },
  };
}
