import { execFile } from "node:child_process";

/**
 * In-host commands (/afuctx-status, /afuctx-dashboard) for hosts without a
 * gateway: they run AFU's own CLI from the installed runtime. The command
 * line is recorded at install time (AFU_STATE_CLI); nothing is taken from
 * user input except the host's own session id, passed as one argument.
 */
export const STATUS_COMMAND = "afuctx-status";
export const DASHBOARD_COMMAND = "afuctx-dashboard";

function cli(env: NodeJS.ProcessEnv): string[] | undefined {
  try {
    const value = JSON.parse(env.AFU_STATE_CLI ?? "");
    return Array.isArray(value) && value.length > 0 && value.every(v => typeof v === "string") ? value : undefined;
  } catch { return undefined; }
}

function run(args: string[], env: NodeJS.ProcessEnv, timeoutMs: number): Promise<string> {
  const base = cli(env);
  if (!base) return Promise.resolve("AFU runtime command is unavailable; reinstall AFU for this host.");
  const state = env.AFU_STATE_DIR ? ["--state", env.AFU_STATE_DIR] : [];
  return new Promise(resolve => {
    // fixed executable and argv array; no shell.
    execFile(base[0]!, [...base.slice(1), ...args, ...state], {timeout: timeoutMs, env: {...process.env, ...env}, maxBuffer: 1 << 20},
      (error, stdout, stderr) => {
        const text = (stdout || "").trim() || (stderr || "").trim();
        resolve(text || (error ? "AFU command failed: " + (error as NodeJS.ErrnoException).code : ""));
      });
  });
}

/** Short status of this host and of the given host session. */
export function afuStatus(host: "pi" | "dsh", sessionId: string, env: NodeJS.ProcessEnv = process.env): Promise<string> {
  return run(["status", host, "--brief", "--session", sessionId], env, 15_000);
}

/** Start (or reuse) the dashboard and return its link line. */
export function afuDashboard(env: NodeJS.ProcessEnv = process.env): Promise<string> {
  return run(["ui"], env, 30_000);
}
