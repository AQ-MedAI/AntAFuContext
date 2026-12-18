/**
 * /afuctx-status and /afuctx-dashboard for DSH, registered with DSH's own
 * human-command registry (like /compact). Mounted next to AFU's compaction
 * entry, so the commands exist exactly where AFU is active.
 */
import type { Context } from "@deepseek-ai/cordis";
import { afuStatus, afuDashboard, STATUS_COMMAND, DASHBOARD_COMMAND } from "afu-context-compact-runtime-client";

export const name = "afu-context-commands";
export const inject = ["commands"];

interface CommandRegistry {
  register(definition: {
    definitionId?: unknown; name: string; description: string;
    handler: (invocation: { agent: { session: { id: string } } }) => Promise<{ kind: "success"; text: string } | { kind: "error"; text: string }>;
  }): () => void;
}

export function apply(ctx: Context): void {
  const commands = (ctx as unknown as { commands: CommandRegistry }).commands;
  const answer = async (work: Promise<string>) => {
    try { return { kind: "success" as const, text: await work }; }
    catch (error) { return { kind: "error" as const, text: "AFU command failed: " + String((error as Error)?.message ?? error) }; }
  };
  ctx.effect(function* () {
    yield commands.register({
      name: STATUS_COMMAND,
      description: "Show AFU context-compaction status for this session",
      handler: ({ agent }) => answer(afuStatus("dsh", agent.session.id)),
    });
    yield commands.register({
      name: DASHBOARD_COMMAND,
      description: "Open the AFU dashboard in the browser",
      handler: () => answer(afuDashboard()),
    });
  }, "afu-context commands");
}

export default { name, inject, apply };
