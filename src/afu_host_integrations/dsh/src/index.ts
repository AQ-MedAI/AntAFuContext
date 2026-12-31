import type { Context } from "@deepseek-ai/cordis";
import type { Agent } from "@deepseek-ai/dsh-agent";
import type {
  CompactionResult as DshCompactionResult,
  CompactionTrigger,
} from "@deepseek-ai/dsh-compaction";
import {
  BasicCompactionEngine as BundledBasicCompactionEngine,
  type BasicCompactionConfig,
} from "@deepseek-ai/dsh-compaction-basic";
import {
  BlockAssembler as BundledBlockAssembler,
  createUserMessage as bundledCreateUserMessage,
} from "@deepseek-ai/dsh-llm";
import type { ContentBlock, Message, ToolSchema } from "@deepseek-ai/dsh-llm";
import {
  journal, sessionHash, afuTrigger, afuPaused, summaryPrefix, observationId,
  CompactWorkerClient,
  HostCompactPool, bindingKey, type HostModelBinding,
  estimateContentTokens,
  findAppliedArtifact,
  normalizeContent,
  type CompactResult,
  type ContextItem,
  type ContextRequest,
} from "afu-context-compact-runtime-client";

/**
 * The running DSH's own compaction engine and LLM helpers. AFU's provider
 * module (written at install time) resolves them from the host and publishes
 * them here before importing this adapter: the session format belongs to the
 * host release (DSH 0.2 rejects commits built by the 0.1 engine), so AFU must
 * extend the engine the host itself ships. Without a resolved host (e.g.
 * unit tests) the bundled packages are used.
 */
interface DshHostModules {
  version?: string;
  BasicCompactionEngine?: typeof BundledBasicCompactionEngine;
  BlockAssembler?: typeof BundledBlockAssembler;
  createUserMessage?: typeof bundledCreateUserMessage;
}
const host = (globalThis as { __afuDshHost?: DshHostModules }).__afuDshHost;
const nativeModules = typeof host?.BasicCompactionEngine === "function"
  && host.BasicCompactionEngine.prototype != null
  && typeof host.BlockAssembler === "function" && typeof host.createUserMessage === "function"
  ? {
      version: host.version || "unknown",
      BasicCompactionEngine: host.BasicCompactionEngine,
      BlockAssembler: host.BlockAssembler,
      createUserMessage: host.createUserMessage,
    }
  : undefined;
const hostModules = nativeModules ?? {
  version: "0.2.2-rc.1",
  BasicCompactionEngine: BundledBasicCompactionEngine,
  BlockAssembler: BundledBlockAssembler,
  createUserMessage: bundledCreateUserMessage,
};
const { BasicCompactionEngine, BlockAssembler, createUserMessage } = hostModules;

type DshSession = Agent["session"];
type DshSessionSeq = DshSession["surface"]["nodes"][number];
type CompactClient = Pick<CompactWorkerClient, "compact">;

export interface DshPreparedRange {
  start: DshSessionSeq;
  end: DshSessionSeq;
}

interface SummarizationInput {
  readonly system?: string;
  readonly tools?: readonly ToolSchema[];
  readonly messages: readonly Message[];
}

interface SummaryResult {
  summary: ContentBlock[];
  provider: string;
  model: string;
  rawOutput?: ContentBlock[];
}

/**
 * DSH-native compaction provider. Idle turns prepare Compact Artifacts off-path;
 * the next pre-step commits only exact, still-contiguous coverage through DSH's
 * native transaction. Missing or stale Artifacts keep DSH's default policy.
 */
