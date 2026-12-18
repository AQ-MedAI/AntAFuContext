import { createHash } from "node:crypto";
import type {
  ContextEvent,
  CompactionResult as PiCompactionResult,
  ExtensionAPI,
  ExtensionContext,
  SessionEntry,
} from "@earendil-works/pi-coding-agent";
import { sessionEntryToContextMessages, convertToLlm, estimateTokens, getAgentDir, SettingsManager, DEFAULT_COMPACTION_SETTINGS } from "@earendil-works/pi-coding-agent";
import {
  journal, sessionHash, afuTrigger, afuPaused, summaryPrefix, observationId,
  afuStatus, afuDashboard, STATUS_COMMAND, DASHBOARD_COMMAND,
  CompactWorkerClient,
  HostCompactPool, bindingKey, type HostModelBinding,
  findAppliedArtifact,
  normalizeContent,
  type CompactResult,
  type ContextItem,
  type ContextRequest,
  type JsonValue,
  type WorkerClientOptions,
} from "afu-context-compact-runtime-client";

export interface CompactPiOptions {
  worker?: WorkerClientOptions | CompactWorkerClient;
  notifyErrors?: boolean;
  /** Pi's compaction.keepRecentTokens; read from Pi's settings when omitted. */
  keepRecentTokens?: number;
}

/** Requests in a row a ready summary may fail to fit before it is dropped. */
export const MAX_MISSES = 3;

/** One session entry and the messages it contributes to the model request. */
export interface ProjectedEntry {
  entry: SessionEntry;
  messages: readonly unknown[];
}

/** Entries as passed by callers: raw session entries (Pi 0.84) or a projection (Pi 1.5). */
export type PiEntries = readonly (SessionEntry | ProjectedEntry)[];

type SessionView = {
  buildContextEntries(): SessionEntry[];
  buildSessionProjection?: () => { entries: readonly { sourceEntry: SessionEntry; messages: readonly unknown[] }[] };
};

/**
 * The conversation as Pi sends it to the model, entry by entry.
 *
 * Pi 1.5 builds requests from buildSessionProjection(): context edits applied,
 * an older compaction kept inside the newest retained range contributes
 * nothing, and a compaction entry contributes its system message and its
 * summary. Pi 0.84 has no projection; its context entries map one to one.
 */
export function piProjectedEntries(manager: unknown): ProjectedEntry[] {
  const view = manager as SessionView;
  if (typeof view.buildSessionProjection === "function") {
    return view.buildSessionProjection().entries.map((projected) => ({ entry: projected.sourceEntry, messages: projected.messages }));
  }
  return project(view.buildContextEntries());
}

function project(entries: PiEntries): ProjectedEntry[] {
  return entries.map((item) =>
    isProjected(item) ? item : { entry: item, messages: sessionEntryToContextMessages(item) as readonly unknown[] });
}

function isProjected(item: SessionEntry | ProjectedEntry): item is ProjectedEntry {
  return isRecord(item) && "entry" in item && Array.isArray((item as {messages?: unknown}).messages);
}

