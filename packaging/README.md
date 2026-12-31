# AntAFuContext · Local asynchronous context compression

**English** · [简体中文](https://unpkg.com/antafucontext@0.1.4-beta/README.zh-CN.md) · [npm](https://www.npmjs.com/package/antafucontext/v/0.1.4-beta) · [Install](#install) · [Results](#results) · [Dashboard](#dashboard)

In a long session, the same tool output can travel with every model request. AFU uses the host’s selected model to summarize completed history in the background. Once ready, the summary can replace that history on a later request while preserving newer tool calls and messages.

## How AFU compacts a session

| When | What AFU does |
| --- | --- |
| A session reaches its threshold | Prepares a summary in the background while the session continues. |
| The host next needs the history | Checks that the covered prefix still matches before replacing it. |
| After replacement | Records a successful upstream response or a host commit so the dashboard can distinguish generation from application. |

<a id="install"></a>

## Quick start

**0.1.4-beta** supports DSH `0.4.0-rc.1` and restores AFU commands when launching DSH through AFU. [Changelog](https://unpkg.com/antafucontext@0.1.4-beta/CHANGELOG.md)

Install and sign in to your host first. You need npm, Node.js **22.19+ (22.x) or 24+** and Python **3.11+** on `PATH`. Pick one row, run the install command in your terminal (the first npx run asks once to install the package; press Enter), then use the launch command. After that, add hosts, upgrade and remove with `afuctx`; see [Commands](#commands).

| Host | System | Install | Launch after installation | Tested version |
| --- | --- | --- | --- | --- |
| <a id="afu-claude"></a>Claude Code | macOS / Linux | `npx antafucontext@beta install claude` | `claude` | 2.1.293 |
| <a id="afu-codex"></a>Codex CLI | macOS / Linux | `npx antafucontext@beta install codex` | `codex` | 0.153.4 |
| <a id="afu-pi"></a>Pi | macOS / Linux | `npx antafucontext@beta install pi` | `pi` | 0.84.4, 1.5.0 |
| <a id="afu-dsh"></a>DSH | macOS / Linux | `npx antafucontext@beta install dsh --profile YOUR_PROFILE` | `dsh --profile YOUR_PROFILE` | 0.2.2-rc.1 / 0.3.0-rc.5 / 0.4.0-rc.1 |
| Codex CLI | Windows 10/11¹ | `npx.cmd "antafucontext@beta" install codex` | `codex` | Preview, awaiting tests |
| Pi | Windows 10/11¹ | `npx.cmd "antafucontext@beta" install pi` | `pi` | Preview, awaiting tests |
| DSH | Windows 10/11¹ | `npx.cmd "antafucontext@beta" install dsh --profile YOUR_PROFILE` | `dsh --profile YOUR_PROFILE` | Preview, awaiting tests |

Supported on macOS (Apple Silicon) and Linux x64. Start a new session after installing.

Replace `YOUR_PROFILE` with your profile name, such as `headless` or `web`. DSH 0.4.0-rc.1 requires Node.js `^24.22.3 || >=26.13.1`. AFU checks the compaction API at startup and warns you if it needs to keep native compaction. The table lists tested versions only.

¹ Windows: Codex CLI, Pi and DSH are implemented and remain in preview pending hardware tests. Run the commands in PowerShell; `npx.cmd` and the quotes around the package name are required there. Claude Code on Windows is not supported yet.

See [Installation notes](https://unpkg.com/antafucontext@0.1.4-beta/docs/install-notes.md) for verification scope, versions and mirrors, startup after reboot, Pi / DSH options and known issues.

### Standalone DSH plugin

Choose one installation method per profile. To use the [standalone plugin](https://www.npmjs.com/package/antafucontext-dsh-plugin/v/0.1.4-beta), skip the DSH install command in the table and run both commands below.

```sh
npx antafucontext@beta install dsh --runtime-only
dsh plugin --profile YOUR_PROFILE add antafucontext-dsh-plugin@beta
```

### Upgrade from an earlier release

1. Run `afuctx update` to update all installed integrations. If `afuctx` is unavailable, run `npx antafucontext@beta update`.
2. **Standalone DSH plugin only**. The first step updates the AFU runtime. Run the `dsh plugin` command above again for each profile that uses the plugin.
3. Restart the host and start a new session. Check the installed versions with `afuctx status --brief`.

<a id="commands"></a>

## Commands

After installing, use `afuctx` in a terminal. The first install of any host places it in `~/.local/bin` (creating the folder when missing). Shell startup files are never edited (when the folder is not on `PATH` the installer prints the line to add, `export PATH="$HOME/.local/bin:$PATH"`, for `~/.bashrc` or `~/.zshrc`), an existing command of the same name is kept, and it is removed with the last host. Without `afuctx` (on Windows, or with `~/.local/bin` not on `PATH`), use `npx antafucontext@beta` in its place; in Windows PowerShell use `npx.cmd "antafucontext@beta"`.

To see recent sessions, run `npx antafucontext@beta status --brief`. In Windows PowerShell, use `npx.cmd "antafucontext@beta" status --brief`.

HOST below is `claude`, `codex`, `pi` or `dsh`; add `--profile NAME` for direct DSH installs.

### Install, upgrade and remove

| Command | What it does |
| --- | --- |
| `npx antafucontext@beta install HOST` | First install |
| `afuctx install HOST` | Add another host |
| `afuctx install dsh --runtime-only` | Prepare only the runtime, for use with `dsh plugin --profile NAME add antafucontext-dsh-plugin@beta` |
| `afuctx update` | Upgrade every installed host to the latest beta, one by one with the settings it was installed with, printing each version change |
| `afuctx upgrade HOST` | Upgrade one host |
| `afuctx remove HOST` | Remove; the host's settings return to how they were before install. For DSH, `--profile` removes one profile, without it all of them |

`afuctx install`, `update`, `upgrade` and `remove` fetch the latest beta from npm and run it. After upgrading Claude Code or Codex, start a new session to use the new version; after removing, restart the host.

### Status and dashboard

| Command | What it does |
| --- | --- |
| `afuctx` | Short status of recent sessions |
| `afuctx status [HOST]` | Whether AFU is connected, the current context against the trigger, compactions so far; `--brief` for a summary (with each host's installed version), `--json` for everything |
| `afuctx dashboard` | Open the local dashboard (same as `afuctx-admin`); `--prices FILE` estimates costs with your prices |
| `afuctx --version` / `afuctx --help` | Version / help |

Inside a host session:

| Host | Status | Dashboard |
| --- | --- | --- |
| Claude Code | `/afuctx:status` | `/afuctx:dashboard` |
| Codex | `$afuctx-status` | `$afuctx-dashboard` |
| Pi / DSH | `/afuctx-status` | `/afuctx-dashboard` |

### When to compact

| Command | What it does |
| --- | --- |
| `afuctx install HOST --ratio 0.3` | Compact earlier or later (between 0 and 1) |
| `afuctx install HOST --context-window 200000` | Set the model window |
| `afuctx install HOST --context-window auto --ratio auto` | Back to automatic |

The two options combine: `--context-window 200000 --ratio 0.3` triggers at 60,000 tokens. Start a new session for the change to apply.

### Troubleshooting and maintenance

| Command | What it does |
| --- | --- |
| `afuctx doctor [HOST]` | Check host → AFU → model end to end; fixes what AFU can and gives concrete steps for the rest |
| `afuctx off [HOST]` | Pause: the host talks to its model directly; AFU's installation, logs and summaries are kept |
| `afuctx on [HOST]` | Resume |
| `afuctx repair codex --network` | Find and verify the proxy route to the model service again (`repair claude` for Claude Code) |
| `afuctx gc --dry-run` | List old runtimes and logs that can be cleaned; without `--dry-run` it cleans them |

## When something goes wrong

| What you see | Do first |
| --- | --- |
| After installing, the host cannot connect or keeps reconnecting | `afuctx off`: the host talks to its model directly right away. Then `afuctx doctor` to find the cause, and `afuctx on` once fixed |
| Status says the model service is unreachable | `afuctx doctor` (or, for the network only, `afuctx repair codex --network`) |
| A proxy app keeps the host from reaching AFU on this machine | Add `127.0.0.1` and `localhost` to the proxy app's bypass/exception list; `afuctx doctor` checks this |
| Install reports `UPSTREAM_UNREACHABLE` | AFU could not reach the model service and changed nothing; install again from a terminal with your proxy set (`HTTPS_PROXY`) |
| `HOST_CONFIG_INVALID` | Codex itself cannot read `~/.codex/config.toml` (for example a duplicate key) and AFU left it unchanged; fix it in an editor and retry |
| `CONFIGURATION_CONFLICT` | Codex or you were changing the settings at the same time and AFU did not overwrite them; retry shortly |
| Settings or hooks were damaged | Run the install command again |
| No compaction after a reboot | Open a host session once (its hook starts AFU) |
| You no longer want AFU | `remove`: the host's settings return to how they were before install |

When AFU cannot reach the model service several times in a row, it looks for another working route by itself and verifies it (only AFU's own record changes); the dashboard shows it.

<a id="results"></a>

## Benchmark results

### LongMemEval-M · Cross-session memory

We evaluated each host on 500 LongMemEval-M samples both without the AFU plugin (Native) and with the plugin enabled.

**Answer accuracy.** With the AFU plugin enabled, Claude Code rose from 40% to 46% and Codex from 43% to 44%. Pi held steady at 35%, while DSH fell from 30% to 28%.

![Answer accuracy with and without the AFU plugin on each host](https://unpkg.com/antafucontext@0.1.4-beta/docs/assets/longmemeval-native-afu-accuracy.en.svg)

**Token usage.** Successful requests used **45.92%–53.91%** fewer tokens in total with the AFU plugin enabled. Pi saw the largest reduction, with accuracy holding steady. Pi usage fell from 83.63B to 38.55B tokens (B = billion).

![Total tokens used by successful requests on each host](https://unpkg.com/antafucontext@0.1.4-beta/docs/assets/longmemeval-native-afu-tokens.en.svg)

<a id="dashboard"></a>

## Web dashboard

### Open the dashboard

Open it from a host session or a terminal; see [Commands · Status and dashboard](#commands).

- The dashboard runs in the background and does not occupy a terminal; opening it again reuses the same one, and it exits after 30 minutes without an open page.
- It opens in the dark theme; switch to light, follow-system or English/Chinese in the top-right corner.

### Check the current session

Run `afuctx status`, or the status command inside a host session (see [Commands](#commands)). It shows whether AFU is connected, the current context against the compaction threshold, and how many compactions have been applied.

### What the dashboard shows

- **Overview**: tokens saved and compactions applied, plus conversation input, cache hit rate, compaction cost and active sessions; below, one row per conversation with its title, compaction state and a bar showing how far the context is from the compaction trigger.
- **Session detail**: the context drop after each compaction, how long each one took and what it saved, and cache hit rates. A conversation the host split into segments (sub-agents, title requests, its own compaction) lists them here.
- **Status**: integrations, versions and issues.

Each compaction is recorded in three steps: **request observed → summary ready → summary applied**. For Claude Code and Codex, "applied" means a request carrying the summary received a complete successful response; for Pi it means a model request was sent with the summary in place of the history it covers; for DSH it means the host committed the summary to session history. Summaries run in the background and never delay the conversation. Unreported cache usage is shown as unknown; savings are calibrated against the token counts the model service reports for requests sent without a summary, and like costs they are estimates, not provider bills. To estimate cost, supply per-session input, output and cache prices; see [Dashboard and costs](https://unpkg.com/antafucontext@0.1.4-beta/docs/local-dashboard.md).

![AFU local dashboard overview (dark)](https://unpkg.com/antafucontext@0.1.4-beta/docs/assets/dashboard-overview.en.jpg)

*Demo data.*

## Models and thresholds

All four integrations reuse the conversation’s model and authentication. When the context passes the trigger, AFU summarizes earlier messages in the background with the current model, and later requests use the compacted history. Trigger = model window × trigger ratio. Defaults:

| Model window | Default ratio | Example trigger |
| --- | --- | --- |
| 1,000,000 tokens or more | 50% | 1,000,000 window → 500,000 |
| Under 1,000,000 tokens | 60% | 272,000 window → 163,200; 200,000 window → 120,000 |

The model window is detected automatically:

| Host | Where the window comes from |
| --- | --- |
| Claude Code | The window Claude Code passes to its status line command. AFU wraps that command to read it; your own status line keeps running unchanged |
| Codex | Codex's local model catalog cache |
| Pi / DSH | The model and window the host has selected |

If a window is still unknown, chat continues and `/afuctx:status` or `$afuctx-status` says so.

### Set the window or ratio manually

To compact earlier or later, or to set the model window, run `afuctx install` with options; see [Commands · When to compact](#commands).
