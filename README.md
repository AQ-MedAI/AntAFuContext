# AntAFuContext

<p align="center">
  <a href="README.md">English</a> | <a href="README.zh-CN.md">中文</a>
</p>

<p align="center">
  <strong>Asynchronous context compaction for long conversations</strong> — <em>Keep working while AntAFuContext summarizes earlier messages.</em>
</p>

<p align="center"><sub>Incremental background summaries · Recent messages and tool results preserved · Uses your current model</sub></p>

<p align="center">
  <a href="https://www.npmjs.com/package/antafucontext/v/0.1.4-beta"><img src="https://img.shields.io/npm/v/antafucontext/beta" alt="npm version"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache%202.0-blue" alt="Apache License 2.0"></a>
  <a href="docs/architecture.md"><img src="https://img.shields.io/badge/docs-architecture-333" alt="Architecture guide"></a>
</p>

<p align="center">
  <code>npx antafucontext@beta install &lt;host&gt;</code><br>
  <sub>Replace <code>&lt;host&gt;</code> with <code>claude</code>, <code>codex</code>, <code>pi</code>, or <code>dsh</code>; for DSH, append <code>--profile &lt;name&gt;</code>.</sub>
</p>

<p align="center">
  <a href="#afu-claude" title="Claude Code"><img src="https://cdn.simpleicons.org/claude/D97757" height="26" alt="Claude Code"></a>&nbsp;
  <a href="#afu-codex" title="Codex CLI"><picture><source media="(prefers-color-scheme: dark)" srcset="https://api.iconify.design/simple-icons/openai.svg?color=white"><img src="https://api.iconify.design/simple-icons/openai.svg" height="26" alt="Codex CLI"></picture></a>&nbsp;
  <a href="#afu-pi" title="Pi"><picture><source media="(prefers-color-scheme: dark)" srcset="https://cdn.simpleicons.org/pi/FFFFFF"><img src="https://cdn.simpleicons.org/pi/000000" height="26" alt="Pi"></picture></a>&nbsp;
  <a href="#afu-dsh" title="DeepSeek Harness"><img src="https://cdn.simpleicons.org/deepseek/5786FE" height="26" alt="DeepSeek Harness"></a>
</p>

---

## Overview

AntAFuContext adds asynchronous conversation compaction to Claude Code, Codex CLI, Pi, DeepSeek Harness (DSH) and other AI coding assistants. Start your host and choose a model as usual. AFU uses that model to summarize earlier messages in the background so later requests can reuse the summary.

Support for more agents (Hermes Agent, OpenCode, Muse Code, Qoder, etc.) is coming soon.

**0.1.4-beta** supports DSH `0.4.0-rc.1` and restores AFU commands when launching DSH through AFU. [Changelog](CHANGELOG.md)

<a id="results"></a>

## Benchmark results

### LongMemEval-M · Cross-session memory

We evaluated each host on 500 LongMemEval-M samples both without the AFU plugin (Native) and with the plugin enabled.

**Answer accuracy.** With the AFU plugin enabled, Claude Code rose from 40% to 46% and Codex from 43% to 44%. Pi held steady at 35%, while DSH fell from 30% to 28%.

![Answer accuracy with and without the AFU plugin on each host](docs/assets/longmemeval-native-afu-accuracy.en.svg)

**Token usage.** Successful requests used **45.92%–53.91%** fewer tokens in total with the AFU plugin enabled. Pi saw the largest reduction, with accuracy holding steady. Pi usage fell from 83.63B to 38.55B tokens (B = billion).

![Total tokens used by successful requests on each host](docs/assets/longmemeval-native-afu-tokens.en.svg)

<a id="install"></a>

## Quick start

