import assert from "node:assert/strict";
import { afterEach, test } from "vitest";
import { ApiError, api } from "../src/api/client.ts";

const originalFetch = globalThis.fetch;
const originalEventSource = globalThis.EventSource;

afterEach(() => {
  globalThis.fetch = originalFetch;
  globalThis.EventSource = originalEventSource;
});

function toRequest(input: RequestInfo | URL, init?: RequestInit): Request {
  if (input instanceof Request) {
    return init ? new Request(input, init) : input;
  }
  const raw = String(input);
  const url = raw.startsWith("http") ? raw : `http://127.0.0.1:8000${raw}`;
  return new Request(url, init);
}

test("purgeMalformedSeeds sends POST /api/catalog/seeds/purge-malformed?dry_run=true and returns full OpenAPI payload", async () => {
  let seenUrl = "";
  let seenMethod = "";

  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = toRequest(input, init);
    seenUrl = req.url;
    seenMethod = req.method;
    return new Response(
      JSON.stringify({
        purged: 0,
        scanned: 42,
        removed_seeds: 3,
        sample_names: ["[01] Bad Seed"],
      }),
      {
        status: 200,
        headers: { "Content-Type": "application/json" },
      },
    );
  }) as typeof fetch;

  const res = await api.purgeMalformedSeeds(true);
  assert.equal(seenMethod, "POST");
  assert.ok(
    seenUrl.endsWith("/api/catalog/seeds/purge-malformed?dry_run=true"),
    `unexpected url: ${seenUrl}`,
  );
  assert.deepEqual(res, {
    purged: 0,
    scanned: 42,
    removed_seeds: 3,
    sample_names: ["[01] Bad Seed"],
  });
});

test("importColabResults sends multipart FormData without hardcoded JSON/octet-stream Content-Type and maps structured ApiError", async () => {
  const captured: { body: unknown; headers: Headers | null } = {
    body: null,
    headers: null,
  };

  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    if (input instanceof Request) {
      captured.headers = input.headers;
      captured.body = await input.formData();
    } else {
      captured.headers = new Headers(init?.headers);
      captured.body = init?.body ?? null;
    }
    return new Response(
      JSON.stringify({
        job: {
          kind: "import-colab",
          params: { filename: "results.zip" },
          status: "running",
          started_at: 100,
          finished_at: null,
          stage: "Checking results",
          message: "",
          processed: 0,
          failed: 0,
          total: null,
          result: null,
          error: null,
          telemetry: null,
        },
      }),
      {
        status: 202,
        headers: { "Content-Type": "application/json" },
      },
    );
  }) as typeof fetch;

  const resultsFile = new File(["zip-bytes"], "results.zip", {
    type: "application/zip",
  });
  const uploadFile = new File(["upload-bytes"], "upload.zip", {
    type: "application/zip",
  });

  const started = await api.importColabResults(resultsFile, uploadFile);
  assert.equal(started.job.kind, "import-colab");
  assert.ok(captured.body instanceof FormData, "expected FormData body");
  const resultsPart = captured.body.get("results_file");
  const uploadPart = captured.body.get("upload_file");
  assert.ok(resultsPart instanceof File);
  assert.ok(uploadPart instanceof File);
  assert.equal(resultsPart.name, "results.zip");
  assert.equal(uploadPart.name, "upload.zip");
  const ct = captured.headers?.get("content-type") ?? "";
  assert.notEqual(ct, "application/json");
  assert.notEqual(ct, "application/octet-stream");

  // Verify structured error preserves status, code, and missingDigests
  globalThis.fetch = (async () =>
    new Response(
      JSON.stringify({
        detail: {
          message: "Manifest mismatch",
          code: "unknown_manifest_digest",
          missing_digests: ["sha256:abc"],
        },
      }),
      {
        status: 422,
        headers: { "Content-Type": "application/json" },
      },
    )) as typeof fetch;

  await assert.rejects(
    () => api.importColabResults(resultsFile),
    (err: unknown) => {
      assert.ok(err instanceof ApiError);
      assert.equal(err.status, 422);
      assert.equal(err.message, "Manifest mismatch");
      assert.equal(err.code, "unknown_manifest_digest");
      assert.deepEqual(err.missingDigests, ["sha256:abc"]);
      return true;
    },
  );
});

test("exportColabBundle and exportPlannedSetM3u8 handle binary blob and plaintext responses with strict X-Pilot-Engine", async () => {
  let seenEngineHeader = "muq";
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = toRequest(input, init);
    if (req.url.includes("/api/pilot/export")) {
      return new Response(new Uint8Array([80, 75, 3, 4]), {
        status: 200,
        headers: {
          "Content-Type": "application/zip",
          "X-Pilot-Selected-Count": "125",
          "X-Pilot-Batch-Count": "2",
          ...(seenEngineHeader ? { "X-Pilot-Engine": seenEngineHeader } : {}),
        },
      });
    }
    return new Response("#EXTM3U\n#EXTINF:300,Artist - Track\n/music/track.m4a\n", {
      status: 200,
      headers: { "Content-Type": "audio/x-mpegurl" },
    });
  }) as typeof fetch;

  const exported = await api.exportColabBundle({ total_limit: 500, batch_size: 250 });
  assert.equal(exported.selectedCount, 125);
  assert.equal(exported.batchCount, 2);
  assert.equal(exported.engine, "muq");
  assert.equal(exported.filename, "digdeeper_colab_upload.zip");
  assert.equal(exported.blob.size, 4);

  seenEngineHeader = "all";
  assert.equal((await api.exportColabBundle({ engine: "all" })).engine, "all");

  seenEngineHeader = "clap";
  await assert.rejects(
    () => api.exportColabBundle(),
    (err: unknown) => err instanceof ApiError && /Unexpected X-Pilot-Engine/i.test(err.message),
  );

  seenEngineHeader = "";
  await assert.rejects(
    () => api.exportColabBundle(),
    (err: unknown) => err instanceof ApiError && /Unexpected X-Pilot-Engine/i.test(err.message),
  );

  const m3u8 = await api.exportPlannedSetM3u8(7);
  assert.ok(m3u8.startsWith("#EXTM3U\n"));
});

