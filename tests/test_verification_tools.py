"""Synthetic gateway evidence only, including a cut between two user messages."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from afu_check import audit, segment, versions
from replay_session import codex_steps, replay
from verification_history import session_tag


def event(name, **kwargs):
    return dict(event=name, time="2026-01-01T00:00:00Z", **kwargs)


def receipt(**kwargs):
    return event("request_receipt", upstream_success=True, **kwargs)


observed = event("request_observed", threshold=100)
high = receipt(input_tokens=120, applied=False)
low = receipt(input_tokens=60, applied=False)
ready = event("summary_ready", artifact_id="a", input_tokens=107, phase="full")
second = event("summary_ready", artifact_id="b", input_tokens=111, phase="full")
failed = event("summary_failed", reason="upstream", http_status=502)
mark = event("host_compacted")


@pytest.mark.parametrize("code,bad,healthy", [
    ("C1", [observed, high, high, high, high], [observed, high, high, event("summary_started"), high, high]),
    ("C3", [ready, low], [ready, low, event("summary_discarded", artifact_id="a")]),
    ("C4", [observed, receipt(applied=True, input_tokens=110, artifact_id="a")],
     [observed, receipt(applied=True, input_tokens=40, removed_tokens_estimate=100, artifact_id="a", request_id="r")]),
    ("C6", [failed, failed], [failed, ready, failed]),
    ("C7", [high, ready, second], [high, ready, dict(second, phase="incremental")]),
    ("C8", [observed, high, mark], [observed, low, mark]),
])
def test_diagnostic_requires_evidence(code, bad, healthy):
    assert code in [r["code"] for r in segment(bad)]
    assert code not in [r["code"] for r in segment(healthy)]


def test_bypass_on_main_line_only():
    common = dict(host="codex", host_session="host")
    rows = [dict(receipt(session="main", applied=True), **common),
            dict(event("request_shape", phase="bypass", reason="previous_response_id"), **common),
            dict(receipt(input_tokens=121), **common),
            dict(receipt(session="side", thread_header="different"), **common)]
    assert [f["code"] for f in audit(rows)[0]["findings"]] == ["C2"]
    rows.append(dict(receipt(session="main", applied=True), **common))
    assert not audit(rows)[0]["findings"]


def test_generation_after_upgrade(tmp_path):
    (tmp_path / "integrations").mkdir()
    (tmp_path / "integrations/codex-id.json").write_text('{"location":"codex-id-generation-abc"}')
    current = tmp_path / "native/codex-id-generation-abc"
    current.mkdir(parents=True)
    (current / "install.json").write_text('{"version":"1"}')
    old = event("request_observed", host="codex", generation="older")
    start = event("runtime_started", host="codex", version="1", generation="abc")
    start["time"] = "2026-01-02T00:00:00Z"
    assert versions(tmp_path, ["codex"], [old, start])[0]["finding"] is None
    assert versions(tmp_path, ["codex"], [start, dict(old, time="2026-01-03T00:00:00Z")])[0]["finding"] == "C5"
    assert versions(tmp_path, ["codex"], [dict(start, version="0")])[0]["finding"] == "C5"


def test_explicit_abort_without_provider_usage(tmp_path):
    rows = [
        ("response_item", {"role": "user", "content": "start"}),
        ("response_item", {"role": "user", "content": [{"type": "input_text", "text": "<turn_aborted>"}]}),
        ("event_msg", {"type": "turn_aborted"}),
        ("response_item", {"role": "user", "content": "continue"}),
        ("response_item", {"role": "assistant", "content": "yes"}),
        ("token_usage_record", {"usage": {"input_tokens": 50, "output_tokens": 1}}),
    ]
    path = tmp_path / "synthetic.jsonl"
    path.write_text("".join(json.dumps(dict(type=k, payload=v, timestamp="2026-01-01T00:00:00Z")) + "\n"
                            for k, v in rows))
    interrupted, following = codex_steps(path, {})
    assert interrupted["cut"] and interrupted["usage"] == {} and len(interrupted["input"]) == 1
    assert not following["cut"] and len(following["input"]) == 2


@pytest.mark.asyncio
async def test_replay_interruption_in_fork_followed_by_incremental_summary(tmp_path):
    def item(role, char, length):
        return {"type": "message", "role": role, "content": char * length}
    def row(kind, payload):
        return {"type": kind, "payload": payload, "timestamp": "2026-01-01T00:00:00Z"}
    def usage(output):
        return row("token_usage_record", {"usage": {"input_tokens": 250, "output_tokens": output}})
    def write(path, rows):
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    parent = tmp_path / "parent.jsonl"
    write(parent, [row("session_meta", {}), row("compacted", {"replacement_history": [
        item("user", "a", 500), item("assistant", "b", 400)]}), row("response_item", item("user", "z", 20))])
    child = tmp_path / "child.jsonl"
    rows = [row("session_meta", {"forked_from_id": "parent", "forked_from_ordinal_exclusive": 2})]
    for i in range(6):
        rows.append(row("response_item", item("user", str(i), 400)))
        if i != 2:
            rows.append(row("response_item", item("assistant", "x", 120)))
        rows.append(usage(14 if i == 2 else 50))
    write(child, rows)
    steps = list(codex_steps(child, {("codex", session_tag("parent")): parent}))
    assert len(steps[0]["input"]) == 3
    assert [i for i, s in enumerate(steps) if s["cut"]] == [2]
    result = await replay(steps, "codex", "synthetic", 200)
    assert result["counts"]["interruptions"] == 1
    assert any(r["phase"] == "incremental" for r in result["summaries"])
    assert not any(f["code"] == "C2" for c in result["conversations"] for f in c["findings"])
