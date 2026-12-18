# Validation

See the [platform support table](install-notes.md#supported-systems) for the published support status. Windows preview support does not mean the integration has passed testing on Windows hardware.

To check how a host uses a summary, trace the request that generated it and the later request that used it. For Claude Code and Codex, a successful application receipt requires both `applied=true` and `upstream_success=true`. A running gateway or a generated summary alone does not establish that the host used it.

The repository includes [Claude Code and Codex](../scripts/smoke_native_clients.py), [Pi](../scripts/smoke_pi.py), and [DSH](../scripts/smoke_dsh.py) smoke tests. These use a local model fixture to check the integration; they do not measure live provider costs or answer quality.
