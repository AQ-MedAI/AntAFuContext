# Source layout / 代码目录

Two layers have distinct responsibilities:

- **`src/afu_host_integrations/` — host integration / 宿主接入层**: how to launch or extend each host and communicate with the shared worker.
- **`src/afu_protocol_adapters/` — protocol adaptation / 协议适配层**: message conversion, safe history boundaries and summary provider protocols. This layer does not install or launch a host.

```text
src/
├── afu_host_integrations/
│   ├── claude/                 # Python: launch routing and configuration names
│   ├── codex/                  # Python: Responses launch routing and configuration names
│   ├── pi/                     # TypeScript: native extension and lifecycle hooks
│   ├── dsh/                    # TypeScript: compaction provider and idle preparation
│   └── shared/runtime-client/  # TypeScript: worker transport, prefix and usage helpers
├── afu_protocol_adapters/
│   ├── claude/                 # Messages, transcript boundary, budget and usage
│   ├── codex/                  # Responses safe history boundary
│   ├── pi/                     # Pi JSON message conversion
│   ├── dsh/                    # DSH JSON message conversion
│   ├── providers/              # Anthropic/OpenAI compression clients and TLS
│   └── shared/                 # Shared history validation and conformance
├── afu_context/                # Shared CLI, gateway, installation, services and diagnostics
├── afu_context_compact/        # Compression orchestration and artifact lifecycle
└── afu_context_compact_adapters/ # Legacy Python import aliases only
```

Claude Code and Codex use a local gateway, so their host directories contain Python launch/configuration entry points. Pi and DSH provide native extension interfaces, so their host directories contain TypeScript packages. Shared service installation remains in `afu_context/native_install.py`; gateway forwarding remains in `afu_context/local_proxy.py`. These are shared infrastructure, not duplicate per-host implementations.

Claude Code/Codex 通过本地网关接入，Pi/DSH 通过宿主扩展接口接入，因此语言和文件数量不同。四个平台都有明确入口，不为了目录对称复制公共服务逻辑。

## Compatibility / 兼容性

- CLI commands, npm package names, configuration locations and installed service module entry points remain unchanged.
- Existing `afu_context_compact_adapters.*` Python imports alias the canonical modules, preserving class and module identity.
- Source consumers should use the new paths. Pi/DSH source paths moved from `runtime-adapters/` to `src/afu_host_integrations/`; installations built from older releases keep their own files untouched.
- The wheel contains Python modules and dashboard assets. The distribution builder separately includes compiled JavaScript, without TypeScript source, tests or `node_modules`.
- Rebuild with `npm ci --ignore-scripts && npm run build` after switching an existing checkout to this layout; this refreshes workspace links.
