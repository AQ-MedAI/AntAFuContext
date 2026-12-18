import assert from "node:assert/strict";
import test from "node:test";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import type { ExtensionAPI, ExtensionContext, SessionEntry } from "@earendil-works/pi-coding-agent";
import { CompactWorkerClient, type CompactResult } from "afu-context-compact-runtime-client";

import { createCompactPiExtension, piCompactionFromResult, piEntriesToRequest } from "./index.js";

const entries = [
  {
    type: "message",
    id: "entry-1",
    parentId: null,
    timestamp: "2026-01-01T00:00:00.000Z",
    message: { role: "user", content: "first older context that should be compacted", timestamp: 1 },
  },
  {
    type: "message",
    id: "entry-2",
    parentId: "entry-1",
    timestamp: "2026-01-01T00:00:01.000Z",
    message: {
      role: "assistant",
      content: [],
      provider: "test",
      model: "test",
      usage: { input: 1, output: 1, cacheRead: 0, cacheWrite: 0, totalTokens: 2, cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 } },
      stopReason: "stop",
      timestamp: 2,
    },
  },
] as unknown as SessionEntry[];

test("maps Pi model-visible entries to stable Protocol v1 items", () => {
  const context = {
    getContextUsage: () => ({ tokens: 10, contextWindow: 100, percent: 10 }),
    sessionManager: { getSessionId: () => "pi-session" },
  } as unknown as ExtensionContext;
  const request = piEntriesToRequest(entries, context, new Set(["entry-2"]));
  assert.deepEqual(request?.items.map((item) => item.id), ["entry-1", "entry-2"]);
  assert.equal(request?.items[1]?.required, true);
  assert.equal(request?.mode, "active");
  assert.deepEqual(request?.metadata?.source_profile, {
    representation: "text",
    sequence_semantics: "append_only",
    atomic_unit: "turn",
    preserve_atomic_units: true,
    loss_tolerance: "low",
  });
});

test("returns a native Pi compaction only for a covered history prefix", () => {
  const result = {
    schema_version: "1",
    items: [{
      id: "placeholder:artifact-1",
      kind: "artifact",
      content: "summary",
      source: { provider: "afu_context.compact", source_id: "artifact-1" },
      metadata: { artifact_id: "artifact-1", replaced_item_ids: ["entry-1"] },
    }],
    logical_items: [], artifacts: [], mutations: [], executions: [],
    usage: { input_tokens: 10, output_tokens: 3, saved_tokens: 7, token_budget: 100, within_budget: true, overflow_tokens: 0 },
    async_job: { status: "completed" }, diagnostics: {},
  } satisfies CompactResult;
  const compaction = piCompactionFromResult(entries, result, 10);
  assert.equal(compaction?.summary, "summary");
  assert.equal(compaction?.firstKeptEntryId, "entry-2");
});

test("registers Pi lifecycle hooks and returns an asynchronously prepared native result", async () => {
  const repository = resolve(dirname(fileURLToPath(import.meta.url)), "../../../..");
  const client = new CompactWorkerClient({
    command: process.env.AFU_TEST_PYTHON ?? resolve(repository, ".venv", process.platform === "win32" ? "Scripts/python.exe" : "bin/python"),
    args: ["-m", "afu_context", "compact", "worker", "--trigger-tokens", "4"],
    cwd: repository,
    timeoutMs: 10_000,
  });
  const handlers = new Map<string, (...args: never[]) => unknown>();
  const pi = {
    on: (name: string, handler: (...args: never[]) => unknown) => handlers.set(name, handler),
  } as unknown as ExtensionAPI;
  createCompactPiExtension({ worker: client, notifyErrors: false })(pi);
  // A finished turn (entry-1/entry-2) is compacted; the current question and
  // its answer stay together rather than splitting the question into the summary.
  const turnEntries = [
    ...entries,
    { type: "message", id: "entry-3", parentId: "entry-2", timestamp: "2026-01-01T00:00:02.000Z", message: { role: "user", content: "current question", timestamp: 3 } },
    { ...entries[1], id: "entry-4", parentId: "entry-3", timestamp: "2026-01-01T00:00:03.000Z" },
  ] as unknown as SessionEntry[];
  const context = {
    signal: undefined,
    ui: { notify: () => undefined },
    getContextUsage: () => ({ tokens: 10, contextWindow: 100, percent: 10 }),
    sessionManager: {
      getSessionId: () => "pi-native-e2e",
      buildContextEntries: () => turnEntries,
    },
  } as unknown as ExtensionContext;

  try {
    const settled = handlers.get("agent_settled");
    assert.ok(settled);
    await settled({ type: "agent_settled" } as never, context as never);
    await client.drain();

    const beforeCompact = handlers.get("session_before_compact");
    assert.ok(beforeCompact);
    const response = await beforeCompact({
      type: "session_before_compact",
      preparation: { firstKeptEntryId: "entry-3", tokensBefore: 10 },
      signal: new AbortController().signal,
    } as never, context as never) as { compaction?: { firstKeptEntryId: string } } | undefined;
    assert.equal(response?.compaction?.firstKeptEntryId, "entry-3");
  } finally {
    await client.close({ drain: false });
  }
});


