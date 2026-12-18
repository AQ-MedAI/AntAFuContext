import { spawn, type ChildProcessWithoutNullStreams } from "node:child_process";
import { createInterface, type Interface as ReadLineInterface } from "node:readline";

import type { CompactResult, ContextRequest, JsonValue } from "./protocol.js";

export * from "./protocol.js";

export interface WorkerClientOptions {
  command?: string;
  args?: string[];
  cwd?: string;
  env?: NodeJS.ProcessEnv;
  timeoutMs?: number;
  onStderr?: (text: string) => void;
}

interface WorkerResponse {
  id: string;
  ok: boolean;
  result?: JsonValue;
  error?: { type?: string; message?: string };
}

interface PendingCall {
  resolve: (value: JsonValue) => void;
  reject: (reason: Error) => void;
  timer?: NodeJS.Timeout;
  removeAbort?: () => void;
}

export class CompactWorkerError extends Error {
  override readonly name = "CompactWorkerError";
}

export class CompactWorkerClient {
  private readonly options: Required<Pick<WorkerClientOptions, "command" | "args" | "timeoutMs">> & WorkerClientOptions;
  private child: ChildProcessWithoutNullStreams | undefined;
  private lines: ReadLineInterface | undefined;
  private nextId = 1;
  private readonly pending = new Map<string, PendingCall>();
  private closing = false;

  constructor(options: WorkerClientOptions = {}) {
    this.options = {
      ...options,
      command: options.command ?? "afu-context",
      args: options.args ?? ["compact", "worker"],
      timeoutMs: options.timeoutMs ?? 30_000,
    };
  }

  async ping(signal?: AbortSignal): Promise<void> {
    await this.call("ping", {}, signal);
  }

  async compact(request: ContextRequest, signal?: AbortSignal): Promise<CompactResult> {
    const value = await this.call("compact", { request: request as unknown as JsonValue }, signal);
    if (!isCompactResult(value)) {
      throw new CompactWorkerError("worker returned an invalid CompactResult");
    }
    return value;
  }

  async drain(signal?: AbortSignal): Promise<void> {
    await this.call("drain", {}, signal);
  }

  async close(options: { drain?: boolean } = {}): Promise<void> {
    if (this.child === undefined) return;
    this.closing = true;
    const child = this.child;
    let stopped = false;
    try {
      await this.call("shutdown", { drain: options.drain ?? true }, undefined, true);
      stopped = true;
    } finally {
      this.lines?.close();
      child.stdin.end();
      if (!stopped && child.exitCode === null && !child.killed) child.kill();
      this.child = undefined;
      this.lines = undefined;
      this.rejectAll(new CompactWorkerError("worker closed"));
      if (process.platform === "win32" && child.pid !== undefined && child.exitCode === null && child.signalCode === null) {
        // Windows keeps the worker's cwd/files locked until the process exits.
        await new Promise<void>((resolve, reject) => {
          const finished = (): void => { clearTimeout(kill); clearTimeout(deadline); resolve(); };
          const kill = setTimeout(() => child.kill(), 5000);
          const deadline = setTimeout(() => {
            child.off("exit", finished);
            reject(new CompactWorkerError("worker did not exit after shutdown"));
          }, 10000);
          child.once("exit", finished);
        });
      }
    }
  }

  private call(
    method: string,
    params: Record<string, JsonValue>,
    signal?: AbortSignal,
    allowWhileClosing = false,
  ): Promise<JsonValue> {
    if (this.closing && !allowWhileClosing) {
      return Promise.reject(new CompactWorkerError("worker is closing"));
    }
    if (signal?.aborted) {
      return Promise.reject(abortError(signal));
    }
    const child = this.ensureStarted();
    const id = `${process.pid}-${this.nextId++}`;
    return new Promise<JsonValue>((resolve, reject) => {
      const pending: PendingCall = { resolve, reject };
      if (this.options.timeoutMs > 0) {
        pending.timer = setTimeout(() => {
          this.pending.delete(id);
          pending.removeAbort?.();
          reject(new CompactWorkerError(`worker request timed out after ${this.options.timeoutMs}ms`));
        }, this.options.timeoutMs);
      }
      if (signal !== undefined) {
        const onAbort = (): void => {
          this.pending.delete(id);
          if (pending.timer !== undefined) clearTimeout(pending.timer);
          reject(abortError(signal));
        };
        signal.addEventListener("abort", onAbort, { once: true });
        pending.removeAbort = () => signal.removeEventListener("abort", onAbort);
      }
      this.pending.set(id, pending);
      const payload = JSON.stringify({ id, method, params });
      child.stdin.write(`${payload}\n`, (error) => {
        if (error === null || error === undefined) return;
        this.finishPending(id, undefined, new CompactWorkerError(error.message));
      });
    });
  }

