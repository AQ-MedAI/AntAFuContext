#!/usr/bin/env node
// Contract test: the Pi adapter against real Pi releases.
//
// For each Pi version, build a session with the real SessionManager (Pi's own
// compaction with its system message, a mid-history system message, a
// context edit where supported), run the adapter through Pi's real
// ExtensionRunner.emitContext, and check that a prepared summary ends up in
// the messages Pi would send. Earlier Pi regressions came from hand-written
// test messages; this uses Pi's own code paths.
//
//   node scripts/contract-pi.mjs                 # default versions
//   node scripts/contract-pi.mjs 1.5.0 latest    # chosen versions
//
// Versions are installed into ~/.cache/afu-contract-pi (outside the repo).
// A version that cannot be installed is reported and skipped; `latest`
// failing only warns, as an early signal that Pi changed.
import { execFileSync } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, rmSync } from "node:fs";
import { homedir, tmpdir } from "node:os";
import { join, resolve, dirname } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const repo = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const adapterUrl = pathToFileURL(join(repo, "src/afu_host_integrations/pi/dist/index.js")).href;
const versions = process.argv.slice(2).length ? process.argv.slice(2) : ["0.84.4", "0.86.1", "0.87.0", "1.5.0", "latest"];
const cache = join(homedir(), ".cache/afu-contract-pi");
const registry = process.env.npm_config_registry || "https://registry.npmjs.org";

function install(version) {
  const dir = join(cache, version);
  const pkg = join(dir, "node_modules/@earendil-works/pi-coding-agent");
  if (version !== "latest" && existsSync(join(pkg, "package.json"))) return pkg;
  mkdirSync(dir, { recursive: true });
  execFileSync("npm", ["install", "--silent", "--no-audit", "--no-fund", "--ignore-scripts", `--registry=${registry}`, "--prefix", dir,
    `@earendil-works/pi-coding-agent@${version}`], { stdio: ["ignore", "ignore", "pipe"], timeout: 300_000 });
  return pkg;
}

const result = (ids) => ({
  schema_version: "1", session_id: "contract",
  items: [{ id: "a", kind: "artifact", content: "CONTRACT SUMMARY", source: { provider: "afu", source_id: "a" }, metadata: { artifact_id: "art", replaced_item_ids: ids } }],
  logical_items: [], artifacts: [], mutations: [], executions: [],
  usage: { input_tokens: 0, output_tokens: 0, saved_tokens: 0, token_budget: 100, within_budget: true, overflow_tokens: 0 },
  async_job: { status: "completed" }, diagnostics: {},
});

async function check(version) {
  const pkg = install(version);
  const pi = await import(pathToFileURL(join(pkg, "dist/index.js")).href);
  const runnerModule = await import(pathToFileURL(join(pkg, "dist/core/extensions/runner.js")).href);
  const realVersion = JSON.parse((await import("node:fs")).readFileSync(join(pkg, "package.json"), "utf8")).version;
  const adapter = await import(adapterUrl);
  const home = mkdtempSync(join(tmpdir(), "afu-contract-pi-"));
  try {
    const sm = pi.SessionManager.inMemory(home);
    let t = Date.now();
    const user = (text) => sm.appendMessage({ role: "user", content: text, timestamp: t++ });
    const assistant = (text) => sm.appendMessage({ role: "assistant", content: [{ type: "text", text }], api: "x", provider: "x", model: "x",
      usage: { input: 1, output: 1, cacheRead: 0, cacheWrite: 0, totalTokens: 2, cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 } },
      stopReason: "stop", timestamp: t++ });
    const features = [];
    user("first question " + "x".repeat(300));
    const firstAnswer = assistant("first answer " + "y".repeat(300));
    user("second question");
    const kept = assistant("second answer");
    // Pi's own compaction (1.x adds its system message to the entry).
    if (typeof sm.appendCompaction === "function") { sm.appendCompaction("PI SUMMARY", kept, 100); features.push("compaction"); }
    // A system message in the middle of the history (tool changes in Pi 0.87+).
    try { sm.appendMessage({ role: "system", content: "tools changed", timestamp: t++ }); features.push("mid-system"); } catch { /* older Pi */ }
    user("third question");
    const omitted = assistant("failed attempt");
    if (typeof sm.appendContextEdit === "function") { sm.appendContextEdit(omitted, null); features.push("context_edit"); }
    assistant("third answer");
    user("current question");

    const entries = adapter.piProjectedEntries(sm);
    const visible = entries.filter((e) => e.messages.length > 0);
    const lastUser = visible.findLastIndex((e) => e.messages.some((m) => m.role === "user"));
    let start = 0;
    while (start < visible.length && visible[start].messages.every((m) => m.role === "system")) start++;
    const ready = adapter.preparedSummary(entries, result(visible.slice(start, lastUser).map((e) => e.entry.id)));
    if (!ready) throw new Error("no summary could be prepared");

    // Pi's own context path: what the provider request is built from.
    const messages = typeof sm.buildSessionProjection === "function" ? sm.buildSessionProjection().messages : sm.buildSessionContext().messages;
    let sent;
    {
      const runner = new runnerModule.ExtensionRunner([{ path: "afu-contract", handlers: new Map([["context", [async (event) => {
        const applied = adapter.applyPreparedSummary(event.messages, ready);
        return applied ? { messages: applied } : undefined;
      }]]]), commands: new Map(), tools: new Map(), flags: new Map(), shortcuts: new Map(), messageRenderers: new Map() }], {}, home, sm, undefined);
      sent = await runner.emitContext(messages);
    }
    const summaryIndex = sent.findIndex((m) => m.role === "compactionSummary" && m.summary === "CONTRACT SUMMARY");
    if (summaryIndex < 0) throw new Error("summary not applied: " + JSON.stringify(sent.map((m) => m.role)));
    const tail = sent.slice(summaryIndex + 1).filter((m) => m.role !== "system");
    if (tail.at(-1)?.content !== "current question") throw new Error("current question lost");
    if (sent.some((m) => JSON.stringify(m).includes("failed attempt")) && features.includes("context_edit")) throw new Error("omitted attempt sent");
    return { version: realVersion, ok: true, features };
  } finally {
    rmSync(home, { recursive: true, force: true });
  }
}

let failed = 0;
for (const version of versions) {
  try {
    const outcome = await check(version);
    console.log(`ok   pi ${version} (${outcome.version}): ${outcome.features.join(", ") || "basic"}`);
  } catch (error) {
    const message = (error && error.message ? error.message : String(error)).split("\n")[0];
    if (version === "latest") console.log(`warn pi latest: ${message}`);
    else { failed++; console.log(`FAIL pi ${version}: ${message}`); }
  }
}
process.exitCode = failed ? 1 : 0;
