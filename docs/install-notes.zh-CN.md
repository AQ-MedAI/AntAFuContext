# 安装说明

[English](install-notes.md) · **简体中文** · [返回 README](../README.zh-CN.md#install)

## 支持的系统

| 系统 | Claude Code | Codex CLI | Pi | DSH |
| --- | --- | --- | --- | --- |
| macOS（Apple Silicon） | ✅ | ✅ | ✅ | ✅ |
| Linux x64 | ✅ | ✅ | ✅ | ✅ |
| Windows 10/11（PowerShell） | 暂不支持 | 已实现，待实机验收 | 已实现，待实机验收 | 已实现，待实机验收 |

- 首次执行 `afuctx` 会用本机 Python 3.11+ 创建专用运行环境，约半分钟。
- Windows 需本机 Python **3.11+**（`py -3` 或 `PATH` 中的 `python`）。Claude Code 暂不支持 Windows。在 PowerShell 中执行安装命令时用 `npx.cmd`，并给包名加双引号。DSH 的 bundle 用目录联接（junction）链接，不需要管理员权限或开发者模式。

## 安装后

- Claude Code 和 Codex：安装后新开会话。
- Pi：扩展在新开的会话里自动加载。Pi **0.84.4** 可直接传 `--provider` 和 `--model`。
- Pi：需要 `@earendil-works/pi-coding-agent` 0.84.3 到 1.x，已实测 0.84.4 和 1.5.0。如果 `~/.pi/agent/extensions/` 里已有别的扩展的 `index.ts`，Pi 只会加载它；AFU 安装时会把自己的扩展路径加到 `settings.json` 的 `extensions` 里（卸载时只删这一项）。
- DSH：AFU 不按 DSH 版本号限制安装，已实测 0.2.2-rc.1、0.3.0-rc.5 和 0.4.0-rc.1。若原生引擎缺少必要接口，AFU 会提示并保留 DSH 原生压缩。DSH 0.4.0-rc.1 需要 Node.js `^24.22.3 || >=26.13.1`。把 `YOUR_PROFILE` 换成要接入的 profile，例如 `headless` 或 `web`。也可以用 DSH 自己的插件命令安装：先运行 `npx antafucontext@beta install dsh --runtime-only` 准备运行时，再运行 `dsh plugin --profile YOUR_PROFILE add antafucontext-dsh-plugin@beta`。同一 profile 只能用其中一种方式。
  - 升级时运行 `afuctx update`。若使用独立插件，还需为每个使用插件的 profile 重新执行上面的 `dsh plugin` 命令。升级后重启 DSH。
  - 从指定 profile 移除 AFU 时，直接安装的用户运行 `npx antafucontext@beta remove dsh --profile YOUR_PROFILE`，独立插件用户运行 `dsh plugin --profile YOUR_PROFILE remove antafucontext-dsh-plugin`。

## 重启后

Claude Code 和 Codex 会在会话启动时通过 hook 拉起 AFU 网关，重启电脑后打开第一个会话即可恢复，无需重新安装。

- 系统允许时，安装还会注册开机自启。若被系统策略拒绝（例如终端安全软件禁止写入 `~/Library/LaunchAgents`，或 Linux 没有用户级 systemd），安装照常完成并给出提示。
- Codex 只执行你信任过的 hook。安装时 AFU 会为自己的两个 Codex hook 写入信任记录，CLI 和桌面端都无需再确认；`afuctx remove codex` 会撤销。若安装输出提示 ACTION NEEDED（Codex 改了信任记录的方式），请在终端打开一次 `codex`，选择“Trust all and continue”。

## 版本与 npm 镜像

- 安装命令从当前 npm 源获取带有 `beta` 标签的最新版本。镜像源同步新版本可能有延迟。
- 想立刻装到刚发布的版本，在第一次安装时临时加上公网源：`npx --registry=https://registry.npmjs.org antafucontext@beta install codex`。之后的 `afuctx install`、`update`、`remove` 都直接从公网 npm 取最新 beta 版，不需要再加。
- 第一次运行 npx 会问一次是否安装 antafucontext，回车确认即可。
- 如果报错含 `with a date before`，请核对 npm 的 `before` 或 `min-release-age`：使用滚动冷却期时，等该版本满足期限后重试；设置了固定截止日期时，需使用允许安装该版本的策略。

## 已知问题与网络说明

- **不要用 sudo**：AFU 的文件都在你的 HOME 目录下，不需要 root。AFU 会拒绝在 `sudo` 下运行；`~/.local/bin` 不在 `PATH` 里时请把它加进 `PATH`，不要改用 sudo。以前用 sudo 运行过、留下读不了的文件时，`afuctx doctor` 会列出来，用 `sudo chown -R "$(id -u):$(id -g)" ~/.local/share/afu-context` 收回。
- **Node.js 版本**：22.18 及更早版本安装时 npm 会提示 `EBADENGINE`。要求为 22.19+（22.x）或 24+，请先升级 Node.js。
- **代理**：宿主需要通过代理访问模型时，照常在设置了 `HTTPS_PROXY` / `HTTP_PROXY` / `NO_PROXY` 的终端启动宿主即可。AFU 会记录安装命令或宿主会话 hook 看到的代理（Codex 还会读取 `~/.codex/.env`），网关之后的请求都会使用它；在没有代理的终端里升级，也会沿用已记录的代理。若 `/afuctx:status` 提示上游不可达，运行 `afuctx doctor`：它会重新查找并验证代理路线（也可以只运行 `afuctx repair codex --network`）。AFU 连续几次连不上模型服务时也会自动重新查找。
- **系统代理与本机地址**：宿主经 `http://127.0.0.1` 连到 AFU。若系统代理没有放行本机地址，宿主连 AFU 也会绕到代理，表现为一直重连。请在代理软件的例外 / 绕过列表里加入 `127.0.0.1` 和 `localhost`；安装和 `afuctx doctor` 会检查并提示。出问题时可以先 `afuctx off` 让宿主直连模型，修好后 `afuctx on`。
- **Codex 偶发停顿**：经 AFU 使用 Codex 时，偶尔会停顿约三分钟后重连，原因尚未确认。
- **Codex 历史会话**：安装和移除前后都能继续。AFU 改的是 Codex 内置 OpenAI provider 的地址（`openai_base_url`），不新增 provider。从 0.1.2 升级时，会把 0.1.2 在 `afu_native` provider 下创建的会话改回 `openai`，CLI 和 Codex Desktop 都能重新打开；仍在使用的会话会跳过，下次升级或安装时再处理。
- **Codex 的 `config.toml`**：安装、`afuctx off` / `on`、移除时，AFU 通过 Codex 自带的 `codex app-server` 写 `config.toml`，由 Codex 自己保证格式正确；写入时检查版本，Codex 同时在改就重试，最多 3 次。Codex 太旧、没有这个接口时，退回 AFU 自己写并先验证格式。Codex 读不了这个文件时（比如已有重复的键），AFU 不会改它，会报 `HOST_CONFIG_INVALID`。
- **移除**：若你没有改过配置文件，会逐字节恢复原文件；若安装后改过，只撤销 AFU 的条目，保留你的修改。