  private ensureStarted(): ChildProcessWithoutNullStreams {
    if (this.child !== undefined) return this.child;
    const child = spawn(this.options.command, this.options.args, {
      cwd: this.options.cwd,
      env: { ...process.env, ...this.options.env },
      stdio: ["pipe", "pipe", "pipe"],
    });
    this.child = child;
    // A worker that dies mid-write emits EPIPE on stdin; without a listener
    // Node treats that as fatal and takes the host process down with it.
    child.stdin.on("error", (error) => {
      this.rejectAll(new CompactWorkerError(`worker input closed: ${error.message}`));
    });
    this.lines = createInterface({ input: child.stdout });
    this.lines.on("line", (line) => this.handleLine(line));
    child.stderr.on("data", (chunk: Buffer) => {
      const text = chunk.toString("utf8");
      if (this.options.onStderr !== undefined) this.options.onStderr(text);
      else process.stderr.write(`[afu_context compact worker] ${text}`);
    });
    child.on("error", (error) => {
      // A spawn failure emits "error" without "exit": forget this child so
      // the next call starts a fresh worker instead of writing to a dead pipe.
      if (this.child === child) {
        this.child = undefined;
        this.lines?.close();
        this.lines = undefined;
      }
      this.rejectAll(new CompactWorkerError(`worker failed to start: ${error.message}`));
    });
    child.on("exit", (code, signal) => {
      const expected = this.closing && code === 0;
      if (!expected || this.pending.size > 0) {
        this.rejectAll(
          new CompactWorkerError(`worker exited (code=${String(code)}, signal=${String(signal)})`),
        );
      }
      if (this.child === child) {
        this.child = undefined;
        this.lines = undefined;
      }
    });
    return child;
  }

  private handleLine(line: string): void {
    let value: unknown;
    try {
      value = JSON.parse(line);
    } catch {
      this.rejectAll(new CompactWorkerError("worker wrote non-JSON data to stdout"));
      return;
    }
    if (!isWorkerResponse(value)) {
      this.rejectAll(new CompactWorkerError("worker wrote an invalid response envelope"));
      return;
    }
    if (value.ok && value.result !== undefined) {
      this.finishPending(value.id, value.result);
      return;
    }
    const message = value.error?.message ?? "worker request failed";
    const type = value.error?.type;
    this.finishPending(
      value.id,
      undefined,
      new CompactWorkerError(type === undefined ? message : `${type}: ${message}`),
    );
  }

  private finishPending(id: string, value?: JsonValue, error?: Error): void {
    const pending = this.pending.get(id);
    if (pending === undefined) return;
    this.pending.delete(id);
    if (pending.timer !== undefined) clearTimeout(pending.timer);
    pending.removeAbort?.();
    if (error !== undefined) pending.reject(error);
    else pending.resolve(value ?? null);
  }

  private rejectAll(error: Error): void {
    for (const id of this.pending.keys()) this.finishPending(id, undefined, error);
  }
}

export function workerOptionsFromEnv(env: NodeJS.ProcessEnv = process.env): WorkerClientOptions {
  const encodedArgs = env.AFU_CONTEXT_COMPACT_WORKER_ARGS;
  let args: string[] | undefined;
  if (encodedArgs !== undefined) {
    const decoded: unknown = JSON.parse(encodedArgs);
    if (!Array.isArray(decoded) || !decoded.every((value) => typeof value === "string")) {
      throw new CompactWorkerError("AFU_CONTEXT_COMPACT_WORKER_ARGS must be a JSON string array");
    }
    args = decoded;
  }
  const encodedTimeout = env.AFU_CONTEXT_COMPACT_WORKER_TIMEOUT_MS;
  const timeoutMs = encodedTimeout === undefined ? undefined : Number(encodedTimeout);
  if (timeoutMs !== undefined && (!Number.isFinite(timeoutMs) || timeoutMs < 0)) {
    throw new CompactWorkerError("AFU_CONTEXT_COMPACT_WORKER_TIMEOUT_MS must be a non-negative number");
  }
  return {
    ...(env.AFU_CONTEXT_COMPACT_WORKER_COMMAND === undefined ? {} : { command: env.AFU_CONTEXT_COMPACT_WORKER_COMMAND }),
    ...(args === undefined ? {} : { args }),
    ...(env.AFU_CONTEXT_COMPACT_WORKER_CWD === undefined ? {} : { cwd: env.AFU_CONTEXT_COMPACT_WORKER_CWD }),
    ...(timeoutMs === undefined ? {} : { timeoutMs }),
  };
}

function abortError(signal: AbortSignal): Error {
  return signal.reason instanceof Error ? signal.reason : new DOMException("The operation was aborted", "AbortError");
}

function isWorkerResponse(value: unknown): value is WorkerResponse {
  if (!isRecord(value) || typeof value.id !== "string" || typeof value.ok !== "boolean") return false;
  if (value.result !== undefined && !isJsonValue(value.result)) return false;
  return value.error === undefined || isRecord(value.error);
}

function isCompactResult(value: unknown): value is CompactResult {
  return (
    isRecord(value) &&
    value.schema_version === "1" &&
    Array.isArray(value.items) &&
    Array.isArray(value.logical_items) &&
    isRecord(value.usage) &&
    isRecord(value.async_job)
  );
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isJsonValue(value: unknown): value is JsonValue {
  if (value === null || typeof value === "string" || typeof value === "number" || typeof value === "boolean") {
    return true;
  }
  if (Array.isArray(value)) return value.every(isJsonValue);
  return isRecord(value) && Object.values(value).every(isJsonValue);
}

export { HostCompactPool, bindingKey, type HostModelBinding } from "./host-worker.js";

export { journal, sessionHash, afuTrigger, afuPaused } from "./telemetry.js";
export { summaryPrefix } from "./prefix.js";
export { afuStatus, afuDashboard, STATUS_COMMAND, DASHBOARD_COMMAND } from "./commands.js";
