# AntAFuContext · Changelog / 更新日志

## 0.1.2-beta

### Fixed

- **macOS · Codex CLI and Claude Code** — Fixed a 502 after a successful network check on systems using proxy auto-configuration (PAC). When installation verified a direct connection after detecting PAC, the gateway now reuses that route instead of treating PAC as an HTTP proxy.
- AFU does not run PAC scripts. If the model requires a proxy, set `HTTPS_PROXY` to an approved proxy endpoint and run `afuctx doctor`. The DSH plugin version follows the main package with no change to DSH behavior.

### 修复

- **macOS · Codex CLI 和 Claude Code** — 修复开启 PAC 自动代理后，安装检测成功、对话却返回 502 的问题。安装时检测到 PAC 且已验证直连可用时，网关会复用该直连路线，不再把 PAC 当作 HTTP 代理。
- AFU 不执行 PAC 脚本。如果模型必须通过代理访问，请将 `HTTPS_PROXY` 设为获准使用的代理地址，再运行 `afuctx doctor`。DSH 插件仅同步版本号，功能不变。
