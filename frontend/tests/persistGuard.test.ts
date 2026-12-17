import assert from "node:assert/strict";
import { test } from "vitest";
import { skipUnchangedWrites, swallowStorageErrors } from "../src/stores/persistGuard.ts";

type Stored = { state: Record<string, unknown>; version?: number };

function fakeStorage() {
  const writes: { name: string; value: Stored }[] = [];
  const removed: string[] = [];
  const reads: string[] = [];
  let failNextWrite = false;
  const base = {
    getItem(name: string): Stored | null {
      reads.push(name);
      return { state: { from: "base" }, version: 7 };
    },
    setItem(name: string, value: Stored): string {
      if (failNextWrite) {
        failNextWrite = false;
        throw new Error("quota exceeded");
      }
      writes.push({ name, value });
      return "written";
    },
    removeItem(name: string): string {
      removed.push(name);
      return "removed";
    },
  };
  return {
    base,
    writes,
    removed,
    reads,
    failOnce: () => {
      failNextWrite = true;
    },
  };
}

// What zustand's persist does after every `set`: a fresh wrapper around a
// fresh `partialize` result whose fields keep their references until changed.
function persisted(fields: Record<string, unknown>, version = 0): Stored {
  return { state: { ...fields }, version };
}

test("forwards the first write and skips writes with identical fields", () => {
  const fake = fakeStorage();
  const guarded = skipUnchangedWrites(fake.base)!;
  const queue = [{ id: "a" }, { id: "b" }];
  const fields = { current: queue[0], queue, volume: 0.8, muted: false, repeat: "off" };

  assert.equal(guarded.setItem("player", persisted(fields)), "written");
  assert.equal(guarded.setItem("player", persisted(fields)), undefined);
  assert.equal(guarded.setItem("player", persisted(fields)), undefined);

  assert.equal(fake.writes.length, 1);
  assert.deepEqual(fake.writes[0].value, persisted(fields));
});

test("forwards whenever a persisted field, the key set or the version changes", () => {
  const fake = fakeStorage();
  const guarded = skipUnchangedWrites(fake.base)!;
  const queue = [{ id: "a" }];
  const fields = { current: queue[0], queue, volume: 0.8, nan: Number.NaN };
  guarded.setItem("player", persisted(fields));

  const changes: Stored[] = [
    persisted({ ...fields, queue: [...queue] }), // equal content, new reference
    persisted({ ...fields, queue: [...queue], volume: 0.5 }), // new primitive
    persisted({ ...fields, queue: [...queue], volume: 0.5, extra: 1 }), // key added
    persisted({ current: queue[0], volume: 0.5, extra: 1 }), // key removed
    persisted({ current: queue[0], volume: 0.5, extra: 1 }, 2), // version only
    persisted({ current: null, volume: 0.5, extra: 1 }, 2), // field cleared
  ];
  for (const [index, change] of changes.entries()) {
    guarded.setItem("player", change);
    assert.equal(fake.writes.length, index + 2, `change ${index} must be written`);
    guarded.setItem("player", { state: { ...change.state }, version: change.version });
    assert.equal(fake.writes.length, index + 2, `repeat of change ${index} is skipped`);
  }
});

test("a key that swaps for another key with the same count is written", () => {
  const fake = fakeStorage();
  const guarded = skipUnchangedWrites(fake.base)!;

  guarded.setItem("player", persisted({ a: undefined, b: 1 }));
  guarded.setItem("player", persisted({ c: undefined, b: 1 }));

  assert.equal(fake.writes.length, 2);
});

test("tracks every storage key independently", () => {
  const fake = fakeStorage();
  const guarded = skipUnchangedWrites(fake.base)!;
  const fields = { volume: 1 };

  guarded.setItem("player", persisted(fields));
  guarded.setItem("crate", persisted(fields));
  guarded.setItem("player", persisted(fields));
  guarded.setItem("crate", persisted(fields));

  assert.deepEqual(fake.writes.map((write) => write.name), ["player", "crate"]);
});

