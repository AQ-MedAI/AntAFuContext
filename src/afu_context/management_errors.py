"""Allowlisted diagnostics; never persist exception messages or configuration."""
import errno
import subprocess


def diagnostic(error, phase):
    # exception strings may contain credentials/URLs. Only fixed codes
    # are exposed; unknown exceptions are represented by a generic code.
    known = {
        'invalid_context_window': ('INVALID_CONTEXT_WINDOW', 'Use a positive token count or auto.'),
        'invalid_trigger_ratio': ('INVALID_TRIGGER_RATIO', 'Use a ratio between 0 and 1, or auto.'),
        'upgrade_user_edit_conflict': ('CONFIGURATION_CONFLICT', 'Review user edits before retrying this installation.'),
        'upgrade_pointer_changed': ('CONFIGURATION_CONFLICT', 'Review the installation pointer before retrying.'),
        'configuration changed during preparation': ('CONFIGURATION_CONFLICT', 'Retry after concurrent configuration editing has finished.'),
        'config_version_conflict': ('CONFIGURATION_CONFLICT', 'Codex kept changing its config.toml; retry after it has settled.'),
        'codex_rejected_config': ('HOST_CONFIG_INVALID', 'Codex cannot read its config.toml (for example a duplicate key); fix the file in an editor and retry.'),
        'host settings changed; upgrade refused': ('CONFIGURATION_CONFLICT', 'Review host settings before retrying.'),
        'owned hook changed; upgrade refused': ('CONFIGURATION_CONFLICT', 'Review hook edits before retrying.'),
        'registered gateway did not become healthy': ('SERVICE_START_FAILED', 'Inspect this installation service and retry; existing sessions are retained.'),
        'missing_adapter': ('ADAPTER_MISSING', 'Reinstall the AFU package.'),
    }
    code, hint = known.get(str(error), ('MANAGEMENT_FAILED', 'Run status for the target host and inspect the local installation.'))
    if str(error).startswith('cannot reach ') and 'nothing was changed' in str(error):
        # Raised before the host is changed when the gateway's probe of the
        # model service fails; usually a proxy the installing shell lacks.
        code, hint = 'UPSTREAM_UNREACHABLE', ('The model service could not be reached, so nothing was changed. '
                                              'Run the install from a terminal with your proxy set (HTTPS_PROXY), then retry.')
    if isinstance(error, PermissionError):
        code, hint = 'PERMISSION_DENIED', ('A file in the AFU state or host configuration directory belongs to another user, '
                                         'usually after running afuctx, npx or a host under sudo. Run: '
                                         'sudo chown -R "$(id -u):$(id -g)" ~/.local/share/afu-context, then retry without sudo.')
    elif isinstance(error, OSError) and error.errno == errno.ENOSPC:
        code, hint = 'DISK_FULL', 'Free disk space and retry the same operation.'
    elif isinstance(error, (TimeoutError, subprocess.TimeoutExpired)):
        code, hint = 'OPERATION_TIMEOUT', 'Check the target service and retry after it becomes available.'
    return {'error': 'management_failed', 'reason': code, 'phase': phase, 'hint': hint}
