import assert from "node:assert/strict";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, test } from "vitest";
import { PlayerDock } from "../src/components/PlayerDock.tsx";
import { Artwork } from "../src/components/ui.tsx";
import { setActiveQueryClient } from "../src/lib/queryClient.ts";
import { usePlayerStore } from "../src/stores/playerStore.ts";
import { useSettingsStore } from "../src/stores/settingsStore.ts";
import type { Track } from "../src/types/apiTypes.ts";

function makeTrack(id: string, overrides: Partial<Track> = {}): Track {
  return {
    id,
    title: `Track ${id}`,
    artist: `Artist ${id}`,
    album: null,
    genre: "Melodic Techno",
    duration_seconds: 420,
    bpm: 126,
    key: "8A",
    release_year: 2024,
    preview_url: `https://example.com/${id}.m4a`,
    artwork_url: null,
    store_url: null,
    source: "itunes",
    local_path: null,
    has_local_file: false,
    is_heard: false,
    is_liked: false,
    is_embedded: false,
    embed_source: null,
    maest_embedded: false,
    muq_mulan_embedded: false,
    muq_large_embedded: false,
    muq_embed_source: null,
    style_tags: [],
    ...overrides,
  };
}

function createFakeAudio(): HTMLAudioElement & {
  playCalls: number;
  setDuration: (d: number) => void;
} {
  const audio = document.createElement("audio") as HTMLAudioElement & {
    playCalls: number;
    setDuration: (d: number) => void;
  };
  let fakeDuration = Number.NaN;
  audio.playCalls = 0;
  Object.defineProperty(audio, "duration", {
    configurable: true,
    get: () => fakeDuration,
  });
  audio.setDuration = (d: number) => {
    fakeDuration = d;
  };
  audio.pause = () => {};
  audio.load = () => {};
  audio.play = () => {
    audio.playCalls += 1;
    return Promise.resolve();
  };
  return audio;
}

beforeEach(() => {
  localStorage.clear();
  useSettingsStore.getState().resetToDefaults();
  usePlayerStore.setState({
    audio: null,
    current: null,
    queue: [],
    playing: false,
    currentTime: 0,
    duration: 0,
    muted: false,
    volume: 0.8,
    repeat: "off",
    playbackError: null,
  });
});

afterEach(() => {
  cleanup();
});

test("playerStore syncs mute and volume across attach(), toggleMute(), and setVolume()", () => {
  usePlayerStore.setState({ volume: 0.75, muted: true, current: null });
  const audio = createFakeAudio();

  // Bug 1a: attach() when current === null must still sync persisted volume & muted
  usePlayerStore.getState().attach(audio);
  assert.equal(audio.muted, true);

  // Unmute restores volume
  usePlayerStore.getState().toggleMute();
  assert.equal(usePlayerStore.getState().muted, false);
  assert.equal(audio.muted, false);
  assert.equal(audio.volume, 0.75);

  // Mute again, then adjust volume via slider -> must clear audio.muted on the <audio> element!
  usePlayerStore.getState().toggleMute();
  assert.equal(audio.muted, true);

  usePlayerStore.getState().setVolume(0.55);
  assert.equal(usePlayerStore.getState().muted, false);
  assert.equal(usePlayerStore.getState().volume, 0.55);
  assert.equal(
    audio.muted,
    false,
    "adjusting volume while muted must clear audio.muted on HTMLAudioElement",
  );
  assert.equal(audio.volume, 0.55);
});

test("playerStore stop() suppresses spurious empty-src audio error events", () => {
  const audio = createFakeAudio();
  const track = makeTrack("t-stop");
  usePlayerStore.getState().attach(audio);
  usePlayerStore.getState().play(track);

  usePlayerStore.getState().stop();
  assert.equal(usePlayerStore.getState().current, null);
  assert.equal(audio.getAttribute("src"), null);

  // Simulate browser firing asynchronous media error after removeAttribute('src') + load()
  usePlayerStore.getState()._onAudioError("Audio failed to load — preview expired or missing");
  assert.equal(
    usePlayerStore.getState().playbackError,
    null,
    "empty-src error event after stop() must not surface a false playbackError",
  );
});