test("Pi automatically commits a prepared artifact without a manual compact command", async () => {
  const handlers = new Map<string, (...args: any[]) => any>();
  const client = new CompactWorkerClient({command: "unused", args: []});
  let calls=0, commits=0;
  const result: CompactResult = {
    schema_version:"1",items:[{id:"summary",kind:"artifact",content:"saved history",source:{provider:"afu_context.compact",source_id:"a"},metadata:{artifact_id:"a",replaced_item_ids:["entry-1"]}}],
    logical_items:[],artifacts:[],mutations:[],executions:[],
    usage:{input_tokens:10,output_tokens:3,saved_tokens:7,token_budget:100,within_budget:true,overflow_tokens:0},
    async_job:{status:"completed"},diagnostics:{},
  };
  client.compact = async () => ++calls===1 ? {...result,items:[],async_job:{status:"running"}} : result;
  createCompactPiExtension({worker:client,keepRecentTokens:0})({on:(event:string,handler:any)=>handlers.set(event,handler)} as any);
  let idle=true, queued=false;
  const ctx:any={model:undefined,signal:undefined,ui:{notify:()=>{}},isIdle:()=>idle,hasPendingMessages:()=>queued,
    getContextUsage:()=>({tokens:10,contextWindow:100}),
    sessionManager:{getSessionId:()=>"auto-test",buildContextEntries:()=>entries},
    compact:()=>{commits++},
  };
  await handlers.get("agent_settled")!({},ctx);
  await new Promise(r=>setTimeout(r,650));
  assert.equal(commits,1);
  const handoff=await handlers.get("session_before_compact")!({signal:new AbortController().signal,preparation:{tokensBefore:10}},ctx);
  assert.equal(handoff.compaction.summary,"saved history");
  assert.equal(calls,2,"commit reuses the ready artifact without another worker/model call");
  await handlers.get("session_shutdown")!({},ctx);
});

for (const change of ["busy", "queued", "history", "model", "shutdown"]) {
  test(`Pi does not auto-compact after ${change} invalidates preparation`, async()=>{
    const handlers=new Map<string,(...args:any[])=>any>();
    const client=new CompactWorkerClient({command:"unused",args:[]});
    let release!:(r:CompactResult)=>void,commits=0,idle=true,queued=false,visible=entries;
    client.compact=()=>new Promise(r=>{release=r});
    createCompactPiExtension({worker:client,keepRecentTokens:0})({on:(e:string,h:any)=>handlers.set(e,h)} as any);
    const ctx:any={model:undefined,signal:undefined,ui:{notify:()=>{}},isIdle:()=>idle,hasPendingMessages:()=>queued,
      getContextUsage:()=>({tokens:10,contextWindow:100}),sessionManager:{getSessionId:()=>"invalid",buildContextEntries:()=>visible},compact:()=>{commits++}};
    const work=handlers.get("agent_settled")!({},ctx);
    if(change==="busy")idle=false;
    if(change==="queued")queued=true;
    if(change==="history")visible=[...entries,{...entries[1]!,id:"new"}];
    if(change==="model")ctx.model={id:"changed"};
    if(change==="shutdown")await handlers.get("session_shutdown")!({},ctx);
    release({schema_version:"1",items:[{id:"s",kind:"artifact",content:"saved",source:{provider:"afu_context.compact",source_id:"a"},metadata:{artifact_id:"a",replaced_item_ids:["entry-1"]}}],logical_items:[],artifacts:[],mutations:[],executions:[],usage:{input_tokens:10,output_tokens:3,saved_tokens:7,token_budget:100,within_budget:true,overflow_tokens:0},async_job:{status:"completed"},diagnostics:{}});
    await work;assert.equal(commits,0);
    await handlers.get("session_shutdown")!({},ctx);
  });
}

