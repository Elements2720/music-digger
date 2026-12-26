import { create } from "zustand";
import { createJSONStorage, persist } from "zustand/middleware";
import type { Track } from "../types/apiTypes";
import { isTrackHeard, useLikesStore } from "./likesStore";
import { skipUnchangedWrites, swallowStorageErrors } from "./persistGuard";
import { useSettingsStore } from "./settingsStore";

type RepeatMode = "off" | "one" | "all";

interface PlayerState {
  audio: HTMLAudioElement | null;
  current: Track | null;
  queue: Track[];
  playing: boolean;
  currentTime: number;
  duration: number;
  muted: boolean;
  volume: number;
  repeat: RepeatMode;
  playbackError: string | null;

  attach: (audio: HTMLAudioElement) => void;
  play: (track: Track, queue?: Track[]) => void;
  toggle: () => void;
  stop: () => void;
  removeTrack: (id: string) => void;
  removeByArtist: (artistName: string) => void;
  clearError: () => void;
  seek: (seconds: number) => void;
  nudge: (seconds: number) => void;
  next: () => void;
  previous: () => void;
  setVolume: (v: number) => void;
  toggleMute: () => void;
  cycleRepeat: () => void;
  _onTimeUpdate: (t: number, d: number) => void;
  _onEnded: () => void;
  _onAudioError: (message?: string) => void;
}

let playbackGen = 0;
let pendingIntroSkipGen: number | null = null;
let boundAudio: HTMLAudioElement | null = null;
let boundLoadedMetadata: (() => void) | null = null;

function previewSrc(track: Track): string | null {
  if (track.local_path) return `/api/catalog/tracks/${encodeURIComponent(track.id)}/audio`;
  return track.preview_url ?? null;
}

function playbackErrorMessage(err: unknown): string | null {
  if (
    (err instanceof DOMException && err.name === "AbortError") ||
    (err instanceof Error && err.name === "AbortError")
  ) {
    return null;
  }
  if (err instanceof Error && err.message) return err.message;
  return "Playback could not start — click play or check preview URL";
}

function computeIntroTarget(clipDuration: number, introJumpPercent: number): number {
  const rawJump = (clipDuration * introJumpPercent) / 100;
  const maxSeek = Math.max(0, clipDuration - 0.5);
  return Math.min(Math.max(0, rawJump), maxSeek);
}