export function createCompactPiExtension(options: CompactPiOptions = {}) {
  return function compactPi(pi: ExtensionAPI): void {
    const injected = options.worker instanceof CompactWorkerClient ? options.worker : undefined;
    const host = new HostCompactPool(options.worker instanceof CompactWorkerClient ? undefined : options.worker);
    const compact = async (request: ContextRequest, ctx: ExtensionContext, signal?: AbortSignal) => {
      if (injected) return injected.compact(request, signal);
      return host.compact(request, await piHostBinding(ctx, pi), signal);
    };
    let warned = false;
    const log = journal("pi");
    const pending = new Map<string,{signature:string; artifactId:string|undefined; removed:number}>();
    let epoch = 0;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let automatic: { result: CompactResult; fingerprint: string; binding?: HostModelBinding } | undefined;
    const fingerprint = (ctx: ExtensionContext) => bindingKey([
      ctx.sessionManager.getSessionId(), ctx.model,
      piProjectedEntries(ctx.sessionManager).map((item) => [item.entry.id, item.messages]) as never,
    ]);
    const invalidate = () => {
      epoch++;
      if (timer) clearTimeout(timer);
      timer = undefined;
    };
    // /afuctx-status and /afuctx-dashboard, like the Claude Code and Codex commands.
    pi.registerCommand?.(STATUS_COMMAND, {
      description: "Show AFU context-compaction status for this session",
      handler: async (_args, ctx) => {
        ctx.ui.notify(await afuStatus("pi", ctx.sessionManager.getSessionId()), "info");
      },
    });
    pi.registerCommand?.(DASHBOARD_COMMAND, {
      description: "Open the AFU dashboard in the browser",
      handler: async (_args, ctx) => {
        ctx.ui.notify(await afuDashboard(), "info");
      },
    });
    pi.on("agent_start", invalidate);
    pi.on("session_before_switch", invalidate);
    pi.on("session_before_fork", invalidate);
    pi.on("session_before_tree", invalidate);
    pi.on("model_select", invalidate);

    // Ready summaries per Pi session. They replace the summarized prefix of the
    // very next model request (as the Codex/Claude Code gateway and DSH do),
    // whether or not Pi's own compaction later accepts them.
    const ready = new Map<string, PreparedSummary>();
    // Consecutive requests a ready summary did not fit; after MAX_MISSES it is
    // dropped so the next settled turn prepares one for the current history.
    const misses = new WeakMap<PreparedSummary, number>();
    // What the next model request carries, recorded when Pi builds it and
    // settled by the assistant message that answers it (request_receipt).
    const outgoing = new Map<string, {applied: boolean; artifactId?: string; removed?: number}>();
    const cacheSeen = new Set<string>();
    // A summary Pi committed from AFU stays in every later request until the
    // next compaction; those requests are the ones it made smaller.
    const committed = new Map<string, {artifactId?: string; removed: number}>();
    pi.on("context", async (event, ctx) => {
      // afuctx off: Pi sends its own requests unchanged.
      if (afuPaused("pi")) return undefined;
      const sid = ctx.sessionManager.getSessionId();
      const summary = ready.get(sid);
      const match = summary ? matchPreparedSummary(event.messages, summary) : undefined;
      const messages = match && "messages" in match ? match.messages : undefined;
      if (summary && match && "reason" in match) {
        const count = (misses.get(summary) ?? 0) + 1;
        misses.set(summary, count);
        // Structure only (positions, counts, a role); never message text.
        if (count === 1) log("summary_skipped", {session:sessionHash(sid), artifact_id:summary.artifactId, reason:match.reason,
          ...(match.anchor !== undefined ? {anchor_position:match.anchor} : {}),
          ...(match.unknown !== undefined ? {unknown_messages:match.unknown} : {}),
          ...(match.firstUnknownRole ? {first_unknown_role:match.firstUnknownRole} : {})});
        if (count >= MAX_MISSES) {
          ready.delete(sid);
          log("summary_discarded", {session:sessionHash(sid), artifact_id:summary.artifactId, reason:"unmatched"});
        }
      }
      if (!summary || !messages) {
        const carried = committed.get(sid);
        const first = event.messages[0] as {role?: string} | undefined;
        outgoing.set(sid, carried && first?.role === "compactionSummary"
          ? {applied:true, ...(carried.artifactId ? {artifactId:carried.artifactId} : {}), removed:carried.removed}
          : {applied:false});
        return undefined;
      }
      outgoing.set(sid, {applied:true, ...(summary.artifactId ? {artifactId:summary.artifactId} : {}), removed:summary.removedTokens});
      misses.delete(summary);
      log("summary_applied", {session:sessionHash(sid), artifact_id:summary.artifactId, phase:"host_request", removed_tokens_estimate:summary.removedTokens});
      return {messages: messages as ContextEvent["messages"]};
    });
    pi.on("message_end", async (event, ctx) => {
      const message = event.message as {role?: string; usage?: PiUsage; stopReason?: string};
      if (message.role !== "assistant") return;
      const sid = ctx.sessionManager.getSessionId();
      const sent = outgoing.get(sid);
      outgoing.delete(sid);
      if (!sent) return;
      const usage = message.usage ? piSummaryUsage(message.usage) : {};
      // Pi reports absent cache counters as zero. Once this session's provider
      // has reported a cache read, a zero is a real miss.
      if (usage.cache_usage_known) cacheSeen.add(sid);
      else if (cacheSeen.has(sid) && typeof usage.input_tokens === "number") Object.assign(usage, {cache_usage_known:true, cache_read_input_tokens:0});
      const ok = message.stopReason !== "error" && message.stopReason !== "aborted";
      log("request_receipt", {
        session:sessionHash(sid), applied:sent.applied, upstream_success:ok,
        ...(sent.artifactId ? {artifact_id:sent.artifactId} : {}),
        ...(sent.applied && sent.removed !== undefined ? {removed_tokens_estimate:sent.removed} : {}),
        ...(ok ? usage : {}),
      });
    });

    const report = (ctx: ExtensionContext, error: unknown): void => {
      if (ctx.signal?.aborted) return;
      // Pi's own compaction declining (its keep-recent window covers the whole
      // session) is not a model problem; the summary is still used per request.
      if (error instanceof Error && /Nothing to compact|Already compacted/.test(error.message)) return;
      log("adapter_error", {session:sessionHash(ctx.sessionManager.getSessionId()),reason:"host_model_unavailable_or_changed"});
      if (warned || options.notifyErrors === false) return;
      warned = true;
      const message = "host model unavailable or changed";
      ctx.ui.notify(`compact unavailable; Pi compaction remains active: ${message}`, "warning");
    };

    pi.on("agent_settled", async (_event, ctx) => {
      invalidate();
      if (afuPaused("pi")) return;
      const generation = epoch;
      // Context size as Pi itself measures it, for the dashboard's progress to the AFU trigger.
      let usage: ReturnType<ExtensionContext["getContextUsage"]>;
      try { usage = ctx.getContextUsage(); } catch { usage = undefined; }
      log("request_observed", {
        session:sessionHash(ctx.sessionManager.getSessionId()),phase:"host_turn_settled",
        ...(usage?.tokens == null ? {} : {estimated_input_tokens:usage.tokens}),
        ...afuTrigger(usage?.contextWindow),
      });
      const entries = piProjectedEntries(ctx.sessionManager);
      const visible = modelVisibleEntries(entries);
      const latest = visible.at(-1);
      if (latest === undefined) return;
      const request = piEntriesToRequest(entries, ctx, new Set([latest.entry.id]));
      if (request === undefined) return;
      try {
        const identity = fingerprint(ctx);
        const binding = injected ? undefined : await piHostBinding(ctx, pi);
        const prepare = () => injected ? injected.compact(request, ctx.signal) : host.compact(request, binding!, ctx.signal);
        const deadline = Date.now() + 630_000;
        const valid = () => generation === epoch && identity === fingerprint(ctx) && !ctx.signal?.aborted;
        const inspect = async (result: CompactResult): Promise<void> => {
          if (!valid()) return;
          if (piCompactionFromResult(visible, result, usage?.tokens ?? 0)) {
            const prepared = preparedSummary(visible, result);
            if (prepared) ready.set(ctx.sessionManager.getSessionId(), prepared);
            // Pi refuses to compact ("Nothing to compact") while its keep-recent
            // window covers the whole branch, and shows that as an error. The
            // summary is already used per request, so only commit when Pi can.
            if (!piCanCompact(ctx, visible, options.keepRecentTokens)) return;
            // The native compact API aborts an active turn. Invoke only while idle,
            // with no queued prompt, then revalidate again in the native hook.
            if (!ctx.isIdle?.() || ctx.hasPendingMessages?.() || automatic) return;
            if (binding && !await binding.current()) return;
            if (!valid() || !ctx.isIdle() || ctx.hasPendingMessages()) return;
            automatic = { result, fingerprint: identity, ...(binding ? { binding } : {}) };
            const clear = () => { automatic = undefined; };
            try { ctx.compact({ onComplete: clear, onError: error => { clear(); report(ctx, error); } }); }
            catch (error) { clear(); throw error; }
            return;
          }
          if (!["scheduled", "running"].includes(result.async_job.status) || Date.now() >= deadline) return;
          timer = setTimeout(() => {
            timer = undefined;
            if (!valid()) return;
            void prepare().then(inspect).catch(error => { if (valid()) report(ctx, error); });
          }, 500);
          timer.unref?.();
        };
        await inspect(await prepare());
        warned = false;
      } catch (error) {
        report(ctx, error);
      }
    });

    pi.on("session_before_compact", async (event, ctx) => {
      invalidate();
      if (afuPaused("pi")) return undefined;  // Pi's own compaction, unchanged.
      const started = performance.now();
      const entries = modelVisibleEntries(piProjectedEntries(ctx.sessionManager));
      const latest = entries.at(-1);
      if (latest === undefined) return;
      const requiredIds = new Set([latest.entry.id]);
      const request = piEntriesToRequest(entries, ctx, requiredIds);
      if (request === undefined) return;
      try {
        const prepared = automatic;
        // an automatically requested commit must never use a stale model,
        // session or history, nor fall back to an unrelated native summary.
        if (prepared && ((prepared.binding && !await prepared.binding.current()) ||
            prepared.fingerprint !== fingerprint(ctx) || event.signal.aborted)) return { cancel: true };
        const result = prepared?.result ?? await compact(request, ctx, event.signal);
        warned = false;
        const compaction = piCompactionFromResult(entries, result, event.preparation.tokensBefore);
        if (compaction) {
          const sid=sessionHash(ctx.sessionManager.getSessionId());
          const artifactId=observationId(result);
          const previous=pending.get(sid);
          if(previous?.artifactId && previous.artifactId!==artifactId)log("summary_discarded",{session:sid,artifact_id:previous.artifactId,reason:"superseded"});
          pending.set(sid,{signature:bindingKey([compaction.summary,compaction.firstKeptEntryId]),artifactId,removed:removedBy(entries,compaction.firstKeptEntryId,compaction.summary)});
          log("summary_handoff", {session:sid,artifact_id:artifactId});
        }
        return compaction === undefined ? (prepared ? { cancel: true } : undefined) : { compaction };
      } catch (error) {
        if (!event.signal.aborted) report(ctx, error);
        return automatic ? { cancel: true } : undefined;
      } finally {
        log("host_compaction_receipt",{session:sessionHash(ctx.sessionManager.getSessionId()),host_compaction_ms:performance.now()-started});
      }
    });

    pi.on("session_compact", async (event, ctx) => {
      // Pi's history now starts from its own compaction entry; the prepared
      // prefix can no longer match, so stop offering it.
      ready.delete(ctx.sessionManager.getSessionId());
      committed.delete(ctx.sessionManager.getSessionId());
      const sid=sessionHash(ctx.sessionManager.getSessionId());
      const handoff=pending.get(sid);
      if (event.fromExtension && handoff?.signature === bindingKey([event.compactionEntry.summary,event.compactionEntry.firstKeptEntryId])) {
        committed.set(ctx.sessionManager.getSessionId(), {...(handoff.artifactId ? {artifactId:handoff.artifactId} : {}), removed:handoff.removed});
        log("summary_applied", {session:sid,artifact_id:handoff.artifactId,phase:"host_commit",removed_tokens_estimate:handoff.removed});
      }
      else if (handoff) log("summary_discarded",{session:sid,artifact_id:handoff.artifactId,reason:"host_used_other_summary"});
      pending.delete(sid);
    });
    pi.on("session_compact_failed", async (_event,ctx) => {
      const sid=sessionHash(ctx.sessionManager.getSessionId());
      const handoff=pending.get(sid);
      if (pending.delete(sid)) {
        log("summary_discarded",{session:sid,artifact_id:handoff?.artifactId,reason:"host_commit_failed"});
        log("adapter_error",{session:sid,reason:"host_commit_failed"});
      }
    });
    pi.on("session_shutdown", async () => {
      invalidate();
      automatic = undefined;
      ready.clear();
      committed.clear();
      outgoing.clear();
      log("runtime_stopped");
      await host.close();
      await injected?.close();
    });
  };
}