test("playerStore defers autoSkipIntro until loadedmetadata and clamps to actual 30s preview clip duration", () => {
  useSettingsStore.getState().update({ autoSkipIntro: true, introJumpPercent: 15 });
  const audio = createFakeAudio();
  // Full track metadata says 420s, but remote preview clip is 30s
  const track = makeTrack("t-intro", { duration_seconds: 420 });

  usePlayerStore.getState().attach(audio);
  usePlayerStore.getState().play(track);

  assert.equal(
    audio.currentTime,
    0,
    "play() must not synchronously jump using 420s catalog duration before metadata loads",
  );

  // Browser loads 30s preview metadata
  audio.setDuration(30);
  audio.dispatchEvent(new Event("loadedmetadata"));

  assert.equal(
    audio.currentTime,
    4.5,
    "loadedmetadata should jump 15% into the 30s clip (4.5s), not 63s past clip end",
  );
  assert.equal(usePlayerStore.getState().duration, 30);
});

test("playerStore generation token ignores stale play() AbortError rejection from superseded track", async () => {
  const audio = createFakeAudio();
  let rejectFirstPlay!: (reason?: unknown) => void;
  let callIndex = 0;
  audio.play = () => {
    callIndex += 1;
    if (callIndex === 1) {
      return new Promise<void>((_, reject) => {
        rejectFirstPlay = reject;
      });
    }
    return Promise.resolve();
  };

  const trackA = makeTrack("track-a");
  const trackB = makeTrack("track-b");

  usePlayerStore.getState().attach(audio);
  usePlayerStore.getState().play(trackA);
  usePlayerStore.getState().play(trackB);

  // First play() rejects asynchronously after second track already took over
  const abortErr = new DOMException(
    "The play() request was interrupted by a new load request.",
    "AbortError",
  );
  rejectFirstPlay(abortErr);
  await Promise.resolve();
  await Promise.resolve();

  assert.equal(usePlayerStore.getState().current?.id, "track-b");
  assert.equal(
    usePlayerStore.getState().playing,
    true,
    "stale play() rejection from trackA must not flip trackB playing state to false",
  );
  assert.equal(usePlayerStore.getState().playbackError, null);
});

test("PlayerDock renders Radix Slider controls for Seek and Volume and Artwork falls back on img error", () => {
  const track = makeTrack("dock-1", {
    artwork_url: "https://broken.example.com/cover.jpg",
  });
  usePlayerStore.setState({
    current: track,
    playing: true,
    currentTime: 10,
    duration: 30,
    volume: 0.7,
    muted: false,
  });

  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  setActiveQueryClient(qc);

  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <PlayerDock />
        <Artwork track={track} size={40} />
      </MemoryRouter>
    </QueryClientProvider>,
  );

  const seekSlider = screen.getByRole("slider", { name: "Seek" });
  const volumeSlider = screen.getByRole("slider", { name: "Volume" });

  // Radix Slider.Thumb sets data-radix-collection-item
  assert.equal(
    seekSlider.hasAttribute("data-radix-collection-item"),
    true,
    "Seek scrubber should be a Radix Slider thumb",
  );
  assert.equal(
    volumeSlider.hasAttribute("data-radix-collection-item"),
    true,
    "Volume scrubber should be a Radix Slider thumb",
  );

  seekSlider.focus();
  fireEvent.keyDown(seekSlider, { key: "ArrowRight" });
  assert.ok(
    usePlayerStore.getState().currentTime > 10,
    "ArrowRight on Radix Seek Slider thumb should seek forward",
  );

  // Artwork onError fallback renders initials instead of broken <img>
  const imgs = document.querySelectorAll('img[src="https://broken.example.com/cover.jpg"]');
  assert.ok(imgs.length >= 1);
  for (const img of imgs) {
    fireEvent.error(img);
  }
  assert.equal(
    document.querySelectorAll('img[src="https://broken.example.com/cover.jpg"]').length,
    0,
    "broken artwork img should unmount and fall back to initials tile on error",
  );
});