test("a ready summary replaces the summarized prefix on the next model request", async () => {
  const { applyPreparedSummary, preparedSummary } = await import("./index.js");
  const visible = [
    { type: "message", id: "e1", parentId: null, timestamp: "2026-01-01T00:00:00.000Z", message: { role: "user", content: "old question " + "x".repeat(400), timestamp: 1 } },
    { type: "message", id: "e2", parentId: "e1", timestamp: "2026-01-01T00:00:01.000Z", message: { role: "assistant", content: [{ type: "text", text: "old answer " + "y".repeat(400) }], timestamp: 2 } },
    { type: "message", id: "e3", parentId: "e2", timestamp: "2026-01-01T00:00:02.000Z", message: { role: "user", content: "current", timestamp: 3 } },
  ] as unknown as SessionEntry[];
  const result = {
    session_id: "s", schema_version: "1",
    items: [{ id: "a", kind: "artifact", content: "SUMMARY", source: { provider: "afu", source_id: "a" }, metadata: { artifact_id: "art", replaced_item_ids: ["e1", "e2"] } }],
    logical_items: [], artifacts: [], mutations: [], executions: [],
    usage: { input_tokens: 0, output_tokens: 0, saved_tokens: 0, token_budget: 100, within_budget: true, overflow_tokens: 0 },
    async_job: { status: "completed" }, diagnostics: {},
  } as unknown as CompactResult;
  const ready = preparedSummary(visible, result);
  assert.ok(ready && ready.removedTokens > 100 && ready.artifactId === "art");
  const messages = [...visible.map((e) => (e as unknown as { message: unknown }).message), { role: "toolResult", content: "ok" }];
  const applied = applyPreparedSummary(messages, ready!);
  assert.deepEqual(applied?.[0], { role: "compactionSummary", summary: "SUMMARY", tokensBefore: ready!.removedTokens, timestamp: 1 });
  assert.deepEqual(applied?.slice(1), messages.slice(2));
  // A message the summary does not know before its anchor is replaced along with the rest.
  const extra = applyPreparedSummary([{ role: "user", content: "inserted", timestamp: 0 }, ...messages], ready!);
  assert.deepEqual(extra?.slice(1), messages.slice(2));
  // Another branch (the anchor is gone) or a history ending at the anchor is sent unchanged.
  assert.equal(applyPreparedSummary([messages[0], { ...(messages[1] as object), timestamp: 99 }, ...messages.slice(2)], ready!), undefined);
  assert.equal(applyPreparedSummary(messages.slice(0, 2), ready!), undefined);
});

test("Pi's own compaction is only requested when Pi can compact", async () => {
  const { piCanCompact } = await import("./index.js");
  const ctx = { cwd: "/nonexistent" } as unknown as ExtensionContext;
  const entry = (id: string, text: string) => ({ type: "message", id, parentId: null, timestamp: "2026-01-01T00:00:00.000Z", message: { role: "user", content: text, timestamp: 1 } });
  const small = [entry("a", "x".repeat(4_000)), entry("b", "y".repeat(4_000))] as unknown as SessionEntry[];
  assert.equal(piCanCompact(ctx, small, 20_000), false);
  const large = [entry("a", "x".repeat(60_000)), entry("b", "y".repeat(60_000))] as unknown as SessionEntry[];
  assert.equal(piCanCompact(ctx, large, 20_000), true);
  // Only messages after the latest compaction count.
  const compacted = [...large, { type: "compaction", id: "c" }, entry("d", "z".repeat(400))] as unknown as SessionEntry[];
  assert.equal(piCanCompact(ctx, compacted, 20_000), false);
});

