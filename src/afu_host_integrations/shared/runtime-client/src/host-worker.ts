import { journal } from "./telemetry.js";
import { createServer, type Server } from "node:http";
import { createHash, randomBytes } from "node:crypto";
import { CompactWorkerClient, workerOptionsFromEnv, type WorkerClientOptions } from "./index.js";
import type { ContextRequest, CompactResult } from "./protocol.js";

export interface HostModelBinding {
  key: string;
  diagnostics?: { host: "pi"|"dsh"; session: string; usage?: () => Record<string, unknown> };
  contextWindow?: number;
  complete(prompt: string, signal: AbortSignal, sourceItemIds?: readonly string[]): Promise<string>;
  current(): Promise<boolean> | boolean;
}
export function bindingKey(value: unknown): string {
  return createHash("sha256").update((JSON.stringify(value) ?? "null")).digest("hex");
}

/** Private in-process callback: provider credentials stay inside the host. */
export class HostCompactPool {
  private server?: Server;
  private starting?: Promise<void>;
  private base = "";
  private readonly capability = randomBytes(32).toString("hex");
  private readonly entries = new Map<string, { binding: HostModelBinding; client: CompactWorkerClient }>();
  private readonly controllers = new Set<AbortController>();
  private closed = false;
  constructor(private readonly options: WorkerClientOptions = workerOptionsFromEnv()) {}

  async compact(request: ContextRequest, binding: HostModelBinding, signal?: AbortSignal): Promise<CompactResult> {
    const override = this.options.env?.AFU_HOST_CONTEXT_WINDOW_OVERRIDE ?? process.env.AFU_HOST_CONTEXT_WINDOW_OVERRIDE;
    if (override && override !== "auto") {
      const window = Number(override);
      if (!Number.isSafeInteger(window) || window < 1) throw new Error("Invalid context window");
      binding = { ...binding, contextWindow: window, key: bindingKey([binding.key, window]) };
    }
    if (this.closed || !await binding.current()) throw new Error("Host model changed");
    this.starting ??= this.start();
    await this.starting;
    if (this.closed) throw new Error("Host worker closed");
    for (const [key, old] of this.entries) {
      let active = true;
      if (key !== binding.key) {
        try { active = await old.binding.current(); } catch { active = false; }
      }
      if (!active) {
        this.entries.delete(key);
        const closing = old.client.close({ drain: false }).catch(() => undefined);
        if (process.platform === "win32") await closing;
      }
    }
    if (this.closed) throw new Error("Host worker closed");
    let entry = this.entries.get(binding.key);
    if (!entry) {
      // Do not evict or interrupt another active session to admit a new one.
      if (this.entries.size >= 16) throw new Error("Host model binding limit reached");
      const args = [...(this.options.args ?? ["compact", "worker"])];
      const factory = args.indexOf("--factory");
      if (factory >= 0 && args[factory + 1] !== "afu_context.local_worker:create_plugin") throw new Error("Host binding requires the local worker factory");
      if (factory < 0) args.push("--factory", "afu_context.local_worker:create_plugin");
      // Above the 600 s background summary limit, so the worker reports its own timeout.
      const client = new CompactWorkerClient({ ...this.options, timeoutMs: this.options.timeoutMs ?? 630_000, args, env: {
        ...this.options.env,
        ...(binding.contextWindow === undefined ? {} : { AFU_CONTEXT_WINDOW: String(binding.contextWindow) }),
        AFU_HOST_SUMMARY_URL: `${this.base}/${this.capability}/${binding.key}`,
        AFU_HOST_SUMMARY_TOKEN: this.capability,
        NO_PROXY: [process.env.NO_PROXY, "127.0.0.1"].filter(Boolean).join(","),
        no_proxy: [process.env.no_proxy, "127.0.0.1"].filter(Boolean).join(","),
      }, onStderr: () => undefined });
      entry = { binding, client };
      this.entries.set(binding.key, entry);
    }
    entry.binding = binding;
    if (this.closed) throw new Error("Host worker closed");
    const result = await entry.client.compact({ ...request, ...(binding.contextWindow === undefined ? {} : { token_budget: binding.contextWindow }), session_id: bindingKey([request.session_id, binding.key]) }, signal);
    if (!await binding.current()) throw new Error("Host model changed");
    return result;
  }