/** Use the same provider runtime (including OAuth/custom headers) as Pi chat. */
export async function piHostBinding(ctx: ExtensionContext, pi?: ExtensionAPI): Promise<HostModelBinding> {
  const model = ctx.model;
  if (!model) throw new Error("No selected Pi model");
  if (!Number.isSafeInteger(model.contextWindow) || model.contextWindow <= 0) throw new Error("Pi model window unavailable");
  const identity = async () => {
    const selected = ctx.model;
    if (!selected) return "";
    const auth = await ctx.modelRegistry.getApiKeyAndHeaders(selected);
    if (!auth.ok) throw new Error("Pi authentication unavailable");
    return bindingKey([ctx.sessionManager.getSessionId(), selected, auth]);
  };
  const key = await identity();
  let usage: Record<string,unknown> = {};
  return {
    key,
    diagnostics: {host:"pi",session:sessionHash(ctx.sessionManager.getSessionId()),usage:()=>usage},
    contextWindow: model.contextWindow,
    current: async () => key === await identity(),
    complete: async (prompt, signal, ids) => {
      const entries = ids?.length ? modelVisibleEntries(piProjectedEntries(ctx.sessionManager)) : [];
      const selected = summaryPrefix(entries.map(item => ({id:item.entry.id, messages:convertToLlm(item.messages as never)})), ids, prompt);
      const definitions = pi?.getAllTools();
      const tools = pi?.getActiveTools().map(name => {
        const tool = definitions?.find(t => t.name === name);
        if (!tool) throw new Error("Active Pi tool unavailable");
        return {name:tool.name,description:tool.description,parameters:tool.parameters};
      });
      const response = await ctx.modelRegistry.complete(model, {
        ...(ids?.length ? {systemPrompt:ctx.getSystemPrompt(), ...(tools ? {tools} : {})} : {}),
        messages: [...selected.messages, { role: "user", content: selected.prompt, timestamp: Date.now() }],
      }, { signal, maxTokens: piSummaryMaxTokens(ctx, model), sessionId: ctx.sessionManager.getSessionId() });
      usage = piSummaryUsage(response.usage);
      const failure = (reason: string) => Object.assign(new Error("Pi summary incomplete"), {afuReason: reason});
      if (response.stopReason === "length") throw failure("summary_output_limit");
      if (response.stopReason === "error") throw failure("summary_provider_error");
      if (response.stopReason !== "stop") throw failure("summary_incomplete");
      if (response.content.some(b => b.type === "toolCall")) throw failure("summary_called_tool");
      return response.content.filter(b => b.type === "text").map(b => b.text).join("\n");
    },
  };
}

