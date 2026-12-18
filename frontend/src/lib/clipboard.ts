import type { CopyTrackFormat } from "../stores/settingsStore";
import type { Track } from "../types/apiTypes";

export function formatTrackCopyLine(
  track: Pick<Track, "title" | "artist">,
  format: CopyTrackFormat,
): string {
  switch (format) {
    case "title":
      return track.title;
    case "artist":
      return track.artist;
    case "artist-title":
      return `${track.artist} - ${track.title}`;
  }
}

export function formatTrackCopyText(
  tracks: readonly Pick<Track, "title" | "artist">[],
  format: CopyTrackFormat,
): string {
  return tracks.map((track) => formatTrackCopyLine(track, format)).join("\n");
}

function resolveCopyHost(): Element | null {
  if (typeof document === "undefined") return null;
  const activeEl =
    document.activeElement instanceof Element ? document.activeElement : null;
  return (
    activeEl?.closest('[role="menu"]') ??
    activeEl?.closest('[role="dialog"]') ??
    document.querySelector('[role="menu"]') ??
    document.querySelector('[role="dialog"]') ??
    document.body
  );
}

/**
 * Copy plain text using the Clipboard API when available, falling back to an
 * offscreen readonly `<textarea>` inside any active `[role="menu"]` or
 * `[role="dialog"]` (or `document.body`) for plain-HTTP LAN / Tailscale sessions.
 */
export async function copyTextToClipboard(text: string): Promise<void> {
  if (
    typeof navigator !== "undefined" &&
    typeof navigator.clipboard?.writeText === "function"
  ) {
    try {
      await navigator.clipboard.writeText(text);
      return;
    } catch {
      // Fall through to execCommand fallback on insecure origins or denied permissions.
    }
  }

  if (typeof document === "undefined" || typeof document.execCommand !== "function") {
    throw new Error("Clipboard unavailable");
  }

  const host = resolveCopyHost();
  if (!host) {
    throw new Error("Clipboard unavailable");
  }

  const previousFocus =
    document.activeElement instanceof HTMLElement ? document.activeElement : null;
  const textarea = document.createElement("textarea");
  textarea.value = text;
  textarea.readOnly = true;
  textarea.setAttribute("aria-hidden", "true");
  textarea.style.position = "fixed";
  textarea.style.top = "0";
  textarea.style.left = "-9999px";
  textarea.style.opacity = "0";

  host.appendChild(textarea);
  try {
    textarea.focus({ preventScroll: true });
    textarea.select();
    textarea.setSelectionRange(0, text.length);
    let copied = false;
    try {
      copied = document.execCommand("copy");
    } catch {
      copied = false;
    }
    if (!copied) {
      throw new Error("Clipboard unavailable");
    }
  } finally {
    textarea.remove();
    if (previousFocus && previousFocus.isConnected) {
      previousFocus.focus({ preventScroll: true });
    }
  }
}
