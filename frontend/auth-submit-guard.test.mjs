import assert from "node:assert/strict";
import test from "node:test";

import { createSingleFlightGuard } from "./lib/auth/submit-guard.ts";

test("single-flight guard blocks synchronous duplicate starts until release", () => {
  const guard = createSingleFlightGuard();

  assert.equal(guard.tryStart(), true);
  assert.equal(guard.tryStart(), false);
  assert.equal(guard.tryStart(), false);

  guard.release();

  assert.equal(guard.tryStart(), true);
  guard.release();
});

test("release in finally permits a retry after a failed request", async () => {
  const guard = createSingleFlightGuard();

  async function submitOnce() {
    if (!guard.tryStart()) return "blocked";
    try {
      throw new Error("network failure");
    } finally {
      guard.release();
    }
  }

  await assert.rejects(submitOnce(), /network failure/u);
  assert.equal(guard.tryStart(), true);
  guard.release();
});

test("release in finally permits a second successful submission", async () => {
  const guard = createSingleFlightGuard();

  async function submit() {
    if (!guard.tryStart()) return "blocked";
    try {
      return "submitted";
    } finally {
      guard.release();
    }
  }

  assert.equal(await submit(), "submitted");
  assert.equal(await submit(), "submitted");
});