export function piEntriesToRequest(
  entries: PiEntries,
  ctx: ExtensionContext,
  requiredIds: ReadonlySet<string>,
): ContextRequest | undefined {
  const usage = ctx.getContextUsage();
  if (usage === undefined || usage.contextWindow <= 0) return undefined;
  const visible = modelVisibleEntries(entries);
  if (visible.length < 2) return undefined;
  const callGroups = toolCallGroups(visible);
  const items: ContextItem[] = visible.map((item) => {
    const entry = item.entry;
    // A compaction entry contributes its system message and its summary; the
    // summary is the conversation content to carry forward.
    const message = conversationMessage(item);
    if (message === undefined) throw new Error(`Pi entry ${entry.id} has no model-visible message`);
    const record = message as unknown as Record<string, unknown>;
    const role = typeof record.role === "string" ? record.role : "user";
    const callId = typeof record.toolCallId === "string" ? record.toolCallId : undefined;
    const atomicGroup = callId === undefined ? callGroups.entryGroups.get(entry.id) : callGroups.calls.get(callId);
    const content = record.content ?? (typeof record.summary === "string" ? record.summary : ("summary" in entry ? entry.summary : ""));
    return {
      schema_version: "1",
      id: entry.id,
      kind: entry.type === "compaction" ? "artifact" : piKind(role),
      content: normalizeContent(content as never),
      source: { schema_version: "1", provider: "pi.session", source_id: entry.id },
      required: requiredIds.has(entry.id),
      ...(atomicGroup === undefined ? {} : { atomic_group: atomicGroup }),
      metadata: {
        adapter: "pi",
        native_role: role,
        native_entry_type: entry.type,
      },
    };
  });
  return {
    schema_version: "1",
    session_id: ctx.sessionManager.getSessionId(),
    token_budget: usage.contextWindow,
    items,
    query: "",
    mode: "active",
    metadata: {
      adapter: "pi",
      // Pi's own measurement of the whole request; the worker follows it for the trigger.
      ...(Number.isSafeInteger(usage.tokens) && (usage.tokens as number) > 0 ? { host_context_tokens: usage.tokens as number } : {}),
      source_profile: {
        representation: "text",
        sequence_semantics: "append_only",
        atomic_unit: "turn",
        preserve_atomic_units: true,
        loss_tolerance: "low",
      },
      runtime_version: "0.84.4",
      query_aware: false,
    },
  };
}

