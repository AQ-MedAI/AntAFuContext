import assert from "node:assert/strict";
import test from "node:test";

import { findAppliedArtifact, normalizeContent, type CompactResult } from "./protocol.js";

test("normalizes structured message content without losing blocks", () => {
  const content = [{ type: "text", text: "hello" }, { type: "tool-call", id: "call-1" }];
  assert.deepEqual(normalizeContent(content), content);
});

test("finds a materialized artifact and its stable coverage", () => {
  const result = {
    schema_version: "1",
    items: [
      {
        id: "artifact-item",
        kind: "artifact",
        content: "summary",
        source: { provider: "afu_context.compact", source_id: "artifact-1" },
        metadata: { artifact_id: "artifact-1", replaced_item_ids: ["one", "two"] },
      },
    ],
    logical_items: [],
    artifacts: [],
    mutations: [],
    executions: [],
    usage: {
      input_tokens: 10,
      output_tokens: 2,
      saved_tokens: 8,
      token_budget: 20,
      within_budget: true,
      overflow_tokens: 0,
    },
    async_job: { status: "completed" },
    diagnostics: {},
  } satisfies CompactResult;

  assert.deepEqual(findAppliedArtifact(result)?.replacedItemIds, ["one", "two"]);
});