export class CompactDshEngine extends BasicCompactionEngine {
  private readonly log = journal("dsh");
  private readonly handed = new WeakMap<Agent,{id:string|undefined}>();
  private handoff(agent: Agent, result: CompactResult): void {
    const id=observationId(result);
    const previous=this.handed.get(agent);
    // A retried or manual compactRegion hands off again; the earlier summary
    // was superseded rather than silently dropped.
    if (previous && previous.id !== id) this.log("summary_discarded",{session:sessionHash(agent.session.id),artifact_id:previous.id,reason:"superseded"});
    this.handed.set(agent,{id});
    this.log("summary_handoff",{session:sessionHash(agent.session.id),artifact_id:id});
  }
  private finishHandoff(agent: Agent, committed: boolean, result?: DshCompactionResult | null): void {
    const handoff=this.handed.get(agent);
    if (!handoff) return;
    if (committed) this.handoffCommitted.add(agent);
    this.handed.delete(agent);
    const removed = committed && result ? dshRemovedTokens(result) : undefined;
    if (committed) this.carried.set(agent.session.id, {artifactId:handoff.id, ...(removed === undefined ? {} : {removed})});
    this.log(committed?"summary_applied":"summary_discarded",{session:sessionHash(agent.session.id),artifact_id:handoff.id,...(committed?{phase:"host_commit",...(removed === undefined ? {} : {removed_tokens_estimate:removed})}:{reason:"host_commit_failed"})});
  }
  /** Agents whose current compaction committed an AFU summary. */
  private readonly handoffCommitted = new WeakSet<Agent>();
  /** Per DSH session: the AFU summary its current surface starts from. */
  private readonly carried = new Map<string,{artifactId:string|undefined; removed?:number}>();
  private readonly cacheSeen = new Set<string>();
  private readonly host = new HostCompactPool();
  private readonly bindings = new Map<string, HostModelBinding>();
  private readonly compactClient: CompactClient;
  private generation = 0;
  private readonly idlePrecomputer: DshIdlePrecomputer;
  private readonly selectedResults = new Map<string, CompactResult>();

  constructor(ctx: Context, config: BasicCompactionConfig = {}) {
    super(ctx, { ...config, summarizationProvider: "", summarizationModel: "" });
    this.compactClient = { compact: (request, signal) => {
      const binding = this.bindings.get(String(request.session_id));
      if (!binding) throw new Error("No DSH model binding");
      return this.host.compact(request, binding, signal);
    } };
    ctx.on("llm/adapters-updated", () => { this.generation++; });
    // One receipt per model call, from the usage DSH records with each
    // assistant message: provider counts, cache reads, and whether the
    // request was built on an AFU summary.
    ctx.on("session/event", (session, raw) => {
      const event = raw as unknown as {type?: string; data?: {usage?: DshUsage}};
      // Any compaction replaces the surface; an AFU commit sets it again
      // right after (finishHandoff), a native one leaves it cleared.
      if (event?.type === "compaction/end") this.carried.delete(session.id);
      if (event?.type !== "assistant/message" || !event.data?.usage) return;
      const carried = this.carried.get(session.id);
      const usage = dshUsage(event.data.usage, this.cacheSeen, session.id);
      this.log("request_receipt",{session:sessionHash(session.id),applied:carried!==undefined,upstream_success:true,
        ...(carried?.artifactId ? {artifact_id:carried.artifactId} : {}),
        ...(carried?.removed === undefined ? {} : {removed_tokens_estimate:carried.removed}),
        ...usage});
    });
    this.idlePrecomputer = new DshIdlePrecomputer(this.compactClient, (sessionId, error) => {
      this.log("adapter_error",{session:sessionHash(sessionId),reason:"idle_preparation_unavailable"});
      ctx.logger.warn(
        "compact idle preparation unavailable; native compaction remains active",
      );
    });
    ctx.on("agent/status", async ({ agent, status }) => {
      if (status !== "idle" || afuPaused("dsh")) return;
      // Context size as DSH's own token meter prices it, plus the AFU trigger for the routed model.
      let tokens: number | undefined, window: number | undefined;
      tokens = dshContextTokens(ctx, agent);
      try { window = (await dshHostBinding(ctx, agent, () => this.generation, this.summaryMaxTokens(agent))).contextWindow; } catch { window = undefined; }
      this.log("request_observed",{session:sessionHash(agent.session.id),phase:"host_turn_idle",
        ...(tokens === undefined ? {} : {estimated_input_tokens:tokens}), ...afuTrigger(window)});
      try {
        const request = await this.boundRequest(agent, agent.session.deriveMessages(), "sync");
        this.idlePrecomputer.schedule(request);
      } catch { ctx.logger.warn("compact host model unavailable; native compaction remains active"); }
    });
    ctx.effect(() => async () => {
      // DSH creates and disposes an engine for every agent scope (the web app
      // does so per request); the process lives on. runtime_stopped is logged
      // once, when the process exits (see telemetry.journal).
      // Stop scheduling first so jobs cancelled by shutdown are not reported
      // as preparation failures, then stop the host and let them settle.
      this.idlePrecomputer.stop();
      await this.host.close();
      await this.idlePrecomputer.close();
      this.bindings.clear();
    }, "afuContext.compact.workerClose");
  }