export function piCompactionFromResult(
  entries: PiEntries,
  result: CompactResult,
  tokensBefore: number,
): PiCompactionResult<{ artifactId?: string; diagnostics: Record<string, JsonValue> }> | undefined {
  const artifact = findAppliedArtifact(result);
  if (artifact === undefined || typeof artifact.item.content !== "string") return undefined;
  const visible = modelVisibleEntries(entries);
  const visibleIds = visible.map((item) => item.entry.id);
  const start = coveredStart(visibleIds, artifact.replacedItemIds, visible);
  if (start < 0 || start + artifact.replacedItemIds.length >= visibleIds.length) return undefined;
  const firstKeptEntryId = visibleIds[start + artifact.replacedItemIds.length];
  if (firstKeptEntryId === undefined) return undefined;
  return {
    summary: artifact.item.content,
    firstKeptEntryId,
    tokensBefore,
    estimatedTokensAfter: result.usage.output_tokens,
    details: {
      ...(artifact.artifactId === undefined ? {} : { artifactId: artifact.artifactId }),
      diagnostics: result.diagnostics,
    },
  };
}

/**
 * Output budget for one summary, the way Pi sizes its own: 80% of
 * compaction.reserveTokens (16,384 by default, so 13,107), capped by the
 * model's maxTokens. Reasoning models spend part of it thinking; a fixed
 * 4,096 made long summaries stop at the limit and every retry fail.
 */
