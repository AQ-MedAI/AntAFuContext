"""Tests never touch the developer's real home directory.

Install/remove flows write shortcuts to ~/.local/bin, host configs under
~/.claude and ~/.codex, and logs under ~/.local/share/afu-context. Each test
gets its own HOME and AFU state directory; tests that need a specific layout
still override these themselves.
"""

import os
import pytest


@pytest.fixture(autouse=True)
def isolated_home(tmp_path_factory, monkeypatch):
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AFU_STATE_DIR", str(home / ".local/share/afu-context"))
    for key in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "PI_CODING_AGENT_DIR", "DSH_HOME", "USERPROFILE"):
        monkeypatch.delenv(key, raising=False)
    if os.name == "nt":
        # Windows Path.home() uses USERPROFILE rather than HOME.
        monkeypatch.setenv("USERPROFILE", str(home))
    # Install flows point at a closed local port; the reachability check that
    # guards real installs is covered in tests/test_network_route.py.
    monkeypatch.setenv("AFU_SKIP_NETWORK_CHECK", "1")
    # Fixture hosts are not real npm installs; tests/test_host_support.py covers the gate.
    monkeypatch.setenv("AFU_SKIP_HOST_VERSION_CHECK", "1")
    # The system proxy (scutil) of the machine running the tests is not the subject.
    monkeypatch.setenv("AFU_SKIP_SYSTEM_PROXY_CHECK", "1")
    # Codex's config.toml is edited by AFU itself unless a test points
    # AFU_CODEX_BIN at a (fake or real) codex; a developer's codex is not used.
    monkeypatch.setenv("AFU_CODEX_BIN", "")
    yield home