  /**
   * Output budget for one summary: the maxTokens DSH's own compaction uses for
   * this model (a modelPolicies entry, else the engine's, 65,536 by default).
   * Reasoning models spend part of it thinking; a fixed 4,096 cut long
   * summaries off at the limit.
   */
  private summaryMaxTokens(agent: Agent): number {
    const config = (this as unknown as {config?: {maxTokens?: number; modelPolicies?: readonly {provider?: string; model?: string; maxTokens?: number}[]}}).config;
    const target = dshRoute(agent);
    const policy = config?.modelPolicies?.find(p => p.provider === target.provider && p.model === target.model);
    const value = policy?.maxTokens ?? config?.maxTokens;
    return Number.isSafeInteger(value) && (value as number) > 0 ? value as number : 65_536;
  }

  private async boundRequest(agent: Agent, messages: readonly Message[], mode: "active" | "sync"): Promise<ContextRequest> {
    const binding = await dshHostBinding(this.ctx, agent, () => this.generation, this.summaryMaxTokens(agent));
    for (const [key, old] of this.bindings) {
      if (!await old.current()) {
        this.bindings.delete(key);
        this.idlePrecomputer.forget(key);
      }
    }
    if (!this.bindings.has(binding.key) && this.bindings.size >= 16) throw new Error("DSH binding limit reached");
    this.bindings.set(binding.key, binding);
    const request = dshMessagesToRequest(messages, binding.key, mode, binding.contextWindow);
    const tokens = dshContextTokens(this.ctx, agent);
    if (tokens === undefined && !dshHasMeter(this.ctx)) this.noteUnmeasured(agent);
    return tokens === undefined ? request : { ...request, metadata: { ...request.metadata, host_context_tokens: tokens } };
  }

  /** Sessions already reported as running without DSH's token meter. */
  private readonly unmeasured = new Set<string>();
  private noteUnmeasured(agent: Agent): void {
    if (this.unmeasured.has(agent.session.id)) return;
    this.unmeasured.add(agent.session.id);
    if (this.unmeasured.size > 256) this.unmeasured.delete(this.unmeasured.values().next().value!);
    // The trigger then follows AFU's own count of the text (see compression.py).
    this.log("host_measure_unavailable", {session: sessionHash(agent.session.id)});
  }

  override async compactIfNeeded(agent: Agent, trigger: CompactionTrigger, signal: AbortSignal): Promise<DshCompactionResult | null> {
    // afuctx off: DSH's own compaction, unchanged.
    if (afuPaused("dsh")) return super.compactIfNeeded(agent, trigger, signal);
    const started=performance.now();
    this.handoffCommitted.delete(agent);
    try {
      const result = await this.compactObserved(agent,trigger,signal);
      // A compaction DSH made with its own summarizer (AFU had no usable
      // summary, on any path): record it, so a failed AFU attempt is not
      // the session's last word.
      if (result && !this.handoffCommitted.has(agent)) {
        this.carried.delete(agent.session.id);
        const removed = dshRemovedTokens(result);
        this.log("host_native_compaction",{session:sessionHash(agent.session.id),...(removed === undefined ? {} : {removed_tokens_estimate:removed})});
      }
      return result;
    }
    finally {
      this.finishHandoff(agent,false);
      this.log("host_compaction_receipt",{session:sessionHash(agent.session.id),host_compaction_ms:performance.now()-started});
    }
  }