test("removeItem is forwarded and the next identical write goes through", () => {
  const fake = fakeStorage();
  const guarded = skipUnchangedWrites(fake.base)!;
  const fields = { volume: 1 };
  guarded.setItem("player", persisted(fields));

  assert.equal(guarded.removeItem("player"), "removed");
  guarded.setItem("player", persisted(fields));

  assert.deepEqual(fake.removed, ["player"]);
  assert.equal(fake.writes.length, 2);
});

test("a write that throws is retried by the next identical write", () => {
  const fake = fakeStorage();
  const guarded = skipUnchangedWrites(fake.base)!;
  const fields = { volume: 1 };

  fake.failOnce();
  assert.throws(() => guarded.setItem("player", persisted(fields)), /quota exceeded/);
  assert.equal(fake.writes.length, 0);
  guarded.setItem("player", persisted(fields));
  assert.equal(fake.writes.length, 1);

  // A failed change must not be remembered as written either.
  fake.failOnce();
  assert.throws(() => guarded.setItem("player", persisted({ volume: 2 })));
  guarded.setItem("player", persisted({ volume: 2 }));
  assert.equal(fake.writes.length, 2);
  assert.deepEqual(fake.writes[1].value.state, { volume: 2 });
});

test("later mutation of a written state object cannot hide a change", () => {
  const fake = fakeStorage();
  const guarded = skipUnchangedWrites(fake.base)!;
  const first = persisted({ volume: 1 });
  guarded.setItem("player", first);

  first.state.volume = 2;
  guarded.setItem("player", persisted({ volume: 2 }));

  assert.equal(fake.writes.length, 2);
});

test("values without a state object are always forwarded", () => {
  const fake = fakeStorage();
  const guarded = skipUnchangedWrites(fake.base)!;
  const odd = "raw" as unknown as Stored;

  guarded.setItem("player", odd);
  guarded.setItem("player", odd);
  guarded.setItem("player", { state: null } as unknown as Stored);
  guarded.setItem("player", { state: null } as unknown as Stored);

  assert.equal(fake.writes.length, 4);
});

test("getItem is forwarded untouched", () => {
  const fake = fakeStorage();
  const guarded = skipUnchangedWrites(fake.base)!;

  assert.deepEqual(guarded.getItem("player"), { state: { from: "base" }, version: 7 });
  assert.deepEqual(fake.reads, ["player"]);
});

test("an unavailable storage stays unavailable", () => {
  assert.equal(skipUnchangedWrites(undefined), undefined);
  assert.equal(swallowStorageErrors(undefined), undefined);
});

test("swallowStorageErrors(skipUnchangedWrites(base)) catches quota errors and retries once storage recovers", () => {
  const fake = fakeStorage();
  const guarded = swallowStorageErrors(skipUnchangedWrites(fake.base))!;
  const fields = { volume: 0.75 };

  fake.failOnce();
  assert.doesNotThrow(() => guarded.setItem("settings", persisted(fields)));
  assert.equal(fake.writes.length, 0);

  // Next identical write must still go through because skipUnchangedWrites did not cache the failed write.
  assert.equal(guarded.setItem("settings", persisted(fields)), "written");
  assert.equal(fake.writes.length, 1);
  assert.equal(guarded.setItem("settings", persisted(fields)), undefined);
  assert.equal(fake.writes.length, 1);
});

test("swallowStorageErrors self-heals corrupt getItem throws by removing the broken entry and returning null", () => {
  const removed: string[] = [];
  const brokenBase = {
    getItem(_name: string): Stored | null {
      throw new SyntaxError("Unexpected token in JSON");
    },
    setItem(_name: string, _value: Stored): void {
      throw new Error("QuotaExceededError");
    },
    removeItem(name: string): void {
      removed.push(name);
    },
  };
  const guarded = swallowStorageErrors(skipUnchangedWrites(brokenBase))!;
  assert.equal(guarded.getItem("digdeeper.settings.v1"), null);
  assert.deepEqual(removed, ["digdeeper.settings.v1"]);
});
