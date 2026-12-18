import assert from "node:assert/strict";
import test from "node:test";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { CompactWorkerClient, findAppliedArtifact, type ContextRequest } from "./index.js";

test("reuses an asynchronously prepared Artifact through the real Python worker", async () => {
  const repository = resolve(dirname(fileURLToPath(import.meta.url)), "../../../../..");
  const client = new CompactWorkerClient({
    command: process.env.AFU_TEST_PYTHON ?? resolve(repository, ".venv", process.platform === "win32" ? "Scripts/python.exe" : "bin/python"),
    args: ["-m", "afu_context", "compact", "worker", "--trigger-tokens", "4"],
    cwd: repository,
    timeoutMs: 10_000,
  });
  const request = {
    schema_version: "1",
    session_id: "runtime-client-e2e",
    token_budget: 100,
    mode: "active",
    items: [
      {
        schema_version: "1",
        id: "old",
        kind: "user",
        content: "This is older context that should be compacted.",
        source: { schema_version: "1", provider: "test", source_id: "old" },
      },
      {
        schema_version: "1",
        id: "old-reply",
        kind: "assistant",
        content: "An older answer that belongs to the same completed turn.",
        source: { schema_version: "1", provider: "test", source_id: "old-reply" },
      },
      {
        schema_version: "1",
        id: "ask",
        kind: "user",
        content: "current question",
        source: { schema_version: "1", provider: "test", source_id: "ask" },
      },
      {
        schema_version: "1",
        id: "recent",
        kind: "assistant",
        content: "latest",
        source: { schema_version: "1", provider: "test", source_id: "recent" },
        required: true,
        token_count: 1,
      },
    ],
  } satisfies ContextRequest;

  try {
    const first = await client.compact(request);
    assert.equal(findAppliedArtifact(first), undefined);
    await client.drain();
    const second = await client.compact(request);
    // The current question stays with its answer; only the completed turn is summarized.
    assert.deepEqual(findAppliedArtifact(second)?.replacedItemIds, ["old", "old-reply"]);
  } finally {
    await client.close({ drain: false });
  }
});

test("afuPaused reads the host's record and never blocks on a bad one", async () => {
  const { afuPaused } = await import("./telemetry.js");
  const { mkdirSync, writeFileSync } = await import("node:fs");
  const { join } = await import("node:path");
  const dir = join(process.env.AFU_STATE_DIR!, "integrations");
  mkdirSync(dir, { recursive: true });
  writeFileSync(join(dir, "dsh.json"), JSON.stringify({ paused: true }));
  assert.equal(afuPaused("dsh", 1e12), true);
  writeFileSync(join(dir, "dsh.json"), "{not json");
  assert.equal(afuPaused("dsh", 1e12 + 5000), false);
  writeFileSync(join(dir, "dsh.json"), JSON.stringify({ paused: true }));
  assert.equal(afuPaused("dsh", 1e12 + 5500), false, "cached for a second");
});