export function piSummaryMaxTokens(ctx: ExtensionContext, model: {maxTokens?: number}): number {
  let reserve = DEFAULT_COMPACTION_SETTINGS.reserveTokens;
  try {
    const value = SettingsManager.create(ctx.cwd, getAgentDir()).getCompactionReserveTokens();
    if (Number.isFinite(value) && value > 0) reserve = value;
  } catch { /* Pi's default */ }
  const budget = Math.max(4096, Math.floor(0.8 * reserve));
  return typeof model.maxTokens === "number" && model.maxTokens > 0 ? Math.min(budget, model.maxTokens) : budget;
}

/** Pi's compaction.keepRecentTokens for this project (Pi's own default when unset). */
function piKeepRecentTokens(ctx: ExtensionContext): number {
  try {
    const value = SettingsManager.create(ctx.cwd, getAgentDir()).getCompactionKeepRecentTokens();
    if (Number.isFinite(value) && value >= 0) return value;
  } catch { /* fall back to Pi's default */ }
  return DEFAULT_COMPACTION_SETTINGS.keepRecentTokens;
}

/**
 * Whether Pi's own compaction would accept a commit now: the messages after
 * the latest compaction must exceed keepRecentTokens (Pi's estimate), or Pi
 * reports "Nothing to compact (session too small)".
 */
export function piCanCompact(ctx: ExtensionContext, visible: PiEntries, keepRecent = piKeepRecentTokens(ctx)): boolean {
  let total = 0;
  for (const {entry, messages} of project(visible)) {
    if (entry.type === "compaction") { total = 0; continue; }
    for (const message of messages) total += estimateTokens(message as never);
  }
  return total > keepRecent;
}

export interface PreparedSummary {
  /** Identity of each conversation message the summary covers, in order (no text). */
  fingerprints: string[];
  /** Short hash of each covered message's content, same order (detects rewritten messages). */
  contents: string[];
  summary: string;
  artifactId?: string;
  removedTokens: number;
}

/** Why a ready summary was not applied to a request. */
export type SkipReason = "anchor_not_found" | "anchor_in_current_turn" | "low_overlap" | "content_changed";

export type ApplyResult =
  | { messages: unknown[]; unknown: number }
  | { reason: SkipReason; anchor?: number; unknown?: number; firstUnknownRole?: string };

/**
 * A message's identity in Pi's request: role, timestamp and tool call id.
 * Every Pi message carries a timestamp; parallel tool results can share one
 * millisecond, and their call id tells them apart. Nothing is written into
 * Pi's messages, which end up in the user's session file.
 */
export function piFingerprint(message: unknown): string {
  const m = (message ?? {}) as {role?: unknown; timestamp?: unknown; toolCallId?: unknown};
  return hash(JSON.stringify([m.role ?? null, m.timestamp ?? null, m.toolCallId ?? null])).slice(0, 24);
}

function contentHash(message: unknown): string {
  const m = (message ?? {}) as {content?: unknown; summary?: unknown};
  return hash(JSON.stringify(m.content ?? m.summary ?? null)).slice(0, 16);
}

function hash(text: string): string {
  return createHash("sha256").update(text).digest("hex");
}

/** A ready result that replaces a leading run of the given entries. */
export function preparedSummary(entries: PiEntries, result: CompactResult): PreparedSummary | undefined {
  const artifact = findAppliedArtifact(result);
  if (artifact === undefined || typeof artifact.item.content !== "string") return undefined;
  const visible = modelVisibleEntries(entries);
  const ids = visible.map((item) => item.entry.id);
  const start = coveredStart(ids, artifact.replacedItemIds, visible);
  if (start < 0 || start + artifact.replacedItemIds.length >= ids.length) return undefined;
  // Everything before the end of the covered range, without system messages:
  // Pi 1.5 drops them from the `context` view, and they are kept verbatim.
  const covered = visible.slice(0, start + artifact.replacedItemIds.length)
    .flatMap((item) => item.messages).filter((message) => !isSystemMessage(message));
  if (covered.length === 0) return undefined;
  const replaced = visible.slice(start, start + artifact.replacedItemIds.length).flatMap((item) => item.messages);
  const replacedChars = JSON.stringify(replaced).length;
  // Same id the summary_started/summary_ready events carry, so the dashboard links them.
  const artifactId = observationId(result) ?? artifact.artifactId;
  return {
    fingerprints: covered.map(piFingerprint),
    contents: covered.map(contentHash),
    summary: artifact.item.content,
    ...(artifactId === undefined ? {} : { artifactId }),
    removedTokens: Math.max(0, Math.round((replacedChars - artifact.item.content.length) / 4)),
  };
}