test("every Pi model call leaves a receipt with usage, cache and whether a summary was carried", async () => {
  const { readdirSync, readFileSync, existsSync } = await import("node:fs");
  // The journal belongs to the process (scripts/test-isolated-state.mjs gives it its own state dir).
  const state = process.env.AFU_STATE_DIR!;
  const logs = resolve(state, "logs");
  const read = () => existsSync(logs) ? readdirSync(logs).flatMap(f => readFileSync(resolve(logs, f), "utf8").trim().split("\n").filter(Boolean).map(l => JSON.parse(l))) : [];
  const before = read().length;
  {
    const handlers = new Map<string, (...args: never[]) => unknown>();
    const pi = { on: (name: string, handler: (...args: never[]) => unknown) => handlers.set(name, handler) } as unknown as ExtensionAPI;
    createCompactPiExtension({ notifyErrors: false })(pi);
    const ctx = { sessionManager: { getSessionId: () => "pi-receipt" } } as unknown as ExtensionContext;
    const call = async (messages: unknown[], usage: unknown) => {
      await (handlers.get("context") as (e: unknown, c: unknown) => Promise<unknown>)({ messages }, ctx);
      await (handlers.get("message_end") as (e: unknown, c: unknown) => Promise<unknown>)({ message: { role: "assistant", stopReason: "stop", usage } }, ctx);
    };
    await call([{ role: "user", content: "a" }], { input: 1000, output: 10, cacheRead: 0, cacheWrite: 0 });
    await call([{ role: "user", content: "a" }], { input: 200, output: 10, cacheRead: 900, cacheWrite: 0 });
    await call([{ role: "user", content: "a" }], { input: 1100, output: 10, cacheRead: 0, cacheWrite: 0 });
    // A user message ends without a model call: no receipt.
    await (handlers.get("message_end") as (e: unknown, c: unknown) => Promise<unknown>)({ message: { role: "user" } }, ctx);
    const receipts = read().slice(before).filter(r => r.event === "request_receipt");
    assert.equal(receipts.length, 3);
    assert.ok(receipts.every(r => r.applied === false && r.upstream_success === true));
    // Pi reports absent cache counters as zero: unknown until the first read, a miss after it.
    assert.equal(receipts[0].cache_usage_known, false);
    assert.deepEqual([receipts[1].input_tokens, receipts[1].cache_read_input_tokens, receipts[1].cache_usage_known], [1100, 900, true]);
    assert.deepEqual([receipts[2].cache_read_input_tokens, receipts[2].cache_usage_known], [0, true]);
  }
});

test("Pi 1.x: a summary after the leading system entry is still applied and committed", async () => {
  const { applyPreparedSummary, preparedSummary, piCompactionFromResult } = await import("./index.js");
  const system = { type: "message", id: "s0", parentId: null, timestamp: "2026-01-01T00:00:00.000Z", message: { role: "system", content: "", timestamp: 0 } };
  const visible = [
    system,
    { type: "message", id: "e1", parentId: "s0", timestamp: "2026-01-01T00:00:01.000Z", message: { role: "user", content: "old " + "x".repeat(400), timestamp: 1 } },
    { type: "message", id: "e2", parentId: "e1", timestamp: "2026-01-01T00:00:02.000Z", message: { role: "assistant", content: [{ type: "text", text: "y".repeat(400) }], timestamp: 2 } },
    { type: "message", id: "e3", parentId: "e2", timestamp: "2026-01-01T00:00:03.000Z", message: { role: "user", content: "current", timestamp: 3 } },
  ] as unknown as SessionEntry[];
  const result = {
    session_id: "s", schema_version: "1",
    items: [{ id: "a", kind: "artifact", content: "SUMMARY", source: { provider: "afu", source_id: "a" }, metadata: { artifact_id: "art", replaced_item_ids: ["e1", "e2"] } }],
    logical_items: [], artifacts: [], mutations: [], executions: [],
    usage: { input_tokens: 0, output_tokens: 0, saved_tokens: 0, token_budget: 100, within_budget: true, overflow_tokens: 0 },
    async_job: { status: "completed" }, diagnostics: {},
  } as unknown as CompactResult;
  const ready = preparedSummary(visible, result);
  assert.ok(ready, "summary after the system head is usable");
  const messages = visible.map((e) => (e as unknown as { message: unknown }).message);
  const applied = applyPreparedSummary(messages, ready!);
  assert.equal((applied?.[0] as { role: string }).role, "system");
  assert.equal((applied?.[1] as { role: string }).role, "compactionSummary");
  assert.deepEqual(applied?.slice(2), messages.slice(3));
  // Pi 1.5 hands `context` handlers the conversation without system messages.
  const conversation = messages.filter((m) => (m as { role: string }).role !== "system");
  const fromContext = applyPreparedSummary(conversation, ready!);
  assert.equal((fromContext?.[0] as { role: string }).role, "compactionSummary");
  assert.deepEqual(fromContext?.slice(1), messages.slice(3));
  assert.equal(piCompactionFromResult(visible, result, 100)?.firstKeptEntryId, "e3");
});