test("api.styles and api.resetEmbeddings send expected query parameters", async () => {
  const calls: Array<{ method: string; url: string; body: string }> = [];
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = toRequest(input, init);
    const body = req.method === "POST" ? await req.clone().text() : "";
    calls.push({ method: req.method, url: req.url, body });
    if (req.url.includes("/api/catalog/styles")) {
      return new Response(
        JSON.stringify({ styles: [{ style: "Techno", track_count: 10 }] }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    return new Response(JSON.stringify({ deleted_tracks: 0 }), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
  }) as typeof fetch;

  const stylesRes = await api.styles(50);
  assert.equal(stylesRes.styles[0]?.style, "Techno");
  await api.resetEmbeddings(true, "muq");

  assert.ok(calls[0].url.includes("/api/catalog/styles?limit=50"));
  assert.equal(calls[1].method, "POST");
  assert.ok(calls[1].url.includes("/api/reset-embeddings?engine=muq"));
  assert.deepEqual(JSON.parse(calls[1].body), { confirm: true });
});

test("Wave 2C previewArtist, discoverRelatedArtists, previewIndexQueue, and tasteRanking params match OpenAPI routes", async () => {
  const calls: Array<{ method: string; url: string }> = [];

  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = toRequest(input, init);
    calls.push({ method: req.method, url: req.url });
    if (req.url.includes("/api/catalog/preview-artist")) {
      return new Response(
        JSON.stringify({
          artist: "Solomun",
          tracks: [],
          accepted_count: 0,
          review_count: 0,
          rejected_count: 0,
          related_artists: [],
          existing_track_count: 0,
          is_liked: false,
          seed_status: null,
          artwork_url: null,
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (req.url.includes("/api/catalog/liked-artists/discover-related")) {
      return new Response(
        JSON.stringify({
          source_mode: "both",
          saved_as_seeds: false,
          total: 0,
          items: [],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (req.url.includes("/api/catalog/index-preview")) {
      return new Response(
        JSON.stringify({
          total_tracks: 12,
          total_artists: 2,
          artists: [],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    return new Response(
      JSON.stringify({
        matches: [],
        total: 0,
        mode: "both",
      }),
      { status: 200, headers: { "Content-Type": "application/json" } },
    );
  }) as typeof fetch;

  await api.previewArtist({ artist: "Solomun", electronic_only: true });
  await api.discoverRelatedArtists({
    source_mode: "liked",
    save_as_pending_seeds: false,
  });
  await api.previewIndexQueue({
    artists: ["Solomun"],
    liked_only: true,
  });
  await api.tasteRanking({
    mode: "both",
    exclude_liked_artists: true,
    diversity: 0.35,
  });

  assert.equal(calls.length, 4);
  assert.ok(calls[0].url.includes("/api/catalog/preview-artist?"));
  assert.ok(calls[0].url.includes("artist=Solomun"));
  assert.ok(calls[1].url.endsWith("/api/catalog/liked-artists/discover-related"));
  assert.ok(calls[2].url.endsWith("/api/catalog/index-preview"));
  assert.ok(calls[3].url.includes("exclude_liked_artists=true"));
  assert.ok(calls[3].url.includes("diversity=0.35"));
});

test("streamJobs passes closed boolean to onError callback", () => {
  class FakeEventSource {
    static readonly CONNECTING = 0;
    static readonly OPEN = 1;
    static readonly CLOSED = 2;
    readyState = FakeEventSource.OPEN;
    onmessage: ((event: MessageEvent<string>) => void) | null = null;
    onerror: (() => void) | null = null;
    static latest: FakeEventSource | null = null;
    constructor(public readonly url: string) {
      FakeEventSource.latest = this;
    }
    close() {
      this.readyState = FakeEventSource.CLOSED;
    }
  }

  globalThis.EventSource = FakeEventSource as unknown as typeof EventSource;
  const seenClosed: Array<boolean | undefined> = [];
  const stop = api.streamJobs(
    () => {},
    (closed?: boolean) => seenClosed.push(closed),
  );

  FakeEventSource.latest!.readyState = FakeEventSource.CONNECTING;
  FakeEventSource.latest!.onerror?.();

  FakeEventSource.latest!.readyState = FakeEventSource.CLOSED;
  FakeEventSource.latest!.onerror?.();

  stop();
  assert.deepEqual(seenClosed, [false, true]);
});