/**
 * Where a ready summary goes in this request, if anywhere.
 *
 * The summary covers the conversation up to an anchor (its last message). The
 * request is matched loosely: the anchor must be present and its content
 * unchanged; messages before it the summary does not know (inserted by Pi or
 * an extension, of a new kind) are replaced with the rest; messages it knows
 * that are gone (omitted by a context edit) do not matter. Three cases are
 * refused because they lose more than a few messages: the anchor is missing
 * (another branch, rewound history), the anchor is in the current turn (the
 * user's question would be removed), and most messages before the anchor are
 * unknown (the anchor matched by chance). The cut never separates a tool call
 * from its result: it moves back before the call.
 *
 * System messages stay where Pi expects them: those before the cut are kept,
 * in order, ahead of the summary.
 */
export function matchPreparedSummary(messages: readonly unknown[], ready: PreparedSummary): ApplyResult {
  const conversation: number[] = [];
  messages.forEach((message, index) => { if (!isSystemMessage(message)) conversation.push(index); });
  const prints = conversation.map((index) => piFingerprint(messages[index]));
  const anchorPrint = ready.fingerprints.at(-1);
  let anchor = -1;
  for (let k = prints.length - 1; k >= 0; k--) if (prints[k] === anchorPrint) { anchor = k; break; }
  if (anchor < 0) return { reason: "anchor_not_found" };
  if (contentHash(messages[conversation[anchor]!]) !== ready.contents.at(-1)) return { reason: "content_changed", anchor };
  // The user's current question must stay after the cut.
  const lastUser = prints.reduce((found, _p, k) => roleOf(messages[conversation[k]!]) === "user" ? k : found, -1);
  if (anchor >= prints.length - 1 || lastUser <= anchor) return { reason: "anchor_in_current_turn", anchor };
  // Most of what lies before the anchor must be what the summary covers.
  const known = new Map(ready.fingerprints.map((print, k) => [print, ready.contents[k]!]));
  let unknown = 0, firstUnknownRole: string | undefined;
  for (let k = 0; k < anchor; k++) {
    if (known.has(prints[k]!)) continue;
    unknown++;
    firstUnknownRole ??= roleOf(messages[conversation[k]!]);
  }
  if (unknown > Math.max(3, Math.floor(0.2 * anchor)) || unknown > anchor - unknown) {
    return { reason: "low_overlap", anchor, unknown, ...(firstUnknownRole ? { firstUnknownRole } : {}) };
  }
  // A known message whose content changed (a context edit rewrote it) is no
  // longer what the summary describes.
  for (let k = 0; k < anchor; k++) {
    const expected = known.get(prints[k]!);
    if (expected !== undefined && expected !== contentHash(messages[conversation[k]!])) return { reason: "content_changed", anchor };
  }
  // Never separate a tool call from its result.
  let cut = anchor + 1;
  cut = toolSafeCut(messages, conversation, cut);
  if (cut <= 0) return { reason: "anchor_in_current_turn", anchor };
  const end = conversation[cut - 1]! + 1;
  const first = messages[conversation[0]!] as {timestamp?: number} | undefined;
  return {
    unknown,
    messages: [
      ...messages.slice(0, end).filter(isSystemMessage),
      { role: "compactionSummary", summary: ready.summary, tokensBefore: ready.removedTokens, timestamp: first?.timestamp ?? Date.now() },
      ...messages.slice(end),
    ],
  };
}

/** Earlier cut (in conversation positions) so no tool result is kept without its call. */
function toolSafeCut(messages: readonly unknown[], conversation: readonly number[], cut: number): number {
  const callsBefore = (limit: number) => {
    const ids = new Set<string>();
    for (let k = 0; k < limit; k++) for (const id of toolCallIds(messages[conversation[k]!])) ids.add(id);
    return ids;
  };
  for (let guard = 0; guard < conversation.length && cut > 0; guard++) {
    const before = callsBefore(cut);
    // A result after the cut whose call is before it would lose its call.
    let moved = false;
    for (let k = cut; k < conversation.length; k++) {
      const result = messages[conversation[k]!] as {role?: string; toolCallId?: unknown};
      if (result.role === "toolResult" && typeof result.toolCallId === "string" && before.has(result.toolCallId)) {
        // Move the cut before the message that made this call.
        let owner = cut - 1;
        while (owner >= 0 && !toolCallIds(messages[conversation[owner]!]).includes(result.toolCallId)) owner--;
        cut = Math.max(0, owner);
        moved = true;
        break;
      }
    }
    if (!moved) return cut;
  }
  return cut;
}

