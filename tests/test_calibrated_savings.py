"""Savings in the provider's own token units, and Pi/DSH context per turn."""

import json

from afu_context.observability import calibrate_savings, observe


def req(t, rid, estimate, actual, applied=False, legacy=None, session="s"):
    observed = {"event": "request_observed", "time": t + "0", "session": session, "request_id": rid, "estimated_input_tokens": estimate}
    receipt = {"event": "request_receipt", "time": t + "5", "session": session, "request_id": rid, "input_tokens": actual,
               "applied": applied, "upstream_success": True, "artifact_id": "a" if applied else None}
    if legacy is not None:
        receipt["removed_tokens_estimate"] = legacy
    return [observed, receipt]


# Real figures from a long Codex conversation: before the summary 151,204
# estimated / 198,716 billed; with it 150,836 estimated / 56,558 billed. The
# gateway's byte-based estimate claimed 1,874,647 tokens saved.
REAL = [*req("2026-11-06T09:29:5", "r1", 151204, 198716),
        *req("2026-11-06T09:30:5", "r2", 150836, 56558, applied=True, legacy=1874647)]


def test_savings_use_the_provider_ratio_not_bytes():
    saved = calibrate_savings(REAL)["r2"]
    assert 141_000 < saved < 142_500
    o = observe(REAL)
    assert o["removed_estimate"] == saved
    assert o["request_points"][1]["removed_tokens_estimate"] == saved
    assert o["cycles"][0]["removed_estimate"] == saved


def test_without_a_ratio_savings_are_capped():
    rows = req("2026-11-06T09:30:5", "r2", 150836, 56558, applied=True, legacy=1874647)
    assert calibrate_savings(rows)["r2"] == round(150836 * 1.5) - 56558
    rows = req("2026-11-06T09:30:5", "r2", 150836, 56558, applied=True, legacy=1000)
    assert calibrate_savings(rows)["r2"] == 1000
    # Ratios are per conversation segment.
    rows = [*req("2026-11-06T09:29:5", "r1", 100, 1000, session="other"), *req("2026-11-06T09:30:5", "r2", 150836, 56558, applied=True, legacy=5)]
    assert calibrate_savings(rows)["r2"] == 5


def test_hypothetical_baseline_uses_calibrated_savings():
    from afu_context.economics import analyze
    rows = []
    for r in REAL:
        r = {**r, "host": "codex"}
        if r["event"] == "request_receipt":
            r.update(output_tokens=100, cache_usage_known=True, cache_read_input_tokens=0)
        rows.append(r)
    rates = {"input": 1.0, "cache_read": 0.1, "cache_write": 1.25, "output": 4.0, "baseline_cache_hit": 0.0}
    result = analyze(rows, {"unit": "USD", "sessions": {"codex:s": rates}})["codex:s"]
    saved = calibrate_savings(REAL)["r2"]
    expected = (198716 + 100 * 4.0 + (56558 + saved) + 100 * 4.0) / 1e6
    assert abs(result["baseline_cost"] - expected) < 1e-9


def test_pi_and_dsh_sessions_get_context_points_from_host_measurements():
    rows = [
        {"event": "request_observed", "time": "2026-11-06T12:29:17", "phase": "host_turn_settled", "estimated_input_tokens": 22566},
        {"event": "summary_started", "time": "2026-11-06T12:29:18", "artifact_id": "x"},
        {"event": "summary_ready", "time": "2026-11-06T12:29:29", "artifact_id": "x"},
        {"event": "summary_applied", "time": "2026-11-06T12:29:42", "artifact_id": "x", "phase": "host_request", "removed_tokens_estimate": 13214},
        {"event": "summary_applied", "time": "2026-11-06T12:29:43", "artifact_id": "x", "phase": "host_request", "removed_tokens_estimate": 13214},
        {"event": "request_observed", "time": "2026-11-06T12:29:45", "phase": "host_turn_settled", "estimated_input_tokens": 7308},
    ]
    points = observe(rows)["request_points"]
    assert [p["input_tokens"] for p in points] == [22566, 7308]
    assert not points[0]["applied"]
    assert points[1]["applied"] and points[1]["artifact_id"] == "x" and points[1]["removed_tokens_estimate"] == 13214


def test_titles_from_isolated_pi_and_dsh_directories(tmp_path, monkeypatch):
    from afu_context import session_titles as st
    from backports import zstd
    monkeypatch.setattr(st.Path, "home", lambda: tmp_path / "nobody")
    for key in ("PI_CODING_AGENT_DIR", "DSH_HOME"):
        monkeypatch.delenv(key, raising=False)
    st._cache.clear()
    root = tmp_path / "state"
    agent, home = tmp_path / "isolated/pi-agent", tmp_path / "isolated/dsh-home"
    (root / "integrations").mkdir(parents=True)
    (root / "integrations/pi.json").write_text(json.dumps({"host": "pi", "autoload": {"user": {"entry": str(agent / "extensions/afu-context.ts")}}}))
    (root / "integrations/dsh.json").write_text(json.dumps({"host": "dsh", "autoload": {"headless": {"manifest": str(home / "profiles/headless/package.json")}}}))
    sessions = agent / "sessions/--work--"
    sessions.mkdir(parents=True)
    (sessions / "2026-11-06T12-08-01-240Z_p-1.jsonl").write_text(
        json.dumps({"type": "session", "id": "p-1"}) + "\n"
        + json.dumps({"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": "看一下medaimng的代码"}]}}) + "\n")
    d = home / "sessions/--work--/session-d1"
    d.mkdir(parents=True)
    # DSH 0.1.2 writes session.jsonl.zstd (newer builds session.v3.jsonl.zstd).
    (d / "session.jsonl.zstd").write_bytes(zstd.compress(json.dumps({"type": "session/title", "data": {"title": "Greeting"}}).encode()))
    found = st.titles(root, [{"host": "pi", "id": st.tag("p-1")}, {"host": "dsh", "id": st.tag("session-d1")}])
    assert found == {("pi", st.tag("p-1")): "看一下medaimng的代码", ("dsh", st.tag("session-d1")): "Greeting"}


def test_repeated_runtime_stopped_never_crowds_out_session_events(tmp_path):
    from afu_context.diagnostics import read_events
    logs = tmp_path / "logs"
    logs.mkdir()
    noisy = [{"event": "runtime_started", "host": "dsh", "runtime_id": "r", "time": "2026-11-06T12:00:00+00:00"}]
    noisy += [{"event": "runtime_stopped", "host": "dsh", "runtime_id": "r", "time": f"2026-11-06T12:{i // 60 % 60:02d}:{i % 60:02d}+00:00"} for i in range(12000)]
    (logs / "events-1-a.jsonl").write_text("\n".join(json.dumps(r) for r in noisy) + "\n")
    real = {"event": "request_observed", "host": "pi", "session": "s", "time": "2026-11-06T11:00:00+00:00", "runtime_id": "p"}
    (logs / "events-2-b.jsonl").write_text(json.dumps(real) + "\n")
    rows, _ = read_events(tmp_path)
    assert any(r.get("session") == "s" for r in rows)
    assert sum(r["event"] == "runtime_stopped" for r in rows) == 1
