import assert from "node:assert/strict";
import { dirname, resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import type { Message } from "@deepseek-ai/dsh-llm";
import type { Agent } from "@deepseek-ai/dsh-agent";
import {
  CompactWorkerClient,
  type CompactResult,
  type ContextRequest,
} from "afu-context-compact-runtime-client";

import {
  DshIdlePrecomputer,
  dshMessagesToRequest,
  dshPreparedRange,
  dshSummaryFromResult,
} from "./index.js";

const messages = [
  {
    id: "message-1",
    role: "assistant",
    content: [{ type: "tool-call", id: "call-1", name: "read", arguments: "{}" }],
    source: { kind: "model", provider: "test", model: "test" },
  },
  {
    id: "message-2",
    role: "user",
    content: [{ type: "tool-result", toolCallId: "call-1", content: [{ type: "text", text: "done" }] }],
    source: { kind: "tool", toolCallId: "call-1", toolName: "read" },
  },
] as unknown as Message[];

test("maps DSH messages and keeps tool batches atomic", () => {
  const request = dshMessagesToRequest(messages, "dsh-session");
  assert.equal(request.mode, "active");
  assert.equal(request.items[0]?.atomic_group, "dsh-tool-batch:message-1");
  assert.equal(request.items[1]?.atomic_group, "dsh-tool-batch:message-1");
  assert.equal(request.items[1]?.kind, "tool");
  assert.deepEqual(request.metadata?.source_profile, {
    representation: "text",
    sequence_semantics: "append_only",
    atomic_unit: "turn",
    preserve_atomic_units: true,
    loss_tolerance: "low",
  });
});

test("maps idle preparation to the synchronous worker path", () => {
  const request = dshMessagesToRequest(messages, "dsh-session", "sync");
  assert.equal(request.mode, "sync");
});

test("maps a completed Artifact to its exact contiguous DSH surface range", () => {
  const history = [...messages, userMessage("message-3", "recent tail")];
  const request = dshMessagesToRequest(history, "dsh-session");
  const session = fakeSession(history, [10, 11, 12]);

  assert.deepEqual(
    dshPreparedRange(session, request, compactResult(["message-1", "message-2"])),
    { start: 10, end: 11 },
  );
  assert.equal(
    dshPreparedRange(session, request, compactResult(["message-2", "message-1"])),
    undefined,
  );
});

test("uses a prepared summary only for the whole DSH-selected input", () => {
  const selected = dshMessagesToRequest(messages, "dsh-session", "sync");
  const prepared = compactResult(["message-1", "message-2"], "prepared summary");

  assert.equal(dshSummaryFromResult(selected, prepared)?.summary[0]?.type, "text");
  assert.equal(
    dshSummaryFromResult(
      dshMessagesToRequest([...messages, userMessage("message-3", "tail")], "dsh-session"),
      prepared,
    ),
    undefined,
  );
});

test("coalesces idle snapshots and never lets an older result overwrite a newer one", async () => {
  const pending: Array<{
    request: ContextRequest;
    resolve: (result: CompactResult) => void;
  }> = [];
  const client = {
    compact: (request: ContextRequest) => new Promise<CompactResult>((resolve) => {
      pending.push({ request, resolve });
    }),
  };
  const precomputer = new DshIdlePrecomputer(client);
  const first = dshMessagesToRequest(messages, "dsh-session");
  const secondMessages = [...messages, userMessage("message-3", "newer")];
  const second = dshMessagesToRequest(secondMessages, "dsh-session");

  precomputer.schedule(first);
  precomputer.schedule(second);
  assert.equal(pending.length, 1);
  assert.equal(pending[0]?.request.mode, "sync");
  pending[0]?.resolve(compactResult(["message-1", "message-2"], "older"));
  await new Promise<void>((resolve) => setImmediate(resolve));
  assert.equal(pending.length, 2);
  pending[1]?.resolve(
    compactResult(["message-1", "message-2", "message-3"], "newer"),
  );
  await precomputer.drain();

  const latest = precomputer.latest("dsh-session");
  assert.equal(latest?.items[0]?.content, "newer");
  await precomputer.close();
});

test("prepares a reusable DSH range through the real Python worker", async () => {
  const repository = resolve(dirname(fileURLToPath(import.meta.url)), "../../../..");
  const client = new CompactWorkerClient({
    command: process.env.AFU_TEST_PYTHON ?? resolve(repository, ".venv", process.platform === "win32" ? "Scripts/python.exe" : "bin/python"),
    args: ["-m", "afu_context", "compact", "worker", "--trigger-tokens", "4"],
    cwd: repository,
    timeoutMs: 10_000,
  });
  const precomputer = new DshIdlePrecomputer(client);

  try {
    precomputer.schedule(dshMessagesToRequest(messages, "dsh-native-e2e"));
    await precomputer.drain();
    const prepared = precomputer.latest("dsh-native-e2e");
    assert.ok(prepared);

    const history = [...messages, userMessage("message-3", "new request")];
    const range = dshPreparedRange(
      fakeSession(history, [10, 11, 12]),
      dshMessagesToRequest(history, "dsh-native-e2e"),
      prepared,
    );
    assert.deepEqual(range, { start: 10, end: 11 });
    assert.ok(
      dshSummaryFromResult(
        dshMessagesToRequest(messages, "dsh-native-e2e", "sync"),
        prepared,
      ),
    );
  } finally {
    await precomputer.close();
    await client.close({ drain: false });
  }
});

function userMessage(id: string, text: string): Message {
  return {
    id,
    role: "user",
    content: [{ type: "text", text }],
    source: { kind: "user" },
  } as unknown as Message;
}

function compactResult(replacedItemIds: string[], content = "summary"): CompactResult {
  return {
    schema_version: "1",
    items: [{
      schema_version: "1",
      id: "artifact-item",
      kind: "artifact",
      content,
      source: { schema_version: "1", provider: "afu_context.compact", source_id: "artifact-1" },
      metadata: { artifact_id: "artifact-1", replaced_item_ids: replacedItemIds },
    }],
    logical_items: [],
    artifacts: [],
    mutations: [],
    executions: [],
    usage: {
      input_tokens: 100,
      output_tokens: 10,
      saved_tokens: 90,
      token_budget: 20_000,
      within_budget: true,
      overflow_tokens: 0,
    },
    async_job: { status: "completed" },
    diagnostics: {},
  };
}

function fakeSession(history: readonly Message[], nodes: readonly number[]): Agent["session"] {
  const bySeq = new Map(nodes.map((seq, index) => [seq, history[index]]));
  return {
    surface: { nodes, replaceGeneration: 0 },
    eventAt: (seq: number) => ({ seq }),
    deriveEventMessage: (event: { seq: number }) => bySeq.get(event.seq) ?? null,
  } as unknown as Agent["session"];
}

test("tolerant match: a few unknown DSH messages inside the covered range still apply", async () => {
  const { dshLooseCover } = await import("./index.js");
  const history = Array.from({ length: 8 }, (_, k) => userMessage(`m${k}`, `text ${k}`));
  const ids = history.slice(0, 6).map((m) => String(m.id));
  const withExtra = [...history.slice(0, 3), userMessage("plugin-note", "x"), ...history.slice(3)];
  const request = dshMessagesToRequest(withExtra, "s");
  assert.deepEqual(dshLooseCover(request.items, ids), { start: 0, end: 6, unknown: 1 });
  // A covered message that is gone does not matter.
  assert.ok("start" in dshLooseCover(dshMessagesToRequest([history[0]!, ...history.slice(2)], "s").items, ids));
  // Anchor gone (another branch): refused.
  assert.deepEqual(dshLooseCover(dshMessagesToRequest(history.slice(0, 5), "s").items, ids), { reason: "anchor_not_found" });
  // Mostly unknown messages before the anchor: refused.
  const strangers = Array.from({ length: 8 }, (_, k) => userMessage(`s${k}`, "s"));
  assert.deepEqual(dshLooseCover(dshMessagesToRequest([history[0]!, ...strangers, history[5]!], "s").items, ids), { reason: "low_overlap" });
  // The prepared summary still serves DSH's selected region with an inserted note.
  const region = dshMessagesToRequest([...history.slice(0, 3), userMessage("plugin-note", "x"), ...history.slice(3, 6)], "s", "sync");
  assert.equal(dshSummaryFromResult(region, compactResult(ids, "prepared"))?.summary[0]?.type, "text");
  // But never when DSH selected more than the summary describes.
  assert.equal(dshSummaryFromResult(dshMessagesToRequest(history, "s", "sync"), compactResult(ids, "prepared")), undefined);
});

test("the request budget is the model window when known, not the size estimate", () => {
  // trigger = min(budget, window * ratio): a budget equal to the estimate would
  // make every request look like it reached the trigger.
  assert.equal(dshMessagesToRequest(messages, "s", "sync", 262_144).token_budget, 262_144);
  assert.equal(dshMessagesToRequest(messages, "s", "sync").token_budget, 20_000);
  assert.equal(dshMessagesToRequest(messages, "s", "sync", 0).token_budget, 20_000);
});

test("the real worker does not compact a Chinese session the adapter over-counts when the host did not measure", async () => {
  // 40K CJK characters: the adapter's token_count says ~40K, the model ~20K.
  // Window 60000 at ratio 0.6 triggers at 36K: below for the model, above for
  // the adapter's weights. Without a host measurement the text decides.
  const repository = resolve(dirname(fileURLToPath(import.meta.url)), "../../../..");
  const cjk = "这是一个中文句子，用来测试估算。".repeat(2500);
  const history = [userMessage("m1", "请记住这段资料：" + cjk), assistantMessage("m2", "好的"), userMessage("m3", "再说一次"), assistantMessage("m4", "好"), userMessage("m5", "现在")];
  const client = new CompactWorkerClient({
    command: process.env.AFU_TEST_PYTHON ?? resolve(repository, ".venv", process.platform === "win32" ? "Scripts/python.exe" : "bin/python"),
    args: ["-m", "afu_context", "compact", "worker", "--factory", "afu_context.local_worker:create_plugin"],
    cwd: repository, timeoutMs: 60_000,
    env: { AFU_CONTEXT_WINDOW: "60000", AFU_TRIGGER_RATIO: "0.6", OPENAI_BASE_URL: "http://127.0.0.1:9/v1", OPENAI_API_KEY: "x", OPENAI_MODEL: "m" },
    onStderr: () => undefined,
  });
  try {
    const request = dshMessagesToRequest(history, "dsh-cjk", "sync", 60_000);
    assert.ok(request.items.reduce((t, i) => t + (i.token_count ?? 0), 0) > 36_000);
    const result = await client.compact(request);
    assert.equal(result.items.some(i => i.kind === "artifact"), false);
    // The host's own number, when present and above the trigger, still compacts
    // (the summary model is unreachable here, so the attempt is recorded as failed).
    const measured = await client.compact({ ...dshMessagesToRequest(history, "dsh-cjk-host", "sync", 60_000), metadata: { adapter: "dsh", host_context_tokens: 40_000 } });
    const snapshot = JSON.stringify((measured as unknown as {diagnostics?: unknown}).diagnostics ?? {});
    assert.ok(snapshot.includes("compaction failed") || snapshot.includes("no materialized artifact"), snapshot.slice(0, 300));
  } finally {
    await client.close({ drain: false });
  }
});

function assistantMessage(id: string, text: string): Message {
  return { id, role: "assistant", content: [{ type: "text", text }], source: { kind: "model", provider: "test", model: "test" } } as unknown as Message;
}