  private async compactObserved(
    agent: Agent,
    trigger: CompactionTrigger,
    signal: AbortSignal,
  ): Promise<DshCompactionResult | null> {
    let request: ContextRequest;
    try { request = await this.boundRequest(agent, agent.session.deriveMessages(), "active"); }
    catch { return super.compactIfNeeded(agent, trigger, signal); }
    this.handed.delete(agent);
    const sessionId = String(request.session_id);
    const prepared = this.idlePrecomputer.latest(sessionId);
    const range = prepared === undefined
      ? undefined
      : dshPreparedRange(agent.session, request, prepared);

    if (range !== undefined && prepared !== undefined) {
      this.selectedResults.set(sessionId, prepared);
      try {
        const result = await this.compactRegion(range.start, range.end, agent, signal);
        this.finishHandoff(agent,true,result);
        return result;
      } catch (error) {
        signal.throwIfAborted();
        this.ctx.logger.warn(
          "compact artifact unavailable; using DSH compaction policy",
        );
      } finally {
        this.selectedResults.delete(sessionId);
      }
    }

    this.finishHandoff(agent,false);
    try {
      const result = await super.compactIfNeeded(agent, trigger, signal);
      if (result) this.finishHandoff(agent,true,result);
      return result;
    } finally {this.finishHandoff(agent,false);}
  }

  protected override async summarize(
    input: SummarizationInput,
    agent: Agent,
    signal?: AbortSignal,
  ): Promise<SummaryResult> {
    if (afuPaused("dsh")) return super.summarize(input, agent, signal);
    let request: ContextRequest;
    try { request = await this.boundRequest(agent, input.messages, "sync"); }
    catch {
      // Model window unknown or binding limit reached: DSH's own summarizer
      // must still run (this path is also used by manual compactNow).
      signal?.throwIfAborted();
      return super.summarize(input, agent, signal);
    }
    const sessionId = String(request.session_id);
    const target = dshRoute(agent);
    const prepared = this.selectedResults.get(sessionId) ?? this.idlePrecomputer.latest(sessionId);
    const preparedSummary = prepared === undefined
      ? undefined
      : dshSummaryFromResult(request, prepared);
    if (preparedSummary !== undefined) {
      this.handoff(agent,prepared!);
      return { ...preparedSummary, provider: target.provider!, model: target.model! };
    }
    if (prepared !== undefined) {
      // Previously only slower; now visible: the advance summary did not fit.
      const artifact = findAppliedArtifact(prepared);
      this.log("summary_skipped", {session:sessionHash(agent.session.id), reason:"host_prepared_unused",
        ...(observationId(prepared) ?? artifact?.artifactId ? {artifact_id:observationId(prepared) ?? artifact?.artifactId} : {})});
    }

    try {
      const result = await this.compactClient.compact(request, signal);
      const summary = dshSummaryFromResult(request, result);
      if (summary !== undefined) {
        this.handoff(agent,result);
        return { ...summary, provider: target.provider!, model: target.model! };
      }
    } catch (error) {
      signal?.throwIfAborted();
      this.ctx.logger.warn(
        "compact worker unavailable; using DSH summarizer",
      );
    }
    return super.summarize(input, agent, signal);
  }
}

