# Local dashboard and compression economics

Type `/afuctx:dashboard` in Claude Code, `$afuctx-dashboard` in Codex, or run `afuctx dashboard`
in a terminal. The read-only dashboard lists
sessions, request/summary/application evidence, cached usage, errors and observed
runtime builds. It listens only on loopback, uses a capability in the URL fragment,
and never displays conversation text or credentials. Stopping the dashboard does
not stop the host or gateway. All reads are bounded to retained local logs.

## Pricing

Without a price file, costs are **unknown**, not zero. Create a local JSON file:

```json
{
  "unit": "USD",
  "sessions": {
    "claude:REPLACE_WITH_SESSION_ID": {
      "input": 1,
      "cache_read": 0.1,
      "cache_write": 1.25,
      "output": 4,
      "baseline_cache_hit": 0.9
    }
  }
}
```

These are illustrative values, **not model prices**. Copy the host/session key
from the dashboard. All four prices are per million tokens in the same unit
(`USD`, `CNY` or `credit`). Configure each session explicitly so different models
or providers do not silently share prices. Use the actual provider's cache-write
price for the applicable TTL. No price lookup or upload occurs.

```sh
afuctx dashboard --prices ./afu-prices.json
```

Run the same command again after editing the file to reload prices. Model gateways are not touched.

## What the numbers mean

- **Known cost:** normalized API usage multiplied by the supplied prices. Total
  input includes cache reads/writes; these are subtracted before pricing uncached
  input. Main and summary costs are shown separately. This is not an invoice.
- **Hypothetical baseline:** for successfully applied requests, approximate original
  input as observed input plus removed JSON characters divided by four. Assume
  unchanged output and the user-provided `baseline_cache_hit`. Unchanged requests
  retain their observed cost. No cache writes are assumed in this hypothetical
  baseline; change the hit assumption to inspect sensitivity.
- **Estimated net savings:** hypothetical baseline minus main **and summary** cost.
  “Estimated paid back” only means nonnegative under those assumptions, never a
  measured A/B result. This approximation does not use a provider tokenizer.
- Missing prices/cache usage, failed or unfinished requests/summaries, truncated
  logs, or missing replacement measurements suppress the payback verdict. Known
  partial costs remain visible. A failure may have incurred unobserved charges.
- Summary readiness or handoff to a host is not proof of consumption. Pi/DSH can
  show observed usage where available, but no baseline/payback verdict is produced
  without a successful request receipt and replacement measurement. Historical
  events and build observations do not prove a process is currently healthy.

Official OAuth/Windows acceptance, task-quality A/B and public npm installation
remain separate acceptance work. This panel does not establish any of them.

## Pages

The dashboard opens in the dark theme. The sidebar switches between light/dark/system themes and Chinese/English; both choices are kept in the browser's local storage. Links retain no access token; open the original capability URL in a new browser session first.

- **Overview** leads with value: tokens saved and compactions that took effect, then input, cache hit rate, compaction token cost and active sessions. The session table shows each session's latest compaction state:

  | State | Meaning |
  | --- | --- |
  | Compacted | The latest decisive compaction was used by a successful request (Claude Code/Codex) or committed by the host (Pi/DSH) |
  | Summary ready | A summary is ready and waiting for the next request |
  | Compacting | A compaction started and has no outcome yet |
  | Failed | The latest decisive compaction failed |
  | Not yet | Requests exist but no compaction has taken effect |
  | No requests | No conversation request was recorded |

  Cancelled, skipped, superseded and incomplete compactions do not override the previous state.
- **Session** shows the context size per request, compaction history, cost and savings, cache hit rates and raw events. The per-compaction records keep the detailed evidence states.
- **Status** shows integrations, version history and issues (failed, unconfirmed, info). Past errors do not imply a current outage. Known skip reasons are explained in plain language.

## Compression observations

Overview supports local-calendar today, rolling seven days, the last 30 days (all retained logs) and host filters; the notice line shows the earliest event available. Details show actual request input, artifact-linked cycles, generation duration, time to first successful use, and same-session requests completed during generation. Missing boundary events remain unknown. All four integrations now correlate generation and host handoff with opaque artifact observation IDs. Legacy logs may lack these fields.

Compression wait measures only waiting for a summary, not network/model latency, event-loop contention or forwarding overhead. Removed input is a character-based estimate accumulated per successful replacement, including repeated uses; it is not tokenizer-exact or a billing claim. Shutdown cancellation is distinct from a generation failure. Historical records never establish current liveness.

## Opening and evidence levels

`afuctx dashboard` starts the dashboard in the background and opens the browser; it
reuses a healthy dashboard for the same state directory and exits after 30 minutes
without an open page. `--foreground` serves in the current terminal until Ctrl+C.
`--no-open` prints the full link only.
`--label "Sandbox replay"` labels the selected source; it does not certify that
logs came from a real model. A private `dashboard.json` descriptor contains the
loopback URL and capability (mode 0600); no host settings are changed. Reuse checks
the source identity using an authenticated local endpoint, with proxies and
redirects disabled. If the process is gone, a new panel is started.

A bare URL shows a connection form instead of empty metrics. Paste the complete
link printed by `afuctx dashboard`; links for another port must be opened at that port.
Failed refreshes hide stale observations. When `--label` is given, the footer shows it
while connected, to distinguish sandbox logs from daily usage.

- Native Claude/Codex requests with a host session header are attributed request
  groups. Model/config changes can produce another group for the same conversation.
- Pi/DSH use the session identifier supplied by their host lifecycle.
- Requests without such evidence appear separately as **unattributed**. They may
  be main or auxiliary requests, and are excluded from attributed overview totals.
- **Successful model use** requires an applied replacement and successful upstream
  receipt. **Host accepted** means Pi/DSH committed the summary into native history;
  it does not establish a later successful model request or token savings.
- Generation time, time to host commit, and time to successful model use are distinct.
  Pi/DSH host compaction check/handling time includes IPC and host work, and is not
  claimed as summary waiting time. Missing timing remains unknown, not zero.
- Cancelled generation is informational. Explicit supersession, native service
  shutdown, and idle capacity eviction close unused summaries; a previous successful
  use remains recorded. Persisted host artifacts are not assumed discarded merely
  because a host stopped. Unobserved final states remain unknown.

The panel does not infer savings from readiness, cancellation or host acceptance.
Cancelled/failed generation may still incur unreported provider charges.