// Pi 1.5 projections: {sourceEntry, messages} per entry, as buildSessionProjection() returns them.
const msg = (id: string, parent: string | null, message: Record<string, unknown>) =>
  ({ type: "message", id, parentId: parent, timestamp: "2026-01-01T00:00:00.000Z", message: { timestamp: 1, ...message } }) as unknown as SessionEntry;
// Every Pi message carries a timestamp; distinct per text here, as in real sessions.
const stamp = (text: string) => [...text].reduce((h, c) => (h * 31 + c.charCodeAt(0)) >>> 0, 7);
const user = (text: string) => ({ role: "user", content: text, timestamp: stamp("u" + text) });
const answer = (text: string) => ({ role: "assistant", content: [{ type: "text", text }], timestamp: stamp("a" + text) });
const summaryResult = (ids: string[]) => ({
  session_id: "s", schema_version: "1",
  items: [{ id: "a", kind: "artifact", content: "SUMMARY", source: { provider: "afu", source_id: "a" }, metadata: { artifact_id: "art", replaced_item_ids: ids } }],
  logical_items: [], artifacts: [], mutations: [], executions: [],
  usage: { input_tokens: 0, output_tokens: 0, saved_tokens: 0, token_budget: 100, within_budget: true, overflow_tokens: 0 },
  async_job: { status: "completed" }, diagnostics: {},
}) as unknown as CompactResult;
const piContext = (projection: { sourceEntry: SessionEntry; messages: unknown[] }[]) => ({
  getContextUsage: () => ({ tokens: 10, contextWindow: 100 }),
  sessionManager: {
    getSessionId: () => "pi15",
    buildContextEntries: () => projection.map((p) => p.sourceEntry),
    buildSessionProjection: () => ({ entries: projection, messages: projection.flatMap((p) => p.messages) }),
  },
}) as unknown as ExtensionContext;
// What Pi 1.5 passes to `context` handlers: the projection without any system message.
const contextView = (projection: { messages: unknown[] }[]) =>
  projection.flatMap((p) => p.messages as unknown[]).filter((m) => (m as { role: string }).role !== "system");

test("Pi 1.5: a compaction entry carries its summary, not its system message, into the summary request", async () => {
  const { piEntriesToRequest, piProjectedEntries } = await import("./index.js");
  const compaction = { type: "compaction", id: "c1", parentId: null, timestamp: "2026-01-01T00:00:00.000Z", summary: "EARLIER SUMMARY", tokensBefore: 500, firstKeptEntryId: "e1",
    systemMessage: { role: "system", content: "", timestamp: 0 } } as unknown as SessionEntry;
  const projection = [
    { sourceEntry: compaction, messages: [{ role: "system", content: "" }, { role: "compactionSummary", summary: "EARLIER SUMMARY", tokensBefore: 500, timestamp: 0 }] },
    { sourceEntry: msg("e1", "c1", user("q")), messages: [user("q")] },
    { sourceEntry: msg("e2", "e1", answer("a")), messages: [answer("a")] },
  ];
  const ctx = piContext(projection);
  const request = piEntriesToRequest(piProjectedEntries(ctx.sessionManager), ctx, new Set(["e2"]));
  assert.equal(request?.items[0]?.id, "c1");
  assert.equal(request?.items[0]?.content, "EARLIER SUMMARY");
  assert.equal(request?.items[0]?.kind, "artifact");
});