/** Resolve the host's route; credentials and provider middleware stay in ctx.llm. */
const dshRoutes = new WeakMap<Agent, { options: string; header: string; target: { provider?: string; model?: string } }>();
function dshRoute(agent: Agent): { provider?: string; model?: string } {
  const latest = agent.session.requestHeader()?.config;
  const options = { ...(agent.options.provider ? {provider: agent.options.provider} : {}), ...(agent.options.model ? {model: agent.options.model} : {}) };
  const optionsKey = bindingKey(options), headerKey = bindingKey(latest);
  const previous = dshRoutes.get(agent);
  const target = !previous || previous.header !== headerKey
    ? (latest ? {provider: latest.provider, model: latest.model} : options)
    : previous.options !== optionsKey ? options : previous.target;
  dshRoutes.set(agent, {options: optionsKey, header: headerKey, target});
  return target;
}
export async function dshHostBinding(ctx: Context, agent: Agent, generation: () => number, summaryMaxTokens = 65_536): Promise<HostModelBinding> {
  const route = () => dshRoute(agent);
  const target = route();
  if (!target.provider || !target.model) throw new Error("No selected DSH model");
  const windowFor = async (selected: typeof target) => {
    if (!selected.provider || !selected.model) throw new Error("DSH model unavailable");
    const info = await ctx.llm.resolveModelInfo(selected.provider, selected.model);
    outputCap = info.defaultMaxTokens;
    const window = info.context?.contextWindow;
    if (!Number.isSafeInteger(window) || !window || window <= 0) throw new Error("DSH model window unavailable");
    return window;
  };
  let outputCap: number | undefined;
  const epoch = generation();
  const contextWindow = await windowFor(target);
  const key = bindingKey([agent.session.id, target, epoch, contextWindow]);
  let usage: Record<string,unknown> = {};
  return {
    key,
    diagnostics: {host:"dsh",session:sessionHash(agent.session.id),usage:()=>usage},
    contextWindow,
    current: async () => {
      const selected = route();
      if (generation() !== epoch || bindingKey(selected) !== bindingKey(target)) return false;
      const window = await windowFor(selected);
      return generation() === epoch && bindingKey(route()) === bindingKey(target) && window === contextWindow;
    },
    complete: async (prompt, signal, ids) => {
      const header = agent.session.requestHeader();
      const selected = summaryPrefix((ids?.length ? agent.session.deriveMessages() : []).map(message=>({id:String(message.id),messages:[message]})), ids, prompt);
      const assembler = new BlockAssembler();
      let finished = false;
      for await (const chunk of ctx.llm.stream({
        provider: target.provider!, model: target.model!,
        ...(ids?.length ? {...(header?.system === undefined ? {} : {system:header.system}), ...(header?.tools === undefined ? {} : {tools:[...header.tools]})} : {}),
        messages: [...selected.messages, createUserMessage({ content: [{ type: "text", text: selected.prompt }], source: { kind: "user" } })],
        maxTokens: Number.isSafeInteger(outputCap) && (outputCap as number) > 0 ? Math.min(summaryMaxTokens, outputCap as number) : summaryMaxTokens,
        purpose: "compaction", sessionId: agent.session.id, signal,
      })) { if (chunk.type === "finish") finished = true; assembler.push(chunk); }
      const u=assembler.usage;
      usage = u ? {input_tokens:u.inputTokens,output_tokens:u.outputTokens,cache_read_input_tokens:u.cacheReadTokens,cache_creation_input_tokens:u.cacheWriteTokens,cache_usage_known:u.cacheReadTokens!==undefined} : {};
      const failure = (reason: string) => Object.assign(new Error("DSH summary incomplete"), {afuReason: reason});
      if (!finished) throw failure("summary_incomplete");
      if (assembler.finish.kind === "max-tokens") throw failure("summary_output_limit");
      if (assembler.finish.kind === "error" || assembler.finish.kind === "aborted") {
        // Fixed codes only: the provider's failure text is never logged.
        const code = (assembler.finish as {failure?: {code?: unknown}}).failure?.code;
        throw failure(assembler.finish.kind === "aborted" ? "summary_cancelled"
          : code === "CONTEXT_WINDOW_EXCEEDED" ? "summary_context_exceeded"
          : code === "RATE_LIMIT" ? "summary_rate_limited" : "summary_provider_error");
      }
      if (assembler.finish.kind !== "stop") throw failure("summary_incomplete");
      const blocks = assembler.blocks();
      if (blocks.some(b => b.type === "tool-call")) throw failure("summary_called_tool");
      return blocks.filter(b => b.type === "text").map(b => b.text).join("\n");
    },
  };
}

type DshUsage = {inputTokens?: number; outputTokens?: number; cacheReadTokens?: number; cacheWriteTokens?: number};

