# AntAFuContext

<p align="center">
  <a href="README.md">English</a> | <a href="README.zh-CN.md">中文</a>
</p>

<p align="center">
  <strong>面向长对话的异步上下文压缩插件</strong> — <em>AntAFuContext 在后台整理历史，你可以继续当前任务。</em>
</p>

<p align="center"><sub>后台增量压缩 · 保留最近的消息和工具结果 · 沿用当前对话模型</sub></p>

<p align="center">
  <a href="https://www.npmjs.com/package/antafucontext/v/0.1.4-beta"><img src="https://img.shields.io/npm/v/antafucontext/beta" alt="npm 版本"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache%202.0-blue" alt="Apache License 2.0"></a>
  <a href="docs/architecture.md"><img src="https://img.shields.io/badge/docs-architecture-333" alt="架构文档"></a>
</p>

<p align="center">
  <code>npx antafucontext@beta install &lt;宿主&gt;</code><br>
  <sub>将 <code>&lt;宿主&gt;</code> 替换为 <code>claude</code>、<code>codex</code>、<code>pi</code> 或 <code>dsh</code>。选择 DSH 时，追加 <code>--profile &lt;配置名&gt;</code>。</sub>
</p>

<p align="center">
  <a href="#afu-claude" title="Claude Code"><img src="https://cdn.simpleicons.org/claude/D97757" height="26" alt="Claude Code"></a>&nbsp;
  <a href="#afu-codex" title="Codex CLI"><picture><source media="(prefers-color-scheme: dark)" srcset="https://api.iconify.design/simple-icons/openai.svg?color=white"><img src="https://api.iconify.design/simple-icons/openai.svg" height="26" alt="Codex CLI"></picture></a>&nbsp;
  <a href="#afu-pi" title="Pi"><picture><source media="(prefers-color-scheme: dark)" srcset="https://cdn.simpleicons.org/pi/FFFFFF"><img src="https://cdn.simpleicons.org/pi/000000" height="26" alt="Pi"></picture></a>&nbsp;
  <a href="#afu-dsh" title="DeepSeek Harness"><img src="https://cdn.simpleicons.org/deepseek/5786FE" height="26" alt="DeepSeek Harness"></a>
</p>

---

## 项目简介

AntAFuContext 为 Claude Code、Codex CLI、Pi 和 DeepSeek Harness（DSH）等 AI 编程助手的长对话提供异步压缩。你照常启动宿主、选择模型和对话。AFU 在后台用当前模型整理旧历史，摘要就绪后可供后续请求使用。

更多 Agent 支持（Hermes Agent、OpenCode、Muse Code、Qoder 等）持续更新中。

**0.1.4-beta** 新增对 DSH `0.4.0-rc.1` 的支持，修复临时启动时 AFU 命令不可用的问题。[更新日志](CHANGELOG.md)

<a id="results"></a>

## 评测效果

### LongMemEval-M · 跨会话记忆

在 LongMemEval-M 的 500 条样本上，分别比较四个宿主在不启动 AFU 插件（Native）和启用 AFU 插件两种情况下的表现。

**回答准确率**　启用 AFU 插件后，Claude Code 从 40% 升至 46%，Codex 从 43% 升至 44%，Pi 保持 35%，DSH 从 30% 降至 28%。

![四个宿主启用和未启用 AFU 插件时的回答准确率](docs/assets/longmemeval-native-afu-accuracy.svg)

**Token 用量**　按成功请求累计，启用 AFU 插件后，相比不启动插件少用 **45.92%–53.91%** 的 Token。Pi 降幅最大，准确率持平。Pi 的用量从约 836.33 亿降至 385.49 亿 Token（图中 1B = 10 亿 Token）。

![四个宿主成功请求的累计 Token 用量](docs/assets/longmemeval-native-afu-tokens.svg)

<a id="install"></a>

## 快速开始