test("Pi 1.5: a system message in the middle of the summarized range does not block the summary", async () => {
  const { applyPreparedSummary, preparedSummary, piProjectedEntries } = await import("./index.js");
  const tools = { role: "system", content: "tools changed" };
  const projection = [
    { sourceEntry: msg("e1", null, user("old " + "x".repeat(400))), messages: [user("old " + "x".repeat(400))] },
    { sourceEntry: msg("s1", "e1", tools), messages: [tools] },
    { sourceEntry: msg("e2", "s1", answer("y".repeat(400))), messages: [answer("y".repeat(400))] },
    { sourceEntry: msg("e3", "e2", user("current")), messages: [user("current")] },
  ];
  const ready = preparedSummary(piProjectedEntries(piContext(projection).sessionManager), summaryResult(["e1", "s1", "e2"]));
  assert.ok(ready);
  const view = contextView(projection);
  const applied = applyPreparedSummary(view, ready!);
  assert.equal((applied?.[0] as { role: string }).role, "compactionSummary");
  assert.deepEqual(applied?.slice(1), [user("current")]);
  // A build that passes system messages through keeps them ahead of the summary.
  const full = projection.flatMap((p) => p.messages as unknown[]);
  const kept = applyPreparedSummary(full, ready!);
  assert.deepEqual(kept?.map((m) => (m as { role: string }).role), ["system", "compactionSummary", "user"]);
});

test("Pi 1.5: an older compaction inside the retained range contributes nothing", async () => {
  const { applyPreparedSummary, preparedSummary, piEntriesToRequest, piProjectedEntries, piCompactionFromResult } = await import("./index.js");
  const latest = { type: "compaction", id: "c2", parentId: null, timestamp: "2026-01-01T00:00:00.000Z", summary: "LATEST", tokensBefore: 9, firstKeptEntryId: "e1" } as unknown as SessionEntry;
  const older = { type: "compaction", id: "c1", parentId: "e1", timestamp: "2026-01-01T00:00:00.000Z", summary: "OLDER", tokensBefore: 9, firstKeptEntryId: "e1" } as unknown as SessionEntry;
  const summaryMessage = { role: "compactionSummary", summary: "LATEST", tokensBefore: 9, timestamp: 0 };
  const projection = [
    { sourceEntry: latest, messages: [summaryMessage] },
    { sourceEntry: msg("e1", null, user("a " + "x".repeat(400))), messages: [user("a " + "x".repeat(400))] },
    { sourceEntry: older, messages: [] },
    { sourceEntry: msg("e2", "c1", answer("b " + "y".repeat(400))), messages: [answer("b " + "y".repeat(400))] },
    { sourceEntry: msg("e3", "e2", user("current")), messages: [user("current")] },
  ];
  const ctx = piContext(projection);
  const entries = piProjectedEntries(ctx.sessionManager);
  const request = piEntriesToRequest(entries, ctx, new Set(["e3"]));
  assert.deepEqual(request?.items.map((i) => i.id), ["c2", "e1", "e2", "e3"]);
  const result = summaryResult(["c2", "e1", "e2"]);
  const ready = preparedSummary(entries, result);
  const applied = applyPreparedSummary(contextView(projection), ready!);
  assert.deepEqual(applied?.map((m) => (m as { role: string }).role), ["compactionSummary", "user"]);
  assert.equal((applied?.[0] as { summary: string }).summary, "SUMMARY");
  assert.equal(piCompactionFromResult(entries, result, 10)?.firstKeptEntryId, "e3");
});

test("Pi 1.5: context edits (omitted and rewritten messages) match and stay out of the summary input", async () => {
  const { applyPreparedSummary, preparedSummary, piEntriesToRequest, piProjectedEntries } = await import("./index.js");
  const failed = answer("failed attempt");
  const rewritten = { ...user("tool output, shortened"), role: "user" };
  const edit = (id: string, target: string, replacement: unknown) =>
    ({ type: "context_edit", id, parentId: null, timestamp: "2026-01-01T00:00:00.000Z", targetId: target, replacement }) as unknown as SessionEntry;
  const projection = [
    { sourceEntry: msg("e1", null, user("q " + "x".repeat(400))), messages: [user("q " + "x".repeat(400))] },
    { sourceEntry: msg("e2", "e1", failed), messages: [] },
    { sourceEntry: edit("x1", "e2", null), messages: [] },
    { sourceEntry: msg("e3", "x1", user("very long tool output " + "z".repeat(400))), messages: [rewritten] },
    { sourceEntry: edit("x2", "e3", { content: "tool output, shortened" }), messages: [] },
    { sourceEntry: msg("e4", "x2", answer("a " + "y".repeat(400))), messages: [answer("a " + "y".repeat(400))] },
    { sourceEntry: msg("e5", "e4", user("current")), messages: [user("current")] },
  ];
  const ctx = piContext(projection);
  const entries = piProjectedEntries(ctx.sessionManager);
  const request = piEntriesToRequest(entries, ctx, new Set(["e5"]));
  assert.deepEqual(request?.items.map((i) => i.id), ["e1", "e3", "e4", "e5"]);
  assert.equal(request?.items[1]?.content, "tool output, shortened");
  assert.ok(!JSON.stringify(request).includes("failed attempt"));
  const ready = preparedSummary(entries, summaryResult(["e1", "e3", "e4"]));
  const applied = applyPreparedSummary(contextView(projection), ready!);
  assert.deepEqual(applied?.map((m) => (m as { role: string }).role), ["compactionSummary", "user"]);
});