/** DSH usage counts are disjoint (inputTokens is uncached input); total input includes cache. */
export function dshUsage(u: DshUsage, cacheSeen: Set<string>, sessionId: string): Record<string, unknown> {
  const read = Number.isFinite(u.cacheReadTokens) ? u.cacheReadTokens as number : undefined;
  const write = Number.isFinite(u.cacheWriteTokens) ? u.cacheWriteTokens as number : 0;
  if (!Number.isFinite(u.inputTokens)) return {};
  if (read !== undefined && read > 0) cacheSeen.add(sessionId);
  const known = read !== undefined && (read > 0 || cacheSeen.has(sessionId));
  return {
    input_tokens:(u.inputTokens as number) + (read ?? 0) + write,
    ...(Number.isFinite(u.outputTokens) ? {output_tokens:u.outputTokens} : {}),
    cache_usage_known:known,
    ...(known ? {cache_read_input_tokens:read} : {}),
    ...(write > 0 ? {cache_creation_input_tokens:write} : {}),
  };
}

/** Tokens the committed summary took out of every following request. */
function dshRemovedTokens(result: DshCompactionResult): number | undefined {
  const shadowed = (result as {shadowedTokenCount?: number}).shadowedTokenCount;
  if (!Number.isFinite(shadowed)) return undefined;
  const text = result.summary.map(b => b.type === "text" ? b.text : "").join("");
  return Math.max(0, (shadowed as number) - Math.ceil(text.length / 4));
}

/** Whether this DSH mounts a token meter at all (it reads 0 before a session's first request). */
function dshHasMeter(ctx: Context): boolean {
  try { return typeof (ctx as unknown as {tokenMeter?: {measure?: unknown}}).tokenMeter?.measure === "function"; } catch { return false; }
}

/** DSH's own token meter (the measure its native compaction uses), if available. */
function dshContextTokens(ctx: Context, agent: Agent): number | undefined {
  try {
    const meter = (ctx as unknown as {tokenMeter?: {measure(session: DshSession): {totalTokens: number}}}).tokenMeter;
    const tokens = meter?.measure(agent.session).totalTokens;
    return Number.isSafeInteger(tokens) && (tokens as number) > 0 ? tokens : undefined;
  } catch { return undefined; }
}

export function dshMessagesToRequest(
  messages: readonly Message[],
  sessionId: string,
  mode: "active" | "sync" = "active",
  contextWindow?: number,
): ContextRequest {
  const groups = toolCallGroups(messages);
  const items: ContextItem[] = messages.map((message) => {
    const content = normalizeContent(message.content);
    // Older sessions embedded tool results in a user message.
    const legacyResult = (message.content as readonly { type: string; toolCallId?: string }[])
      .find(block => block.type === "tool-result");
    const resultId = message.role === "tool" ? message.toolCallId : legacyResult?.toolCallId;
    const atomicGroup = resultId !== undefined
      ? groups.calls.get(String(resultId))
      : groups.messageGroups.get(String(message.id));
    return {
      schema_version: "1",
      id: String(message.id),
      kind: resultId === undefined ? dshKind(message.role) : "tool",
      content,
      source: { schema_version: "1", provider: "dsh.surface", source_id: String(message.id) },
      token_count: estimateContentTokens(content),
      ...(atomicGroup === undefined ? {} : { atomic_group: atomicGroup }),
      metadata: {
        adapter: "dsh",
        native_role: message.role,
      },
    };
  });
  const estimatedTokens = items.reduce((total, item) => total + (item.token_count ?? 0), 0);
  return {
    schema_version: "1",
    session_id: sessionId,
    // The model's window when known: the trigger is min(budget, window *
    // ratio), so a budget equal to the estimate would make it the trigger.
    token_budget: Number.isSafeInteger(contextWindow) && (contextWindow as number) > 0 ? contextWindow as number : Math.max(20_000, estimatedTokens),
    items,
    query: "",
    mode,
    metadata: {
      adapter: "dsh",
      source_profile: {
        representation: "text",
        sequence_semantics: "append_only",
        atomic_unit: "turn",
        preserve_atomic_units: true,
        loss_tolerance: "low",
      },
      runtime_version: hostModules.version,
      query_aware: false,
      host_owns_compaction_transaction: true,
    },
  };
}