function toolCallIds(message: unknown): string[] {
  const content = (message as {content?: unknown} | undefined)?.content;
  if (!Array.isArray(content)) return [];
  return content.flatMap((block) => isRecord(block) && block.type === "toolCall" && typeof block.id === "string" ? [block.id] : []);
}

function roleOf(message: unknown): string {
  const role = (message as {role?: unknown} | undefined)?.role;
  return typeof role === "string" ? role : "unknown";
}

/** The request with the summary applied, or undefined (see matchPreparedSummary). */
export function applyPreparedSummary(messages: readonly unknown[], ready: PreparedSummary): unknown[] | undefined {
  const result = matchPreparedSummary(messages, ready);
  return "messages" in result ? result.messages : undefined;
}

function isSystemMessage(message: unknown): boolean {
  return (message as {role?: string} | undefined)?.role === "system";
}

/** Tokens (Pi's estimate) the entries before firstKeptEntryId cost, minus the summary replacing them. */
function removedBy(entries: PiEntries, firstKeptEntryId: string, summary: string): number {
  let total = 0;
  for (const {entry, messages} of project(entries)) {
    if (entry.id === firstKeptEntryId) break;
    for (const message of messages) total += estimateTokens(message as never);
  }
  return Math.max(0, total - Math.ceil(summary.length / 4));
}

/**
 * Where the summarized range starts among the visible entries. Pi 1.x keeps
 * the system prompt as session entries (role "system") ahead of the
 * conversation; AFU never summarizes those, so a summary may start after them.
 * Returns -1 when the covered ids are not a contiguous run after that head.
 */
export function coveredStart(visibleIds: readonly string[], replaced: readonly string[], visible: PiEntries): number {
  if (replaced.length === 0) return -1;
  const projected = project(visible);
  let start = 0;
  while (start < projected.length && visibleIds[start] !== replaced[0] && isSystemEntry(projected[start]!)) start++;
  if (visibleIds[start] !== replaced[0]) return -1;
  for (let index = 0; index < replaced.length; index++) if (visibleIds[start + index] !== replaced[index]) return -1;
  return start;
}

function isSystemEntry(entry: ProjectedEntry): boolean {
  return entry.messages.every(isSystemMessage);
}

/** Entries that put at least one message into the model request. */
function modelVisibleEntries(entries: PiEntries): ProjectedEntry[] {
  return project(entries).filter((item) => item.messages.length > 0);
}

/** The message an entry contributes as conversation (a compaction's summary, not its system message). */
function conversationMessage(item: ProjectedEntry): unknown {
  return item.messages.find((message) => !isSystemMessage(message)) ?? item.messages[0];
}

function piKind(role: string): ContextItem["kind"] {
  if (role === "assistant") return "assistant";
  if (role === "toolResult" || role === "tool") return "tool";
  if (role === "system") return "system";
  return "user";
}

function toolCallGroups(entries: readonly ProjectedEntry[]): {
  calls: Map<string, string>;
  entryGroups: Map<string, string>;
} {
  const calls = new Map<string, string>();
  const entryGroups = new Map<string, string>();
  for (const item of entries) {
    const message = conversationMessage(item);
    if (!isRecord(message) || !Array.isArray(message.content)) continue;
    const callIds = message.content.flatMap((block: unknown) => {
      if (!isRecord(block) || block.type !== "toolCall" || typeof block.id !== "string") return [];
      return [block.id];
    });
    if (callIds.length === 0) continue;
    const group = `pi-tool-batch:${item.entry.id}`;
    entryGroups.set(item.entry.id, group);
    for (const callId of callIds) calls.set(callId, group);
  }
  return { calls, entryGroups };
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

export default createCompactPiExtension();

/** SDKs normalize absent cache fields to zero. Only positive counters prove observation.
 * Keep normalized zero unknown instead of inventing a measured cache miss.
 */
type PiUsage = {input:number; output:number; cacheRead:number; cacheWrite:number};
export function piSummaryUsage(u: PiUsage | undefined): Record<string,unknown> {
  if (!u) return {cache_usage_known:false};
  return {
    input_tokens:u.input + (u.cacheRead ?? 0) + (u.cacheWrite ?? 0), output_tokens:u.output,
    cache_usage_known:u.cacheRead > 0,
    ...(u.cacheRead > 0 ? {cache_read_input_tokens:u.cacheRead} : {}),
    ...(u.cacheWrite > 0 ? {cache_creation_input_tokens:u.cacheWrite} : {}),
  };
}