test("Pi 0.84: without buildSessionProjection the context entries are used unchanged", async () => {
  const { piProjectedEntries } = await import("./index.js");
  const manager = { buildContextEntries: () => entries };
  const projected = piProjectedEntries(manager);
  assert.deepEqual(projected.map((p) => p.entry.id), ["entry-1", "entry-2"]);
  assert.deepEqual(projected[0]?.messages, [(entries[0] as unknown as { message: unknown }).message]);
});

// Tolerant matching: anchor (last covered message) plus fingerprints of what it covers.
const prepare = async (conversation: unknown[], covered: number) => {
  const { preparedSummary } = await import("./index.js");
  const projection = conversation.map((message, k) => ({ sourceEntry: msg(`m${k}`, k ? `m${k - 1}` : null, message as Record<string, unknown>), messages: [message] }));
  const ids = projection.slice(0, covered).map((p) => p.sourceEntry.id);
  return preparedSummary(projection.map((p) => ({ entry: p.sourceEntry, messages: p.messages })), summaryResult(ids))!;
};
const roles = (messages: unknown[] | undefined) => messages?.map((m) => (m as { role: string }).role);

test("tolerant match: extra and missing messages before the anchor still apply", async () => {
  const { applyPreparedSummary } = await import("./index.js");
  const base = [user("q1"), answer("a1"), user("q2"), answer("a2"), user("q3"), answer("a3"), user("now")];
  const ready = await prepare(base, 6);
  assert.deepEqual(roles(applyPreparedSummary(base, ready)), ["compactionSummary", "user"]);
  // Two messages the summary does not know, inserted before the anchor, go with it.
  const extra = [base[0], { role: "custom", content: "x", timestamp: 11 }, ...base.slice(1, 3), { role: "custom", content: "y", timestamp: 12 }, ...base.slice(3)];
  assert.deepEqual(roles(applyPreparedSummary(extra, ready)), ["compactionSummary", "user"]);
  // Messages it knows that are gone (omitted by a context edit) do not matter.
  assert.deepEqual(roles(applyPreparedSummary([base[0], ...base.slice(3)], ready)), ["compactionSummary", "user"]);
  // Messages after the anchor are kept as they are.
  const later = [...base, answer("a-now"), user("next")];
  assert.deepEqual(applyPreparedSummary(later, ready)?.slice(1), later.slice(6));
});

test("tolerant match refuses another branch, the current turn, a chance anchor and rewritten content", async () => {
  const { matchPreparedSummary } = await import("./index.js");
  const base = [user("q1"), answer("a1"), user("q2"), answer("a2"), user("now")];
  const ready = await prepare(base, 4);
  // Rewound or another branch: the anchor is not in the request.
  assert.equal((matchPreparedSummary([...base.slice(0, 3), answer("other"), user("now")], ready) as { reason: string }).reason, "anchor_not_found");
  // The anchor is the last message: no user question after it.
  assert.equal((matchPreparedSummary(base.slice(0, 4), ready) as { reason: string }).reason, "anchor_in_current_turn");
  // Most messages before the anchor are unknown: matched by chance.
  const strangers = Array.from({ length: 8 }, (_, k) => ({ role: "user", content: "s" + k, timestamp: 500 + k }));
  const chance = matchPreparedSummary([...strangers, base[3], user("now")], ready) as { reason: string; unknown: number };
  assert.equal(chance.reason, "low_overlap");
  assert.equal(chance.unknown, 8);
  // A context edit rewrote a covered message.
  const edited = [base[0], { ...(base[1] as object), content: [{ type: "text", text: "shortened" }] }, ...base.slice(2)];
  assert.equal((matchPreparedSummary(edited, ready) as { reason: string }).reason, "content_changed");
});

