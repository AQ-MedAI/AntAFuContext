# AntAFuContext · Changelog / 更新日志

## 0.1.4-beta

### Changed

- **DSH** — Removed DSH version restrictions from the installer and plugins. AFU checks the compaction API at startup and keeps the native engine if required hooks are missing. Fixed missing AFU commands on `0.4.0-rc.1`.
- **Upgrade** — Run `afuctx update`. If you installed the standalone plugin, also run `dsh plugin --profile YOUR_PROFILE add antafucontext-dsh-plugin@beta` and restart DSH.

### 变更

- **DSH** — 安装器和插件取消 DSH 版本限制。启动时检查压缩接口，缺少必要接口时保留原生压缩。修复 `0.4.0-rc.1` 临时启动时 AFU 命令被禁用的问题。
- **升级** — 运行 `afuctx update`。使用独立插件时，还需执行 `dsh plugin --profile YOUR_PROFILE add antafucontext-dsh-plugin@beta` 并重启 DSH。

## 0.1.3-beta

### Added

- **DSH** — Added support for DSH 0.3.x while retaining compatibility with 0.2.2. Both the installer and the standalone plugin check the host version. Compaction uses the running DSH instance.

### 新增

- **DSH** — 新增对 DSH 0.3.x 的支持，继续兼容 0.2.2。安装器和独立插件均会检查宿主版本，压缩时使用当前运行的 DSH 实例。

## 0.1.2-beta

### Fixed

- **macOS · Codex CLI and Claude Code** — Fixed a 502 after a successful network check on systems using proxy auto-configuration (PAC). When installation verified a direct connection after detecting PAC, the gateway now reuses that route instead of treating PAC as an HTTP proxy.
- AFU does not run PAC scripts. If the model requires a proxy, set `HTTPS_PROXY` to an approved proxy endpoint and run `afuctx doctor`. The DSH plugin version follows the main package with no change to DSH behavior.

### 修复

- **macOS · Codex CLI 和 Claude Code** — 修复开启 PAC 自动代理后，安装检测成功、对话却返回 502 的问题。安装时检测到 PAC 且已验证直连可用时，网关会复用该直连路线，不再把 PAC 当作 HTTP 代理。
- AFU 不执行 PAC 脚本。如果模型必须通过代理访问，请将 `HTTPS_PROXY` 设为获准使用的代理地址，再运行 `afuctx doctor`。DSH 插件仅同步版本号，功能不变。
