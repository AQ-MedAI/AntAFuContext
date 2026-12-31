# Installation notes

**English** · [简体中文](install-notes.zh-CN.md) · [Back to README](../README.md#install)

## Supported systems

| System | Claude Code | Codex CLI | Pi | DSH |
| --- | --- | --- | --- | --- |
| macOS (Apple Silicon) | ✅ | ✅ | ✅ | ✅ |
| Linux x64 | ✅ | ✅ | ✅ | ✅ |
| Windows 10/11 (PowerShell) | Not supported yet | Implemented, awaiting hardware testing | Implemented, awaiting hardware testing | Implemented, awaiting hardware testing |

- The first `afuctx` command sets up a private Python environment from your Python 3.11+, which takes about half a minute.
- Windows needs Python **3.11+** (`py -3` or `python` on `PATH`). Claude Code is not supported on Windows yet. Run the install commands in PowerShell with `npx.cmd` and a double-quoted package name. DSH bundles are linked with a directory junction, so no administrator rights or Developer Mode are needed.

## After installing

- Claude Code and Codex: start a new session.
- Pi: the extension loads in new sessions. With Pi **0.84.4**, pass `--provider` and `--model` on the Pi command line.
- Pi: needs `@earendil-works/pi-coding-agent` 0.84.3 to 1.x; tested with 0.84.4 and 1.5.0. When `~/.pi/agent/extensions/` holds another extension's `index.ts`, Pi loads only that file; AFU then lists its own extension in `settings.json` `extensions` (and removes only that entry on uninstall).
- DSH: The installer does not enforce a DSH version range. We tested 0.2.2-rc.1, 0.3.0-rc.5 and 0.4.0-rc.1. If the native engine lacks the required hooks, AFU warns and leaves compaction to DSH. DSH 0.4.0-rc.1 requires Node.js `^24.22.3 || >=26.13.1`. Replace `YOUR_PROFILE` with the profile to integrate, such as `headless` or `web`. You can also use DSH's own plugin command: run `npx antafucontext@beta install dsh --runtime-only` to prepare the runtime, then `dsh plugin --profile YOUR_PROFILE add antafucontext-dsh-plugin@beta`. Use one method per profile.
  - To upgrade, run `afuctx update`. For the standalone plugin, also repeat the `dsh plugin` command above for each profile using the plugin. Restart DSH after upgrading.
  - To remove AFU from one profile, run `npx antafucontext@beta remove dsh --profile YOUR_PROFILE` for a direct install or `dsh plugin --profile YOUR_PROFILE remove antafucontext-dsh-plugin` for the standalone plugin.

## After a reboot

Claude Code and Codex start the AFU gateway from their session hooks, so it comes back with the first session after a reboot. No reinstall is needed.

- Installation also registers a login service when the system allows it. If system policy refuses it (for example an endpoint-security rule on `~/Library/LaunchAgents`, or Linux without user systemd), installation completes and prints a notice.
- Codex runs only hooks you have trusted. The installer records trust for AFU's two Codex hooks, so the CLI and the desktop app run them without a prompt; `afuctx remove codex` withdraws it. If the installer reports ACTION NEEDED (Codex changed how it records trust), open `codex` in a terminal once and choose "Trust all and continue".

## Versions and npm mirrors

- The commands install the newest release tagged `beta` in your npm registry. Mirrors may take time to pick up a new beta.
- To install a release the day it is published, add the public registry to the first install only: `npx --registry=https://registry.npmjs.org antafucontext@beta install codex`. Later `afuctx install`, `update` and `remove` always fetch the latest beta from the public registry.
- The first npx run asks once whether to install antafucontext; press Enter.
- If npm reports `with a date before`, check `before` and `min-release-age`: with a rolling cooldown, retry after it expires; with a fixed cutoff, the effective policy must allow that publication date.

## Known issues and network notes

- **Do not use sudo**: AFU keeps everything in your home directory and never needs root. AFU refuses to run under `sudo`; if `~/.local/bin` is not on `PATH`, add it instead. If an earlier `sudo` run left files you cannot read, `afuctx doctor` names them; fix with `sudo chown -R "$(id -u):$(id -g)" ~/.local/share/afu-context`.
- **Node.js version**: npm prints `EBADENGINE` on Node.js 22.18 or older. The requirement is 22.19+ (22.x) or 24+; upgrade Node.js before installing.
- **Proxy**: if the host reaches its model through a proxy, start the host with its usual `HTTPS_PROXY` / `HTTP_PROXY` / `NO_PROXY`. AFU records the proxy seen by the installer or by the host's session hook (for Codex also `~/.codex/.env`) and the gateway uses it for later requests; an upgrade run from a shell without a proxy keeps the one already recorded. If `/afuctx:status` reports the upstream as unreachable, run `afuctx doctor`: it finds and verifies the proxy route again (or run only `afuctx repair codex --network`). AFU also searches again by itself after several failed requests in a row.
- **System proxy and this machine's address**: hosts reach AFU at `http://127.0.0.1`. If the system proxy does not exempt local addresses, the host's requests to AFU go through the proxy too and the host keeps reconnecting. Add `127.0.0.1` and `localhost` to the proxy app's bypass/exception list; install and `afuctx doctor` check this. Meanwhile `afuctx off` sends the host straight to its model, and `afuctx on` resumes.
- **Occasional Codex stall**: Codex through AFU occasionally stalls for about three minutes before reconnecting. The cause is not yet confirmed.
- **Codex conversations**: they keep working across install and removal. AFU routes Codex's built-in OpenAI provider (`openai_base_url`) instead of adding a provider. Upgrading from 0.1.2 rebinds the conversations created under its `afu_native` provider to `openai` so they can be resumed again (in the CLI and Codex Desktop); a conversation still open is skipped and handled on the next upgrade or install.
- **Codex `config.toml`**: install, `afuctx off` / `on` and removal write `config.toml` through Codex's own `codex app-server`, so Codex keeps the file valid; each write checks the file's version and retries up to 3 times if Codex is changing it at the same moment. An older Codex without this interface falls back to AFU writing the file after validating it. If Codex cannot read the file (for example a duplicate key), AFU leaves it unchanged and reports `HOST_CONFIG_INVALID`.
- **Removal**: your original file is restored byte for byte when you made no other change. If you edited the file after installing, removal reverts only the AFU entries and keeps your edits.
