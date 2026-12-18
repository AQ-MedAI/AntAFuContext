# Architecture

See [Source layout / 代码目录](source-layout.md) for the four host entry points and the separate protocol layer.

The distribution has two integration surfaces sharing AFU's summary/coverage concepts:

| Host | Capture and trigger | Application | Failure fallback |
| --- | --- | --- | --- |
| Claude Code | Anthropic Messages gateway; completed final response usage | Exact earlier message prefix on a later request | Forward original history when no usable artifact exists |
| Codex | Responses gateway; `response.completed` and usage | Exact earlier input prefix, preserving leading developer/system messages | Unknown/server-held history passes through |
| Pi | Native settled-turn event → Python worker | Native `session_before_compact` result with exact entry IDs | Pi's original compaction |
| DSH | Native idle event → Python worker | Compaction transaction with contiguous surface coverage | BasicCompactionEngine |

`src/afu_context/local_cli.py` owns only its launched host and loopback gateway. It does not edit global HTTP_PROXY, provider settings, login files, or internal AFU installations. Pi/DSH workers are children of their native adapter and close via adapter lifecycle hooks.

`local_proxy.py` validates the fixed upstream and listens on a random loopback port under a random capability path. Redirects are not followed. Requests and successful streaming responses are forwarded without reconstructing model output. JSON/SSE observation is separate from transport; error/incomplete responses cannot produce success receipts. Unknown content encodings are forwarded with their original encoding and excluded from observation.

An artifact covers an exact prefix under a hashed model, auth, tools, instructions and session-header namespace. Prefix hashes are checked at consumption time; Anthropic cache-control annotations are excluded because the host moves these breakpoints as history grows. Leading instructions, the latest user turn, and tool call/result atomicity are preserved. Native compaction/branch changes naturally invalidate unmatched artifacts. A ready summary does not prove successful use; only an applied request with a complete successful upstream response does.

The public continuation prompt is maintained in this repository; it does not extract prompts from installed proprietary host binaries. Pi/DSH retain the AFU model-neutral compressor interface and durable artifact store. The distribution uses the selected host’s model and authentication, with no organization-specific identity or rollout services.

DSH overlay construction uses the upstream `entryListSchema` and `applyEntryPatches` functions. In that schema `name` is a guard, not a rename operation. AFU disables each active basic provider and inserts a provider preserving its config/isolation at the same parent group. Ambiguous IDs and unsupported scopes fail back to the original host.

On a Codex Responses WebSocket, the gateway retains the last response whose history it could reconstruct. An interrupted turn leaves that history available if the client explicitly references it again. A request referencing an unknown response passes through unchanged. Its receipt can still report the host session and provider usage. A complete history lets the gateway resume summary planning. To apply a ready summary, it sends the shortened history in full. Later turns can continue from that response with `previous_response_id`. If the upstream refuses the WebSocket, Codex can fall back to HTTPS, where request bodies stay zstd-compressed on the way out.

The native Codex and Claude Code gateways on macOS and Linux share a private SQLite cache of ready
summaries across restarts and upgrades of the same profile. Summary text can contain
conversation details. The database stores the text and matching metadata. The gateway
reconstructs the replacement from the incoming request only after the session, model,
provider, authentication scope and covered history prefix match. A changed prefix or
unavailable cache leaves the original request available for forwarding. Each profile
can cache up to 256 summaries (256 KiB each). Only entries written in the last
30 days are eligible for reuse. Uninstalling the integration removes its cache.
The temporary gateway launcher (`afu claude` / `afu codex`) keeps summaries in memory.

A new summary builds on the one already in use: the model reads that summary in place of
the history it covers, then the history after it (what the conversation's own requests
send). Without one, the whole history is read. A history too large for one summary
request is split at a safe cut (before a user message, or after a completed tool step)
and summarized in rounds, each reading the previous round's summary; nothing is dropped
unsummarized.

The dashboard groups Claude Code and Codex requests by their host conversation ID.
Subagent requests count toward the conversation total. The main context curve follows
the parent transcript in call order, including across native compaction. A matching
provider reply ID identifies the AFU segment. Older Codex receipts can match on a
unique combination of time and token counts. When the segment is unknown, the
dashboard can still show input usage from the parent transcript. Codex background
memory consolidation appears under background tasks. A restored summary has its own
timeline event. A successful upstream receipt confirms it was used.

Known boundaries include manually declared context windows, API-key providers using HTTP Responses, and Pi/DSH summaries without full host-prefix reuse. Cost savings require measured usage.


## Opt-in native CLI integration

`native_install.py` changes only owned model-route fields and appends owned
startup hooks. TOML comments/unrelated keys are retained through tomlkit.
Credentials stay in the host. `native_service.py` registers a user-level launchd
or systemd service before activating the route. Codex hook trust is left to the
user; startup availability does not depend on bypassing that gate.

Private state and capabilities are persisted with restrictive permissions;
configuration updates use atomic replacement. A per-install file lock prevents
concurrent installers from registering multiple routes. Removal compares owned
values, disables future autostart, and leaves live forwarding available to
existing sessions. This service is intentionally not killed merely because one
client exits. Real-provider OAuth acceptance and Linux service lifecycle are
separate release checks, not implied by fixture success.