  private async start(): Promise<void> {
    const server = createServer(async (req, res) => {
      const key = req.url?.split("/")[2];
      const entry = key ? this.entries.get(key) : undefined;
      // loopback alone is not authentication; check a random capability,
      // exact route and method. Never log provider errors, headers or bodies.
      if (req.method !== "POST" || !entry || req.url !== `/${this.capability}/${key}/chat/completions` || req.headers.authorization !== `Bearer ${this.capability}`) {
        res.writeHead(403).end(); return;
      }
      let artifactId: string | undefined;
      let started: number | undefined;
      const controller = new AbortController();
      this.controllers.add(controller);
      const timer = setTimeout(() => controller.abort(), 120_000);
      res.on("close", () => { if (!res.writableEnded) controller.abort(); });
      try {
        const chunks: Buffer[] = []; let size = 0;
        for await (const chunk of req) {
          size += chunk.length;
          if (size > 16 * 1024 * 1024) throw new Error("Summary too large");
          chunks.push(chunk);
        }
        const body = JSON.parse(Buffer.concat(chunks).toString());
        const prompt = body?.messages?.[0]?.content;
        if (typeof prompt !== "string" || !await entry.binding.current()) throw new Error("Invalid summary request");
        const diag = entry.binding.diagnostics;
        artifactId = typeof body.afu_summary_id === "string" && /^[a-f0-9]{24}$/.test(body.afu_summary_id) ? body.afu_summary_id : undefined;
        const ids = body.afu_source_item_ids;
        // source coverage is validated before any host-provider call.
        if (ids !== undefined && (!Array.isArray(ids) || ids.some((id: unknown) => typeof id !== "string") || new Set(ids).size !== ids.length)) throw new Error("Invalid source coverage");
        const binding = entry.binding;
        started = performance.now();
        if (diag) journal(diag.host)("summary_started", {session:diag.session,artifact_id:artifactId});
        const text = await binding.complete(prompt, controller.signal, ids);
        if (!text.trim() || !await binding.current()) throw new Error("Stale summary");
        if (diag) journal(diag.host)("summary_ready", {session:diag.session, artifact_id:artifactId, duration_ms:performance.now()-started, ...diag.usage?.()});
        res.setHeader("Content-Type", "application/json");
        res.end(JSON.stringify({ choices: [{ message: { content: text }, finish_reason: "stop" }] }));
      } catch (error) {
        const diag = entry.binding.diagnostics;
        // A short, fixed reason code from the binding (never provider text).
        const code = typeof (error as {afuReason?: unknown})?.afuReason === "string" ? (error as {afuReason: string}).afuReason : "host_summary_unavailable";
        if (diag) journal(diag.host)("summary_failed", {session:diag.session,artifact_id:artifactId,duration_ms:started===undefined?undefined:performance.now()-started,reason:controller.signal.aborted ? "summary_cancelled" : code});
        if (!res.destroyed) res.writeHead(502).end('{"error":"host_summary_unavailable"}');
      } finally { clearTimeout(timer); this.controllers.delete(controller); }
    });
    this.server = server;
    await new Promise<void>((resolve, reject) => { server.once("error", reject); server.listen(0, "127.0.0.1", resolve); });
    const address = server.address();
    if (!address || typeof address === "string") throw new Error("Host bridge unavailable");
    this.base = `http://127.0.0.1:${address.port}`;
  }

  async close(): Promise<void> {
    this.closed = true;
    await this.starting?.catch(() => undefined);
    for (const controller of this.controllers) controller.abort();
    // Entries registered by a compact() racing with close are closed here too.
    while (this.entries.size) {
      const entries = [...this.entries.values()];
      this.entries.clear();
      await Promise.allSettled(entries.map(e => e.client.close({ drain: false })));
    }
    this.server?.closeAllConnections();
    if (this.server) await new Promise<void>(resolve => this.server!.close(() => resolve()));
  }
}