test("tolerant match never separates a tool call from its result", async () => {
  const { applyPreparedSummary } = await import("./index.js");
  const call = { role: "assistant", content: [{ type: "toolCall", id: "c1", name: "ls", arguments: {} }], timestamp: 40 };
  const result = { role: "toolResult", toolCallId: "c1", content: [{ type: "text", text: "files" }], timestamp: 41 };
  const base = [user("q1"), answer("a1"), user("q2"), call, result, answer("done"), user("now")];
  // The summary was prepared up to the call; Pi's request has its result right after it.
  const ready = await prepare(base, 4);
  const applied = applyPreparedSummary(base, ready);
  assert.deepEqual(roles(applied), ["compactionSummary", "assistant", "toolResult", "assistant", "user"]);
  assert.deepEqual(applied?.slice(1, 3), [call, result]);
});

test("a summary that keeps missing is dropped so a new one can be prepared", async () => {
  const { MAX_MISSES } = await import("./index.js");
  const handlers = new Map<string, (...args: any[]) => any>();
  const client = new CompactWorkerClient({ command: "unused", args: [] });
  const base = [user("q1"), answer("a1"), user("q2"), answer("a2"), user("now")];
  const projection = base.map((message, k) => ({ sourceEntry: msg(`m${k}`, k ? `m${k - 1}` : null, message), messages: [message] }));
  client.compact = async () => summaryResult(["m0", "m1", "m2", "m3"]);
  createCompactPiExtension({ worker: client, keepRecentTokens: 1e9 })({ on: (e: string, h: any) => handlers.set(e, h) } as any);
  const ctx: any = { ...piContext(projection), model: undefined, signal: undefined, ui: { notify: () => {} }, isIdle: () => true, hasPendingMessages: () => false };
  await handlers.get("agent_settled")!({}, ctx);
  const context = handlers.get("context")!;
  // The user rewound: the anchor is gone from every request.
  const rewound = [base[0], user("different")];
  for (let k = 0; k < MAX_MISSES; k++) assert.equal(await context({ messages: rewound }, ctx), undefined);
  // Dropped: even the original history no longer gets it.
  assert.equal(await context({ messages: base }, ctx), undefined);
  await handlers.get("session_shutdown")!({}, ctx);
});

test("afuctx off: Pi requests pass through unchanged while paused", async () => {
  const { mkdirSync, writeFileSync, rmSync } = await import("node:fs");
  const { join } = await import("node:path");
  const state = process.env.AFU_STATE_DIR!;
  const record = join(state, "integrations", "pi.json");
  mkdirSync(join(state, "integrations"), { recursive: true });
  const handlers = new Map<string, (...args: any[]) => any>();
  const client = new CompactWorkerClient({ command: "unused", args: [] });
  let calls = 0;
  const base = [user("q1"), answer("a1"), user("q2"), answer("a2"), user("now")];
  const projection = base.map((message, k) => ({ sourceEntry: msg(`m${k}`, k ? `m${k - 1}` : null, message), messages: [message] }));
  client.compact = async () => { calls++; return summaryResult(["m0", "m1", "m2", "m3"]); };
  createCompactPiExtension({ worker: client, keepRecentTokens: 1e9 })({ on: (e: string, h: any) => handlers.set(e, h) } as any);
  const ctx: any = { ...piContext(projection), model: undefined, signal: undefined, ui: { notify: () => {} }, isIdle: () => true, hasPendingMessages: () => false };
  await handlers.get("agent_settled")!({}, ctx);
  assert.ok((await handlers.get("context")!({ messages: base }, ctx))?.messages);  // applied when active
  writeFileSync(record, JSON.stringify({ host: "pi", removed: false, paused: true }));
  await new Promise((r) => setTimeout(r, 1100));  // the pause flag is re-read at most once a second
  assert.equal(await handlers.get("context")!({ messages: base }, ctx), undefined);
  const before = calls;
  await handlers.get("agent_settled")!({}, ctx);
  assert.equal(calls, before, "no summaries are prepared while paused");
  assert.equal(await handlers.get("session_before_compact")!({ signal: new AbortController().signal, preparation: { tokensBefore: 10 } }, ctx), undefined);
  rmSync(record);
  await handlers.get("session_shutdown")!({}, ctx);
});