先确认宿主已能正常对话，并准备好 npm、Node.js **22.19+（22.x）或 24+** 和 Python **3.11+**（需在 `PATH` 中）。在终端执行对应的安装命令（第一次 npx 会问一次是否安装，回车确认即可），新开会话时照常启动宿主。装好后，再加别的宿主、升级、卸载都用 `afuctx`，见[命令](#commands)。

| 宿主 | 系统 | 一键安装 | 安装后启动 | 实测版本 |
| --- | --- | --- | --- | --- |
| <a id="afu-claude"></a>Claude Code | macOS / Linux | `npx antafucontext@beta install claude` | `claude` |  |
| <a id="afu-codex"></a>Codex CLI | macOS / Linux | `npx antafucontext@beta install codex` | `codex` |  |
| <a id="afu-pi"></a>Pi | macOS / Linux | `npx antafucontext@beta install pi` | `pi` | 0.84.4、1.5.0 |
| <a id="afu-dsh"></a>DSH | macOS / Linux | `npx antafucontext@beta install dsh --profile YOUR_PROFILE` | `dsh --profile YOUR_PROFILE` | 0.2.2-rc.1 / 0.3.0-rc.5 / 0.4.0-rc.1 |
| Codex CLI | Windows 10/11¹ | `npx.cmd "antafucontext@beta" install codex` | `codex` | 待实机验证 |
| Pi | Windows 10/11¹ | `npx.cmd "antafucontext@beta" install pi` | `pi` | 待实机验证 |
| DSH | Windows 10/11¹ | `npx.cmd "antafucontext@beta" install dsh --profile YOUR_PROFILE` | `dsh --profile YOUR_PROFILE` | 待实机验证 |

- **macOS / Linux**：支持 Apple Silicon Mac 和 x64 Linux。安装后新开会话即可。
- **Windows¹** · 本版的 Codex CLI、Pi 和 DSH 接入仅供预览，尚未完成实机测试。
- **DSH** · 把 `YOUR_PROFILE` 换成实际使用的配置名，例如 `headless` 或 `web`。DSH 0.4.0-rc.1 需要 Node.js `^24.22.3 || >=26.13.1`。AFU 启动时检查压缩接口，缺少必要接口时提示并保留 DSH 原生压缩。上表仅列出实测版本。
- **安装说明**：平台验证范围、版本与镜像、重启后的启动方式、Pi / DSH 参数和已知问题，见[安装指南](docs/install-notes.zh-CN.md)。

### DSH 独立插件

同一个 profile 只选一种安装方式。如果用 DSH 管理[独立插件](https://www.npmjs.com/package/antafucontext-dsh-plugin/v/0.1.4-beta)，请跳过表中的 DSH 安装命令，依次运行以下两条命令。

```sh
npx antafucontext@beta install dsh --runtime-only
dsh plugin --profile YOUR_PROFILE add antafucontext-dsh-plugin@beta
```

### 从旧版升级

1. 运行 `afuctx update` 升级所有已接入的宿主。若找不到 `afuctx`，可用 `npx antafucontext@beta update`。
2. **仅限 DSH 独立插件**。上一步只更新插件依赖的 AFU 运行时。请为每个使用插件的 profile 重新执行上面的 `dsh plugin` 命令。
3. 重启宿主，新开会话。用 `afuctx status --brief` 查看版本。

<details>
<summary>从源码安装</summary>

在源码目录中运行以下命令，需要 Python **3.11+** 和 `uv`。

```sh
npm ci --ignore-scripts
python3 scripts/build_distribution.py --out dist/npm
cd dist/npm
archive=$(npm pack --silent) && npm install -g "./$archive"
afuctx install claude
```

首次执行 `afuctx` 会准备 Python 运行时，约半分钟。之后本页中的 `npx antafucontext@beta` 都可以换成 `afuctx`。

</details>

<a id="commands"></a>

## 命令

首次安装见[快速开始](#install)。安装后，在终端使用 `afuctx`。下表中的 `<宿主>` 为必填参数，`[宿主]` 为可选参数，可填 `claude`、`codex`、`pi` 或 `dsh`。

- **macOS / Linux**：命令位于 `~/.local/bin`。若终端找不到 `afuctx`，可用 `npx antafucontext@beta` 代替。查看最近会话请运行 `npx antafucontext@beta status --brief`。
- **Windows PowerShell**：将命令开头的 `afuctx` 换成 `npx.cmd "antafucontext@beta"`。查看最近会话请运行 `npx.cmd "antafucontext@beta" status --brief`。

| 命令 | 说明 |
| --- | --- |
| <a id="command-status"></a>**终端 · 状态和面板** | |
| `afuctx` | 查看最近会话 |
| `afuctx status [宿主]` | 查看接入状态、压缩进度和生效次数 |
| `afuctx status --brief` | 查看各宿主已装版本 |
| `afuctx status --json` | 导出完整状态 |
| `afuctx dashboard` | 打开本地面板，也可使用 `afuctx-admin`。 |
| `afuctx dashboard --prices <文件>` | 按自定义单价估算费用 |
| `afuctx --version` | 查看工具版本 |
| `afuctx --help` | 查看命令帮助 |
| **宿主会话 · 状态和面板** | |
| `/afuctx:status` | 在 Claude Code 会话中查看状态。 |
| `/afuctx:dashboard` | 在 Claude Code 会话中打开面板。 |
| `$afuctx-status` | 在 Codex CLI 会话中查看状态。 |
| `$afuctx-dashboard` | 在 Codex CLI 会话中打开面板。 |
| `/afuctx-status` | 在 Pi / DSH 会话中查看状态。 |
| `/afuctx-dashboard` | 在 Pi / DSH 会话中打开面板。 |
| **安装、升级和卸载** | |
| `afuctx install <宿主>` | 接入宿主或重新安装 |
| `afuctx install dsh --profile <名称>` | 接入指定的 DSH profile |
| `afuctx update` | 一次升级所有已装宿主 |
| `afuctx upgrade <宿主>` | 只升级一个宿主 |
| `afuctx remove <宿主>` | 卸载并恢复宿主配置 |
| `afuctx remove dsh --profile <名称>` | 从指定的 profile 移除直接安装的 AFU。 |
| **DSH 插件安装（依次执行）** | |
| `afuctx install dsh --runtime-only` | 准备 AFU 运行时。 |
| `dsh plugin --profile <名称> add antafucontext-dsh-plugin@beta` | 将插件添加到指定 profile。 |
| <a id="command-threshold"></a>**调整压缩时机（以 Codex 为例）** | |
| `afuctx install codex --ratio 0.3` | 在模型窗口的 30% 处触发 |
| `afuctx install codex --context-window 200000` | 指定模型窗口为 200,000 tokens |
| `afuctx install codex --context-window auto --ratio auto` | 恢复自动识别窗口和默认触发比例 |
| **排查和维护** | |
| `afuctx off [宿主]` | 宿主持续重连，先恢复直连 |
| `afuctx doctor [宿主]` | 检查宿主到模型的链路，并尝试修复 |
| `afuctx on [宿主]` | 修复后重新启用 AFU |
| `afuctx repair codex --network` | 为 Codex CLI 重新查找并验证网络代理。 |
| `afuctx repair claude --network` | 为 Claude Code 重新查找并验证网络代理。 |
| `afuctx gc --dry-run` | 预览可清理的旧运行时和日志 |
| `afuctx gc` | 清理预览中列出的旧运行时和日志。 |

### 配置说明

- **升级与卸载**：安装、升级和卸载命令会从 npm 获取最新 beta 版。升级 Claude Code 或 Codex 后新开会话即可生效，卸载后重启宿主。
- **模型窗口**：Claude Code 从状态栏读取，Codex CLI 从本地模型目录缓存读取，Pi 和 DSH 使用当前模型的窗口。窗口未知时仍可继续对话，可用 `afuctx status` 查看状态。
- **默认触发线**：模型窗口达到 100 万 tokens 时（含），按窗口的 50% 触发；小于 100 万时按 60% 触发。
- **手动调整**：`--context-window` 和 `--ratio` 可以一起设置。例如，200,000 tokens 的窗口配合 0.3 的比例，会在 60,000 tokens 时触发。新开会话后生效。

## 能力介绍

| 安装后能做什么 | 在一次对话中如何生效 |
| --- | --- |
| 后台生成摘要 | 到达阈值后，AFU 可以在后台整理旧历史，宿主继续处理当前会话。 |
| 保留后续对话 | 使用摘要前先检查它覆盖的历史。匹配时只替换已覆盖部分，保留之后的消息和工具结果。 |
| 复用当前模型 | 摘要请求沿用主对话的模型和认证，并尽量复用主请求的前缀。实际缓存命中取决于模型服务。 |

Claude Code 和 Codex CLI 通过本地网关接入。Pi 使用原生扩展，DSH 将压缩能力注册到安装时指定的 profile。

<a id="dashboard"></a>

## 可观测

在终端运行 `afuctx dashboard` 打开本地面板。只想确认宿主是否已接入、距离压缩阈值还有多远时，运行 `afuctx status` 即可。也可以直接在会话里使用[宿主命令](#command-status)。

<p align="center">
  <img src="docs/assets/dashboard-overview.jpg" width="85%" alt="本地面板总览：上方展示压缩指标，下方按会话展示状态（演示数据）" />
</p>

*本地面板总览（演示数据）*

### 查看一次压缩是否生效

在「总览」找到对应会话，点击标题进入「会话详情」。会话列表显示最近的压缩状态，详情里可以查看每次摘要的生成和使用记录。

- **压缩中**：后台正在生成摘要，会话可以继续。
- **摘要待用**：摘要已生成，正在等待后续请求或宿主使用。
- **已压缩**：Claude Code 和 Codex CLI 已用摘要替换历史，并收到模型的完整成功响应。Pi 记录模型请求使用摘要，DSH 记录宿主将摘要写入会话历史。
- **压缩失败**：在「会话详情」查看此次失败的记录；需要核对接入、版本或近期异常时，打开「运行状态」。

## 相关文档

[技术设计](docs/architecture.md) · [代码目录](docs/source-layout.md) · [模型切换](docs/host-model-follow.md) · [面板与费用](docs/local-dashboard.zh-CN.md) · [验收记录](docs/validation.md) · [Windows 原生 Claude Code](docs/windows-native-claude.md)

## 许可证

[Apache License 2.0](LICENSE)
