# AntAFuContext · 本地异步上下文压缩

[English](https://unpkg.com/antafucontext@0.1.4-beta/README.md) · **简体中文** · [npm](https://www.npmjs.com/package/antafucontext/v/0.1.4-beta) · [一键安装](#install) · [评测效果](#results) · [Web 面板](#dashboard)

长对话里，同一段工具输出可能随每次请求反复发送。AFU 用宿主当前的模型在后台整理已经结束的对话。摘要就绪后，下一次合适的请求可以用摘要替换旧历史，同时保留之后发生的工具调用和新消息。

## AFU 如何压缩对话

| 时机 | AFU 的行为 |
| --- | --- |
| 达到压缩阈值 | 后台生成摘要，当前会话可以继续。 |
| 下一次使用历史 | 检查摘要覆盖的对话前缀是否仍然匹配，匹配才替换。 |
| 使用之后 | 记录模型请求成功回执或宿主提交结果，面板区分已生成与已应用。 |

<a id="install"></a>

## 快速开始

**0.1.4-beta** 新增对 DSH `0.4.0-rc.1` 的支持，修复临时启动时 AFU 命令不可用的问题。[更新日志](https://unpkg.com/antafucontext@0.1.4-beta/CHANGELOG.md)

先安装并登录要使用的宿主，准备 npm、Node.js **22.19+（22.x）或 24+** 和 Python **3.11+**（需在 `PATH` 中）。选一行，在终端执行安装命令（第一次 npx 会问一次是否安装，回车确认即可），然后按“安装后启动”一列的命令启动。装好后，再加别的宿主、升级、卸载都用 `afuctx`，见[命令](#commands)。

| 宿主 | 系统 | 一键安装 | 安装后启动 | 实测版本 |
| --- | --- | --- | --- | --- |
| <a id="afu-claude"></a>Claude Code | macOS / Linux | `npx antafucontext@beta install claude` | `claude` | 2.1.293 |
| <a id="afu-codex"></a>Codex CLI | macOS / Linux | `npx antafucontext@beta install codex` | `codex` | 0.153.4 |
| <a id="afu-pi"></a>Pi | macOS / Linux | `npx antafucontext@beta install pi` | `pi` | 0.84.4、1.5.0 |
| <a id="afu-dsh"></a>DSH | macOS / Linux | `npx antafucontext@beta install dsh --profile YOUR_PROFILE` | `dsh --profile YOUR_PROFILE` | 0.2.2-rc.1 / 0.3.0-rc.5 / 0.4.0-rc.1 |
| Codex CLI | Windows 10/11¹ | `npx.cmd "antafucontext@beta" install codex` | `codex` | 待实机验证 |
| Pi | Windows 10/11¹ | `npx.cmd "antafucontext@beta" install pi` | `pi` | 待实机验证 |
| DSH | Windows 10/11¹ | `npx.cmd "antafucontext@beta" install dsh --profile YOUR_PROFILE` | `dsh --profile YOUR_PROFILE` | 待实机验证 |

支持 macOS（Apple Silicon）和 x64 Linux；安装后新开会话即可。

把 `YOUR_PROFILE` 换成实际使用的配置名，例如 `headless` 或 `web`。DSH 0.4.0-rc.1 需要 Node.js `^24.22.3 || >=26.13.1`。AFU 启动时检查压缩接口，缺少必要接口时提示并保留 DSH 原生压缩。上表仅列出实测版本。

¹ Windows：Codex CLI、Pi、DSH 已实现，但尚未在 Windows 实机测试，本版本仅供预览。请在 PowerShell 中执行，命令里的 `npx.cmd` 和包名两侧的双引号都不能省。Claude Code 暂不支持 Windows。

验证范围、版本与镜像、重启后的启动方式、Pi / DSH 参数和已知问题见 [安装说明](https://unpkg.com/antafucontext@0.1.4-beta/docs/install-notes.zh-CN.md)。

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

<a id="commands"></a>

## 命令

装好后在终端用 `afuctx`。它在首次安装任一宿主后放到 `~/.local/bin`，目录不存在时自动创建；不改 shell 配置（目录不在 `PATH` 时，安装程序会提示把 `export PATH="$HOME/.local/bin:$PATH"` 加到 `~/.bashrc` 或 `~/.zshrc`），不覆盖你已有的同名命令，移除最后一个宿主时一并删除。没有 `afuctx` 时（Windows，或 `~/.local/bin` 不在 `PATH` 中），把 `afuctx` 换成 `npx antafucontext@beta`；Windows PowerShell 用 `npx.cmd "antafucontext@beta"`。

查看最近会话请运行 `npx antafucontext@beta status --brief`。 Windows PowerShell 下使用 `npx.cmd "antafucontext@beta" status --brief`。

下面的"宿主"是 `claude`、`codex`、`pi` 或 `dsh`；直接安装 DSH 时加 `--profile 名称`。

### 安装、升级、卸载

| 命令 | 作用 |
| --- | --- |
| `npx antafucontext@beta install 宿主` | 第一次安装 |
| `afuctx install 宿主` | 再加一个宿主 |
| `afuctx install dsh --runtime-only` | 只准备运行时，配合 `dsh plugin --profile 名称 add antafucontext-dsh-plugin@beta` 使用 |
| `afuctx update` | 把已装的所有宿主一次升级到最新 beta 版，按安装时的设置逐个升级，并打印每个的版本变化 |
| `afuctx upgrade 宿主` | 只升级一个宿主 |
| `afuctx remove 宿主` | 卸载，宿主配置恢复成安装前的样子；DSH 加 `--profile` 只移除一个 profile，省略则移除全部 |

`afuctx install`、`update`、`upgrade`、`remove` 会自动从 npm 取最新 beta 版执行。升级 Claude Code 或 Codex 后新开会话即用上新版；卸载后重启宿主。

### 查看状态和面板

| 命令 | 作用 |
| --- | --- |
| `afuctx` | 最近几个会话的简要状态 |
| `afuctx status [宿主]` | 是否接入、当前上下文离触发线多远、已压缩几次；`--brief` 简要（含各宿主装的版本），`--json` 完整信息 |
| `afuctx dashboard` | 打开本地面板（同 `afuctx-admin`）；`--prices 文件` 用自己的单价估算费用 |
| `afuctx --version` / `afuctx --help` | 版本号 / 帮助 |

宿主会话里：

| 宿主 | 查看状态 | 打开面板 |
| --- | --- | --- |
| Claude Code | `/afuctx:status` | `/afuctx:dashboard` |
| Codex | `$afuctx-status` | `$afuctx-dashboard` |
| Pi / DSH | `/afuctx-status` | `/afuctx-dashboard` |

### 调整压缩时机

| 命令 | 作用 |
| --- | --- |
| `afuctx install 宿主 --ratio 0.3` | 提前或推迟压缩，取值 0 到 1 之间 |
| `afuctx install 宿主 --context-window 200000` | 手动指定模型窗口 |
| `afuctx install 宿主 --context-window auto --ratio auto` | 恢复自动 |

两个参数可以一起用，例如 `--context-window 200000 --ratio 0.3` 即在 60,000 tokens 触发。改完后新开会话生效。

### 排查和维护

| 命令 | 作用 |
| --- | --- |
| `afuctx doctor [宿主]` | 检查"宿主 → AFU → 模型"整条链路，能修的直接修，修不了的给出具体步骤 |
| `afuctx off [宿主]` | 暂停：宿主直连模型，AFU 的安装、日志、摘要都保留 |
| `afuctx on [宿主]` | 恢复 |
| `afuctx repair codex --network` | 重新查找并验证连到模型服务的代理（Claude Code 用 `repair claude`） |
| `afuctx gc --dry-run` | 查看可清理的旧版本运行时和日志；去掉 `--dry-run` 才会真正清理 |

## 出问题时怎么办

| 现象 | 先做 |
| --- | --- |
| 装了以后宿主连不上、一直重连 | `afuctx off`，宿主立即恢复直连模型；之后运行 `afuctx doctor` 查原因，修好后 `afuctx on` |
| 状态提示连不上模型服务 | `afuctx doctor`（只查网络也可以 `afuctx repair codex --network`） |
| 代理软件导致连不上本机 AFU | 在代理软件的例外 / 绕过列表里加入 `127.0.0.1` 和 `localhost`；`afuctx doctor` 会检查 |
| 安装报 `UPSTREAM_UNREACHABLE` | AFU 连不上模型服务，什么都没改；在设置了代理（`HTTPS_PROXY`）的终端里重新安装 |
| 报 `HOST_CONFIG_INVALID` | Codex 自己读不了 `~/.codex/config.toml`（比如有重复的键），AFU 没有改动它；用编辑器修好后重试 |
| 报 `CONFIGURATION_CONFLICT` | 执行期间 Codex 或你正在改配置，AFU 没有覆盖；稍后重试 |
| 配置或 hook 被改坏 | 重新执行安装命令 |
| 重启后不压缩 | 开一次宿主会话（hook 会拉起 AFU） |
| 彻底不用 | `remove`，宿主配置恢复成安装前的样子 |

AFU 连续几次连不上模型服务时，会自动重新查找并验证一条能用的网络路线（只改 AFU 自己的记录），面板里能看到。

<a id="results"></a>

## 评测效果

### LongMemEval-M · 跨会话记忆

在 LongMemEval-M 的 500 条样本上，分别比较四个宿主在不启动 AFU 插件（Native）和启用 AFU 插件两种情况下的表现。

**回答准确率**　启用 AFU 插件后，Claude Code 从 40% 升至 46%，Codex 从 43% 升至 44%，Pi 保持 35%，DSH 从 30% 降至 28%。

![四个宿主启用和未启用 AFU 插件时的回答准确率](https://unpkg.com/antafucontext@0.1.4-beta/docs/assets/longmemeval-native-afu-accuracy.svg)

**Token 用量**　按成功请求累计，启用 AFU 插件后，相比不启动插件少用 **45.92%–53.91%** 的 Token。Pi 降幅最大，准确率持平。Pi 的用量从约 836.33 亿降至 385.49 亿 Token（图中 1B = 10 亿 Token）。

![四个宿主成功请求的累计 Token 用量](https://unpkg.com/antafucontext@0.1.4-beta/docs/assets/longmemeval-native-afu-tokens.svg)

<a id="dashboard"></a>

## Web 面板：查看压缩是否生效

### 打开面板

在宿主会话里或终端里打开，命令见[命令 · 查看状态和面板](#commands)。

- 面板在后台运行，不占用终端；再次打开会复用同一个面板，30 分钟没有页面打开时自动退出。
- 默认暗色主题，右上角可切换亮色、跟随系统和中英文。

### 查看当前会话

用 `afuctx status` 或宿主会话里的状态命令（见[命令](#commands)）。会显示 AFU 是否已接入、当前上下文距离压缩触发线还有多少，以及已经生效的压缩次数。

### 面板内容

- **总览**：节省的 token 和生效的压缩次数，以及对话输入、缓存命中率、压缩消耗和活跃会话；下方每个对话一行，显示标题、压缩状态，以及距离触发压缩还差多少的进度条。
- **会话详情**：上下文在每次压缩后的回落、每次压缩的耗时和节省量，以及缓存命中率。宿主把一个对话分成多段时（子代理、起标题请求、宿主自己压缩后），这里会列出各段。
- **运行状态**：接入情况、版本和异常记录。

每次压缩分三步记录：**请求已接入 → 摘要已生成 → 摘要已应用**。Claude Code 和 Codex 的“已应用”表示替换历史后的请求已收到完整成功响应；Pi 表示已有模型请求用摘要替换了它覆盖的历史；DSH 表示宿主已把摘要写入会话历史。摘要在后台生成，不影响对话。模型未返回的缓存用量显示为未知；节省量按模型服务对未压缩请求报告的实际 token 数校准，与费用一样都是估算，不是供应商账单。需要估算费用时，可按会话提供输入、输出和缓存单价，见[面板与费用](https://unpkg.com/antafucontext@0.1.4-beta/docs/local-dashboard.zh-CN.md)。

![AFU 本地面板的总览页（暗色）](https://unpkg.com/antafucontext@0.1.4-beta/docs/assets/dashboard-overview.jpg)

*截图为演示数据。*

## 模型与压缩阈值

四个平台都复用主对话的模型和认证。上下文超过触发线时，AFU 在后台用当前模型生成摘要，之后的请求改用压缩后的历史。触发线 = 模型窗口 × 触发比例，默认如下：

| 模型窗口 | 默认触发比例 | 触发线示例 |
| --- | --- | --- |
| 1,000,000 tokens 及以上 | 50% | 1,000,000 窗口 → 500,000 |
| 小于 1,000,000 tokens | 60% | 272,000 窗口 → 163,200；200,000 窗口 → 120,000 |

模型窗口自动获取，不需要手动配置：

| 宿主 | 窗口从哪来 |
| --- | --- |
| Claude Code | Claude Code 传给状态栏命令的模型窗口。AFU 包装这条命令来读取，你原来的状态栏照常运行、显示不变 |
| Codex | Codex 本地的模型目录缓存 |
| Pi / DSH | 宿主当前选择的模型和窗口 |

窗口仍未知时聊天照常进行，`/afuctx:status` 或 `$afuctx-status` 会提示。

### 手动指定窗口和调整比例

提前或推迟压缩、手动指定模型窗口，用 `afuctx install` 加参数，见[命令 · 调整压缩时机](#commands)。
