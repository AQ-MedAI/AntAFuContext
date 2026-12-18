import json
import os
import subprocess
import sys

import pytest

from afu_context import native_install as n
from afu_context import statusline
from afu_context.model_window import ModelWindows

posix = pytest.mark.skipif(os.name == "nt", reason="POSIX shell status line")


def payload(model="claude-opus-5-5", window=1_000_000):
    return {"model": {"id": model, "display_name": "Opus"}, "context_window": {"context_window_size": window}}


def test_record_and_read_windows(tmp_path):
    assert statusline.record(tmp_path, payload())
    assert not statusline.record(tmp_path, payload())  # unchanged: no rewrite
    assert statusline.record(tmp_path, payload("claude-sonnet-5", 200_000))
    assert statusline.read_windows(tmp_path) == {"claude-opus-5-5": 1_000_000, "claude-sonnet-5": 200_000}
    for bad in ({"model": {"id": "m"}}, payload(window="1e6"), payload(window=0), {"context_window": {"context_window_size": 5}}):
        assert not statusline.record(tmp_path, bad)


def test_reported_window_wins_and_handles_suffix(tmp_path):
    statusline.record(tmp_path, payload())
    windows = ModelWindows(host_windows=lambda: statusline.read_windows(tmp_path))
    assert windows.known("claude-opus-5-5") == 1_000_000
    assert windows.known("claude-opus-5-5[1m]") == 1_000_000
    assert windows.known("other") is None


def test_a_status_line_id_with_a_suffix_matches_the_plain_request_id(tmp_path):
    """Measured: the status line records "deepseek-v4-flash[1m]", requests carry "deepseek-v4-flash"."""
    statusline.record(tmp_path, payload("deepseek-v4-flash[1m]", 1_000_000))
    windows = ModelWindows(host_windows=lambda: statusline.read_windows(tmp_path))
    assert windows.known("deepseek-v4-flash") == 1_000_000
    assert windows.known("deepseek-v4") is None
    # A plain id recorded later wins exactly; with only variants, the smallest.
    statusline.record(tmp_path, payload("deepseek-v4-flash", 128_000))
    assert windows.known("deepseek-v4-flash") == 128_000
    assert windows.known("deepseek-v4-flash[1m]") == 1_000_000
    statusline.record(tmp_path, payload("m[1m]", 1_000_000))
    statusline.record(tmp_path, payload("m[200k]", 200_000))
    assert windows.known("m") == 200_000


@posix
def test_wrapper_records_and_chains_user_command(tmp_path):
    (tmp_path / "statusline-chain.json").write_text(json.dumps({"command": "cat >/dev/null; printf 'MY STATUS'"}))
    result = subprocess.run([sys.executable, "-m", "afu_context.statusline", "--state", str(tmp_path)],
                            input=json.dumps(payload()).encode(), capture_output=True, timeout=30)
    assert result.stdout == b"MY STATUS" and result.returncode == 0
    assert statusline.read_windows(tmp_path) == {"claude-opus-5-5": 1_000_000}
    (tmp_path / "statusline-chain.json").write_text(json.dumps({"command": None}))
    quiet = subprocess.run([sys.executable, "-m", "afu_context.statusline", "--state", str(tmp_path)],
                           input=b"not json", capture_output=True, timeout=30)
    assert quiet.stdout == b"" and quiet.returncode == 0  # bad input never breaks the bar


@posix
@pytest.mark.parametrize("existing", [None, {"type": "command", "command": "bash ~/.aima/statusline.sh", "padding": 0}])
def test_install_wraps_statusline_and_remove_restores_it(tmp_path, monkeypatch, existing):
    monkeypatch.setattr(n, "start", lambda root: None)
    directory = tmp_path / "claude"
    directory.mkdir()
    settings = {"env": {"ANTHROPIC_BASE_URL": "https://example.invalid"}}
    if existing:
        settings["statusLine"] = existing
    (directory / "settings.json").write_text(json.dumps(settings, indent=2) + "\n")
    original = (directory / "settings.json").read_bytes()
    root = tmp_path / "native/claude"
    n.install("claude", directory, root, upstream="http://127.0.0.1:9", autostart=False)
    line = json.loads((directory / "settings.json").read_text())["statusLine"]
    assert "afu_context.statusline" in line["command"] and n.STATUSLINE_MARKER in line["command"]
    assert line.get("padding") == 0
    chain = json.loads((root / "statusline-chain.json").read_text())
    assert chain["command"] == (existing["command"] if existing else None)
    # Upgrading keeps the user's command chained, never wraps the wrapper.
    new = tmp_path / "native/claude-gen2"
    n.install("claude", directory, new, upstream="http://127.0.0.1:9", autostart=False, previous_root=root)
    assert json.loads((new / "statusline-chain.json").read_text())["command"] == chain["command"]
    with n.lock(new):
        n.remove_locked(new)
    assert (directory / "settings.json").read_bytes() == original


@posix
def test_non_command_statusline_is_left_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(n, "start", lambda root: None)
    directory = tmp_path / "claude"
    directory.mkdir()
    (directory / "settings.json").write_text(json.dumps({"statusLine": {"type": "static", "text": "hi"}}))
    n.install("claude", directory, tmp_path / "native/c", upstream="http://127.0.0.1:9", autostart=False)
    assert json.loads((directory / "settings.json").read_text())["statusLine"] == {"type": "static", "text": "hi"}


def test_the_window_is_matched_by_session_not_by_model_name(tmp_path):
    """The status line and the request name one model differently; the session id is the same."""
    sid = "00000000-0000-4000-8000-00000000000b"
    assert statusline.record(tmp_path, {**payload("vendor/odd-name[ctx=1M]", 1_000_000), "session_id": sid})
    stored = json.loads((tmp_path / statusline.SESSION_WINDOWS_FILE).read_text())
    assert sid not in json.dumps(stored)  # only the opaque tag is kept
    windows = ModelWindows(host_windows=lambda: statusline.read_windows(tmp_path),
                           host_session_windows=lambda: statusline.read_session_windows(tmp_path))
    assert windows.known("deepseek-v4-flash", sid) == 1_000_000
    assert windows.known("deepseek-v4-flash", "another-session") is None
    assert windows.known("deepseek-v4-flash") is None
    # A model switch the status line has not shown yet: the old window is not used...
    assert windows.known("small-model", sid) is None
    # ...until the status line reports the new model; then it pairs again.
    statusline.record(tmp_path, {**payload("small-model-display", 128_000), "session_id": sid})
    assert windows.known("small-model", sid) == 128_000


async def test_the_gateway_reads_the_session_window_for_a_summary(tmp_path):
    from afu_context.local_proxy import LocalProxy
    sid = "s-1"
    statusline.record(tmp_path, {**payload("display[1m]", 40_000), "session_id": sid})
    proxy = LocalProxy("http://127.0.0.1:9", "messages", None,
                       host_session_windows=lambda: statusline.read_session_windows(tmp_path))
    try:
        window = await proxy.windows.resolve("k", "wire-model", "messages", proxy.upstream, {}, None, sid)
        assert window == 40_000
    finally:
        await proxy.close()