Start with a working host that can already send a message, plus npm, Node.js **22.19+ (22.x) or 24+** and Python **3.11+** on `PATH`. Run the install command for your host (the first npx run asks once to install the package; press Enter), then start a new session with its usual command. After that, add hosts, upgrade and remove with `afuctx`; see [Commands](#commands).

| Host | System | Install | Launch | Tested version |
| --- | --- | --- | --- | --- |
| <a id="afu-claude"></a>Claude Code | macOS / Linux | `npx antafucontext@beta install claude` | `claude` |  |
| <a id="afu-codex"></a>Codex CLI | macOS / Linux | `npx antafucontext@beta install codex` | `codex` |  |
| <a id="afu-pi"></a>Pi | macOS / Linux | `npx antafucontext@beta install pi` | `pi` | 0.84.4, 1.5.0 |
| <a id="afu-dsh"></a>DSH | macOS / Linux | `npx antafucontext@beta install dsh --profile YOUR_PROFILE` | `dsh --profile YOUR_PROFILE` | 0.2.2-rc.1 / 0.3.0-rc.5 / 0.4.0-rc.1 |
| Codex CLI | Windows 10/11¹ | `npx.cmd "antafucontext@beta" install codex` | `codex` | Awaiting hardware testing |
| Pi | Windows 10/11¹ | `npx.cmd "antafucontext@beta" install pi` | `pi` | Awaiting hardware testing |
| DSH | Windows 10/11¹ | `npx.cmd "antafucontext@beta" install dsh --profile YOUR_PROFILE` | `dsh --profile YOUR_PROFILE` | Awaiting hardware testing |

- **macOS / Linux**: Supports Apple Silicon Macs and x64 Linux. Start a new session after installation.
- **Windows¹** · Codex CLI, Pi and DSH are in preview for this release and await testing on Windows hardware.
- **DSH** · Replace `YOUR_PROFILE` with your profile name, such as `headless` or `web`. DSH 0.4.0-rc.1 requires Node.js `^24.22.3 || >=26.13.1`. AFU checks the compaction API at startup and warns you if it needs to keep native compaction. The table lists tested versions only.
- **Installation notes**: See the [installation guide](docs/install-notes.md) for platform validation, versions, registries, startup after reboot, Pi and DSH options, and known issues.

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

<details>
<summary>Install from source</summary>

From the source directory, run these commands with Python **3.11+** and `uv` installed.

```sh
npm ci --ignore-scripts
python3 scripts/build_distribution.py --out dist/npm
cd dist/npm
archive=$(npm pack --silent) && npm install -g "./$archive"
afuctx install claude
```

The first `afuctx` invocation prepares the Python runtime, which takes about half a minute. After that, you can use `afuctx` wherever this page shows `npx antafucontext@beta`.

</details>

<a id="commands"></a>

## Commands

For your first installation, see [Quick start](#install). After installation, run `afuctx` in your terminal. In the table, `<host>` is required and `[host]` is optional. Host names are `claude`, `codex`, `pi` and `dsh`.

- **macOS / Linux**: The command is installed in `~/.local/bin`. If your shell cannot find it, run the same subcommands with `npx antafucontext@beta`. To see recent sessions, run `npx antafucontext@beta status --brief`.
- **Windows PowerShell**: Replace the leading `afuctx` with `npx.cmd "antafucontext@beta"`. To see recent sessions, run `npx.cmd "antafucontext@beta" status --brief`.

| Command | Description |
| --- | --- |
| <a id="command-status"></a>**Terminal · Status and dashboard** | |
| `afuctx` | Show recent sessions. |
| `afuctx status [host]` | Show connection status, progress toward the compaction threshold and the number of compactions applied. |
| `afuctx status --brief` | Show installed versions by host. |
| `afuctx status --json` | Export the full status as JSON. |
| `afuctx dashboard` | Open the local dashboard (also available as `afuctx-admin`). |
| `afuctx dashboard --prices <file>` | Estimate costs using your own prices. |
| `afuctx --version` | Show the CLI version. |
| `afuctx --help` | Show command help. |
| **Inside a session · Status and dashboard** | |
| `/afuctx:status` | Show status in Claude Code. |
| `/afuctx:dashboard` | Open the dashboard from Claude Code. |
| `$afuctx-status` | Show status in Codex CLI. |
| `$afuctx-dashboard` | Open the dashboard from Codex CLI. |
| `/afuctx-status` | Show status in Pi or DSH. |
| `/afuctx-dashboard` | Open the dashboard from Pi or DSH. |
| **Install, upgrade and remove** | |
| `afuctx install <host>` | Connect or reinstall a host. |
| `afuctx install dsh --profile <name>` | Connect a specific DSH profile. |
| `afuctx update` | Update all installed hosts. |
| `afuctx upgrade <host>` | Upgrade a single host. |
| `afuctx remove <host>` | Remove the integration and restore the host configuration. |
| `afuctx remove dsh --profile <name>` | Remove a direct AFU installation from the specified DSH profile. |
| **Install through DSH's plugin manager (run in order)** | |
| `afuctx install dsh --runtime-only` | Prepare the AFU runtime. |
| `dsh plugin --profile <name> add antafucontext-dsh-plugin@beta` | Add the plugin to the named profile. |
| <a id="command-threshold"></a>**Adjust the compaction threshold (Codex examples)** | |
| `afuctx install codex --ratio 0.3` | Trigger compaction at 30% of the model window. |
| `afuctx install codex --context-window 200000` | Set the model window to 200,000 tokens. |
| `afuctx install codex --context-window auto --ratio auto` | Restore automatic window detection and the default trigger ratio. |
| **Troubleshooting and maintenance** | |
| `afuctx off [host]` | Switch to a direct model connection if the host keeps reconnecting. |
| `afuctx doctor [host]` | Check the connection from host to model and attempt repairs. |
| `afuctx on [host]` | Re-enable AFU after a repair. |
| `afuctx repair codex --network` | Rediscover and verify the network proxy for Codex CLI. |
| `afuctx repair claude --network` | Rediscover and verify the network proxy for Claude Code. |
| `afuctx gc --dry-run` | Preview old runtimes and logs eligible for cleanup. |
| `afuctx gc` | Remove the items shown in the cleanup preview. |

### Configuration notes

- **Upgrades and removal**: The install, upgrade and removal commands use the latest beta from npm. After upgrading Claude Code or Codex, start a new session. After removal, restart the host.
- **Model window**: AFU reads the window size from the Claude Code status line, the local model catalog in Codex CLI, or the selected model in Pi and DSH. You can keep chatting when the window size is unknown. Run `afuctx status` to check.
- **Default threshold**: Compaction starts at 50% of the model window for windows of one million tokens or more, and at 60% for smaller windows.
- **Manual settings**: Combine `--context-window` and `--ratio` to set the threshold. For example, a 200,000-token window with a ratio of 0.3 triggers at 60,000 tokens. Start a new session to apply the change.

## How it works

| Feature | What happens during a conversation |
| --- | --- |
| Background summaries | When the context reaches the threshold, AFU summarizes earlier history while the host continues the session. |
| Recent messages and tool results | Before using a summary, AFU checks that the history it covers still matches. It replaces only that portion and keeps subsequent messages and tool results. |
| Use the current model | Summary requests use the conversation's model and credentials and reuse the main request's prefix where possible. Actual cache hits depend on the provider. |

Claude Code and Codex CLI connect through a local gateway. Pi uses a native extension. DSH registers compaction with the profile selected at installation.

<a id="dashboard"></a>

## Observability

Run `afuctx dashboard` in a terminal to open the local dashboard. For a quick check of the host connection and how close the context is to the compaction threshold, run `afuctx status`. You can also use the [commands inside your host session](#command-status).

<p align="center">
  <img src="docs/assets/dashboard-overview.en.jpg" width="85%" alt="Local dashboard with compaction metrics above the session list (demo data)" />
</p>

*Local dashboard overview (demo data).*

### Check whether a summary was used

Select a session in **Overview** to open its details. The session list shows the latest compaction state. Session details show when each summary was generated and used.

- **Compacting**: AFU is generating a summary in the background. You can keep chatting.
- **Summary ready**: The summary is available for a subsequent request or for the host to use.
- **Compacted**: In Claude Code and Codex CLI, a request used the summary and received a complete, successful model response. Pi records when a model request uses the summary. DSH records when the host writes it into session history.
- **Failed**: Open session details to inspect the failed attempt. Check runtime status for host connections, versions and recent errors.

## Related documentation

[Architecture](docs/architecture.md) · [Source layout](docs/source-layout.md) · [Model switching](docs/host-model-follow.md) · [Dashboard and costs](docs/local-dashboard.md) · [Validation](docs/validation.md) · [Native Claude Code on Windows](docs/windows-native-claude.md)

## License

[Apache License 2.0](LICENSE)