/**
 * Where a prepared summary's coverage lies in a request, matched loosely.
 *
 * DSH messages have stable ids. The summary's last covered id is the anchor
 * and must be present; the region runs from the first covered id found to the
 * anchor. Items inside it the summary does not know (inserted by DSH or a
 * plugin) are replaced with the rest, as long as they are few; covered ids
 * that are gone do not matter. System items are context, never coverage.
 */
export function dshLooseCover(
  items: readonly ContextItem[],
  replacedIds: readonly string[],
): { start: number; end: number; unknown: number } | { reason: "anchor_not_found" | "low_overlap" } {
  const anchor = replacedIds.at(-1);
  let end = -1;
  for (let k = items.length - 1; k >= 0; k--) if (items[k]!.id === anchor) { end = k; break; }
  if (anchor === undefined || end < 0) return { reason: "anchor_not_found" };
  const known = new Set(replacedIds);
  const start = items.findIndex((item) => known.has(item.id));
  // Covered ids out of their recorded order, or after the anchor: not the
  // history it summarized.
  for (let k = end + 1; k < items.length; k++) if (known.has(items[k]!.id)) return { reason: "anchor_not_found" };
  const order = new Map(replacedIds.map((id, k) => [id, k]));
  let last = -1;
  for (let k = start; k <= end; k++) {
    const position = order.get(items[k]!.id);
    if (position === undefined) continue;
    if (position < last) return { reason: "anchor_not_found" };
    last = position;
  }
  let unknown = 0, found = 0;
  for (let k = start; k <= end; k++) {
    if (items[k]!.kind === "system") continue;
    if (known.has(items[k]!.id)) found++; else unknown++;
  }
  if (unknown > Math.max(3, Math.floor(0.2 * (unknown + found))) || unknown > found) return { reason: "low_overlap" };
  return { start, end, unknown };
}

/**
 * Resolve a prepared Artifact to the DSH surface span it covers (loosely; see
 * dshLooseCover). Anything that cannot be located is rejected without mutation.
 */
export function dshPreparedRange(
  session: DshSession,
  request: ContextRequest,
  result: CompactResult,
): DshPreparedRange | undefined {
  const artifact = findAppliedArtifact(result);
  if (artifact === undefined) return undefined;
  const cover = dshLooseCover(request.items, artifact.replacedItemIds);
  if ("reason" in cover) return undefined;
  const startId = request.items[cover.start]!.id;
  const endId = request.items[cover.end]!.id;

  const seqByMessageId = new Map<string, DshSessionSeq>();
  for (const seq of session.surface.nodes) {
    const event = session.eventAt(seq);
    if (event === undefined) return undefined;
    const message = session.deriveEventMessage(event);
    if (message !== null) seqByMessageId.set(String(message.id), seq);
  }
  const start = seqByMessageId.get(startId);
  const end = seqByMessageId.get(endId);
  return start === undefined || end === undefined ? undefined : { start, end };
}

/**
 * A DSH summary when one Artifact covers the region DSH selected (loosely):
 * its anchor must be the region's last conversation item, so nothing DSH
 * keeps after the region is described or lost; a few unknown items inside the
 * region are summarized away with it.
 */
export function dshSummaryFromResult(
  request: ContextRequest,
  result: CompactResult,
): SummaryResult | undefined {
  const artifact = findAppliedArtifact(result);
  if (artifact === undefined || typeof artifact.item.content !== "string") return undefined;
  const conversation = request.items.filter((item) => item.kind !== "system");
  if (conversation.at(-1)?.id !== artifact.replacedItemIds.at(-1)) return undefined;
  // DSH 0.2 replays the system head in front of the region it summarizes;
  // the summary replaces only the region, so system messages are context.
  const known = new Set(artifact.replacedItemIds);
  const unknown = conversation.filter((item) => !known.has(item.id)).length;
  if (unknown > Math.max(3, Math.floor(0.2 * conversation.length)) || unknown > conversation.length - unknown) return undefined;
  const summary: ContentBlock[] = [{ type: "text", text: artifact.item.content }];
  return {
    summary,
    rawOutput: summary,
    provider: "afu_context.compact",
    model: "worker",
  };
}