export const usePlayerStore = create<PlayerState>()(
  persist(
    (set, get) => {
      const ensureMetadataListener = (audio: HTMLAudioElement) => {
        if (boundAudio === audio && boundLoadedMetadata !== null) return;
        if (boundAudio && boundLoadedMetadata) {
          boundAudio.removeEventListener("loadedmetadata", boundLoadedMetadata);
        }
        const handler = () => {
          const clipDuration = audio.duration;
          const validDuration = Number.isFinite(clipDuration) && clipDuration > 0;
          if (pendingIntroSkipGen !== null && pendingIntroSkipGen === playbackGen) {
            pendingIntroSkipGen = null;
            const settings = useSettingsStore.getState();
            if (settings.autoSkipIntro && validDuration) {
              const target = computeIntroTarget(clipDuration, settings.introJumpPercent);
              audio.currentTime = target;
              set({ currentTime: target, duration: clipDuration });
              return;
            }
          }
          if (validDuration) {
            set({ duration: clipDuration });
          }
        };
        boundAudio = audio;
        boundLoadedMetadata = handler;
        audio.addEventListener("loadedmetadata", handler);
      };

      return {
        audio: null,
        current: null,
        queue: [],
        playing: false,
        currentTime: 0,
        duration: 0,
        muted: false,
        volume: 0.9,
        repeat: "off" as RepeatMode,
        playbackError: null,

        attach: (audio) => {
          const { current, volume, muted } = get();
          ensureMetadataListener(audio);
          audio.muted = muted;
          audio.volume = muted ? 0 : volume;
          if (current) {
            const src = previewSrc(current);
            if (src && audio.src !== new URL(src, window.location.origin).href) {
              audio.src = src;
            }
          }
          set({ audio });
        },

        play: (track, queue) => {
          const gen = ++playbackGen;
          const { audio, current, muted, volume } = get();
          const src = previewSrc(track);
          if (!src) {
            pendingIntroSkipGen = null;
            set({
              current: track,
              playing: false,
              playbackError: `No preview or local file available for "${track.title}"`,
            });
            return;
          }
          if (!audio) {
            pendingIntroSkipGen = null;
            set({
              current: track,
              playing: false,
              playbackError: null,
              queue: queue ?? (current ? get().queue : []),
              ...(current?.id !== track.id ? { currentTime: 0 } : {}),
            });
            return;
          }

          ensureMetadataListener(audio);
          audio.muted = muted;
          audio.volume = muted ? 0 : volume;

          const changed = current?.id !== track.id;
          let initialTime = get().currentTime;
          let initialDuration = get().duration;

          if (changed) {
            audio.src = src;
            audio.currentTime = 0;
            initialTime = 0;
            initialDuration = track.duration_seconds ?? 0;

            const settings = useSettingsStore.getState();
            if (settings.autoSkipIntro) {
              const clipDuration = audio.duration;
              if (
                audio.readyState >= 1 &&
                Number.isFinite(clipDuration) &&
                clipDuration > 0
              ) {
                pendingIntroSkipGen = null;
                const target = computeIntroTarget(clipDuration, settings.introJumpPercent);
                audio.currentTime = target;
                initialTime = target;
                initialDuration = clipDuration;
              } else {
                pendingIntroSkipGen = gen;
              }
            } else {
              pendingIntroSkipGen = null;
            }
          }

          set({
            current: track,
            playing: true,
            playbackError: null,
            queue: queue ?? (current ? get().queue : []),
            ...(changed ? { currentTime: initialTime, duration: initialDuration } : {}),
          });

          void audio.play().catch((err) => {
            if (gen !== playbackGen) return;
            const msg = playbackErrorMessage(err);
            set({ playing: false, ...(msg ? { playbackError: msg } : {}) });
          });
        },

        toggle: () => {
          const { audio, current } = get();
          if (!audio || !current) return;
          const gen = ++playbackGen;
          if (!audio.paused) {
            audio.pause();
            set({ playing: false });
            return;
          }
          if (audio.ended) audio.currentTime = 0;
          set({ playing: true, playbackError: null });
          void audio.play().catch((err) => {
            if (gen !== playbackGen) return;
            const msg = playbackErrorMessage(err);
            set({ playing: false, ...(msg ? { playbackError: msg } : {}) });
          });
        },

        stop: () => {
          ++playbackGen;
          pendingIntroSkipGen = null;
          const { audio } = get();
          set({
            current: null,
            playing: false,
            currentTime: 0,
            duration: 0,
            playbackError: null,
          });
          if (!audio) return;
          audio.pause();
          audio.removeAttribute("src");
          audio.load();
        },

        removeTrack: (id) => {
          const { current, queue } = get();
          if (current?.id === id) get().stop();
          const nextQueue = queue.filter((t) => t.id !== id);
          if (nextQueue.length !== queue.length) set({ queue: nextQueue });
        },

        removeByArtist: (artistName) => {
          const key = artistName.trim().toLowerCase();
          if (!key) return;
          const { current, queue } = get();
          if (current && current.artist.trim().toLowerCase() === key) get().stop();
          const nextQueue = queue.filter(
            (t) => t.artist.trim().toLowerCase() !== key,
          );
          if (nextQueue.length !== queue.length) set({ queue: nextQueue });
        },

        clearError: () => set({ playbackError: null }),

        seek: (seconds) => {
          const { audio, duration } = get();
          const maxSec = duration > 0 ? duration : Infinity;
          const clamped = Math.min(Math.max(0, seconds), maxSec);
          if (audio) audio.currentTime = clamped;
          set({ currentTime: clamped });
        },

        nudge: (seconds) => {
          const { audio, currentTime, duration } = get();
          const target = Math.min(
            Math.max(0, currentTime + seconds),
            duration > 0 ? duration : Infinity,
          );
          if (audio) audio.currentTime = target;
          set({ currentTime: target });
        },

        next: () => {
          const { current, queue, repeat } = get();
          if (!current || queue.length === 0) return;
          const idx = queue.findIndex((t) => t.id === current.id);
          const nextTrack = queue[idx + 1];
          if (nextTrack) get().play(nextTrack, queue);
          else if (repeat === "all") get().play(queue[0], queue);
          else set({ playing: false });
        },

        previous: () => {
          const { current, queue, currentTime } = get();
          if (!current || queue.length === 0) return;
          if (currentTime > 3) {
            get().seek(0);
            return;
          }
          const idx = queue.findIndex((t) => t.id === current.id);
          const prev = queue[idx - 1];
          if (prev) get().play(prev, queue);
          else get().seek(0);
        },

        setVolume: (v) => {
          const { audio } = get();
          const clamped = Math.min(1, Math.max(0, v));
          const nextMuted = clamped === 0;
          if (audio) {
            audio.muted = nextMuted;
            audio.volume = clamped;
          }
          set({ volume: clamped, muted: nextMuted });
        },

        toggleMute: () => {
          const { audio, muted, volume } = get();
          const nextMuted = !muted;
          const restoredVolume = !nextMuted && volume === 0 ? 0.9 : volume;
          if (audio) {
            audio.muted = nextMuted;
            audio.volume = nextMuted ? 0 : restoredVolume;
          }
          set({ muted: nextMuted, volume: restoredVolume });
        },

        cycleRepeat: () =>
          set((s) => ({
            repeat: s.repeat === "off" ? "all" : s.repeat === "all" ? "one" : "off",
          })),

        _onTimeUpdate: (t, d) => {
          set({ currentTime: t, ...(Number.isFinite(d) && d > 0 ? { duration: d } : {}) });
          const settings = useSettingsStore.getState();
          const { current } = get();
          if (!settings.autoMarkHeard || !current) return;
          if (t < settings.heardThresholdSec) return;
          const likes = useLikesStore.getState();
          if (!isTrackHeard(current, likes.overrides) && !likes.pendingIds.has(current.id)) {
            void likes.toggleHeard(current.id, true);
          }
        },

        _onEnded: () => {
          const { repeat } = get();
          if (repeat === "one") {
            get().seek(0);
            const { audio, current } = get();
            if (audio && current) {
              const gen = ++playbackGen;
              void audio.play().catch((err) => {
                if (gen !== playbackGen) return;
                const msg = playbackErrorMessage(err);
                set({ playing: false, ...(msg ? { playbackError: msg } : {}) });
              });
            }
            return;
          }
          if (!useSettingsStore.getState().autoplayNext) {
            set({ playing: false, currentTime: 0 });
            return;
          }
          get().next();
        },

        _onAudioError: (message) => {
          const { current, audio } = get();
          if (!current) return;
          if (audio && !audio.getAttribute("src") && !audio.src) return;
          set({
            playing: false,
            playbackError:
              message || "Audio stream failed to load — preview may have expired",
          });
        },
      };
    },
    {
      name: "player",
      storage: swallowStorageErrors(
        skipUnchangedWrites(createJSONStorage(() => localStorage)),
      ),
      partialize: (state) => ({
        current: state.current,
        queue: state.queue,
        volume: state.volume,
        muted: state.muted,
        repeat: state.repeat,
      }),
    },
  ),
);