/** Serializes background preparation per session and keeps only completed results. */
export class DshIdlePrecomputer {
  private readonly pending = new Map<string, ContextRequest>();
  private readonly running = new Map<string, Promise<void>>();
  private readonly completed = new Map<string, CompactResult>();
  private closed = false;

  constructor(
    private readonly client: CompactClient,
    private readonly onError: (sessionId: string, error: unknown) => void = () => undefined,
  ) {}

  schedule(request: ContextRequest): void {
    if (this.closed || request.session_id === null || request.session_id === undefined) return;
    const sessionId = request.session_id;
    this.pending.set(sessionId, structuredClone({ ...request, mode: "sync" }));
    if (!this.running.has(sessionId)) this.start(sessionId);
  }

  forget(sessionId: string): void {
    this.pending.delete(sessionId);
    this.completed.delete(sessionId);
  }

  latest(sessionId: string): CompactResult | undefined {
    return this.completed.get(sessionId);
  }

  async drain(): Promise<void> {
    while (this.running.size > 0) {
      await Promise.all(this.running.values());
    }
  }

  /** Stop accepting work; in-flight failures after this are expected. */
  stop(): void {
    this.closed = true;
    this.pending.clear();
  }

  async close(): Promise<void> {
    this.stop();
    await this.drain();
  }

  private start(sessionId: string): void {
    const task = this.run(sessionId).finally(() => {
      if (this.running.get(sessionId) === task) this.running.delete(sessionId);
      if (!this.closed && this.pending.has(sessionId)) this.start(sessionId);
    });
    this.running.set(sessionId, task);
  }

  private async run(sessionId: string): Promise<void> {
    while (!this.closed) {
      const request = this.pending.get(sessionId);
      if (request === undefined) return;
      this.pending.delete(sessionId);
      try {
        const result = await this.client.compact(request);
        if (findAppliedArtifact(result) === undefined) this.completed.delete(sessionId);
        else this.completed.set(sessionId, result);
      } catch (error) {
        if (!this.closed) this.onError(sessionId, error);
      }
    }
  }
}

function dshKind(role: Message["role"]): ContextItem["kind"] {
  if (role === "assistant") return "assistant";
  if (role === "system") return "system";
  return "user";
}

function toolCallGroups(messages: readonly Message[]): {
  calls: Map<string, string>;
  messageGroups: Map<string, string>;
} {
  const calls = new Map<string, string>();
  const messageGroups = new Map<string, string>();
  for (const message of messages) {
    const callIds = message.content.flatMap((block) =>
      block.type === "tool-call" ? [String(block.id)] : [],
    );
    if (callIds.length === 0) continue;
    const group = `dsh-tool-batch:${String(message.id)}`;
    messageGroups.set(String(message.id), group);
    for (const callId of callIds) calls.set(callId, group);
  }
  return { calls, messageGroups };
}

/** Keep the host's own provider if its compaction contract has changed. */
function dshProvider() {
  const native = host?.BasicCompactionEngine;
  if (typeof native !== "function") return CompactDshEngine;
  const hasMethods = (prototype: object | undefined, names: string[]) =>
    prototype != null && names.every(name => typeof Reflect.get(prototype, name) === "function");
  if (nativeModules
    && hasMethods(native.prototype, ["compactIfNeeded", "compactRegion", "summarize"])
    && hasMethods(nativeModules.BlockAssembler.prototype, ["push", "blocks"])) {
    return CompactDshEngine;
  }
  process.stderr.write("AFU: required DSH hooks unavailable, using native compaction.\n");
  return native;
}

export default dshProvider();
