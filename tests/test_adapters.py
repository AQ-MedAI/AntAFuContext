from __future__ import annotations

from dataclasses import dataclass

import pytest
from afu_context import DshAdapter, PiAdapter, build_default_plugin
from afu_context_compact import CompressionInput, CompressionOutput


@dataclass
class Compressor:
    async def compress(self, _request: CompressionInput) -> CompressionOutput:
        return CompressionOutput(content="runtime-neutral summary", token_count=9)


async def test_pi_adapter_returns_native_compaction_plan() -> None:
    plugin = build_default_plugin(
        state_path=None,
        compressor=Compressor(),
        trigger_tokens=20_000,
        sync_steps=(),
    )
    native = {
        "session_id": "pi-session",
        "token_budget": 100_000,
        "mode": "sync",
        "messages": [
            {"id": "entry-1", "role": "user", "content": "A", "tokenCount": 12_000},
            {
                "id": "entry-2",
                "role": "assistant",
                "content": "Synthetic assistant output. " * 8000,
                "tokenCount": 12_000,
            },
            {"id": "entry-3", "role": "user", "content": "current"},
        ],
        "required_ids": ["entry-3"],
    }

    plan = await plugin.compact_native(PiAdapter(), native)

    assert plan.compacted
    assert plan.summary == "runtime-neutral summary"
    assert plan.replaced_entry_ids == ["entry-1", "entry-2"]
    assert plan.first_kept_entry_id == "entry-3"
    assert [item["role"] for item in plan.materialized_messages] == [
        "user",
        "compactionSummary",
        "user",
    ]
    assert plan.materialized_messages[0]["content"] == "A"
    assert "context_classification" not in plan.diagnostics
    assert PiAdapter().to_request(native).metadata["source_profile"]["representation"] == "text"


async def test_dsh_adapter_uses_surface_order_not_numeric_seq_range() -> None:
    plugin = build_default_plugin(
        state_path=None,
        compressor=Compressor(),
        trigger_tokens=20_000,
        sync_steps=(),
    )
    native = {
        "session_id": "dsh-session",
        "token_budget": 100_000,
        "mode": "sync",
        "surface": [
            {
                "seq": 40,
                "tokens": 12_000,
                "data": {"role": "user", "content": [{"type": "text", "text": "A"}]},
            },
            {
                "seq": 7,
                "tokens": 12_000,
                "data": {
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "Synthetic assistant output. " * 8000}],
                    }
                },
            },
            {
                "seq": 99,
                "tokens": 1,
                "data": {"role": "user", "content": "current"},
            },
        ],
        "required_seqs": [99],
    }

    plan = await plugin.compact_native(DshAdapter(), native)

    assert plan.compacted
    assert plan.shadowed_seqs == [40, 7]
    assert plan.shadowed_range == {"start": 40, "end": 7}
    assert plan.shadowed_token_count == 24_000
    assert plan.summary == [{"type": "text", "text": "runtime-neutral summary"}]
    assert "context_classification" not in plan.diagnostics
    assert (
        DshAdapter().to_request(native).metadata["source_profile"]["sequence_semantics"]
        == "append_only"
    )


def test_adapter_refuses_unstable_runtime_messages() -> None:
    with pytest.raises(ValueError, match="stable ID"):
        PiAdapter().to_request(
            {
                "session_id": "pi-session",
                "token_budget": 100,
                "messages": [{"role": "user", "content": "missing ID"}],
            }
        )


def test_prefix_keeps_question_with_answer_but_still_compacts_long_agentic_turns():
    from afu_context_compact.compression import IncrementalSummaryStrategy
    from afu_context_core.models import ContextItem, ItemKind, SourceRef

    def item(i, kind, required=False):
        return ContextItem(id=f"i{i}", kind=kind, content="x" * 40, source=SourceRef.model_construct(),
                           required=required, token_count=1000)

    U, A, T = ItemKind.USER, ItemKind.ASSISTANT, ItemKind.TOOL
    strategy = IncrementalSummaryStrategy()
    # Two turns, latest answer required: the second question stays with its answer.
    turns = [item(0, U), item(1, A), item(2, U), item(3, A), item(4, A, True)]
    assert strategy._select_prefix(turns, 0) == (0, 2)
    # One prompt followed by many tool steps is still compacted.
    agentic = [item(0, U)] + [item(i, A if i % 2 else T) for i in range(1, 101)]
    assert strategy._select_prefix(agentic, 4000) == (0, 97)
    # A large current tool loop after an earlier turn: keeping the whole turn
    # would leave the context above the trigger, so it is cut inside the turn.
    loop = [item(0, U), item(1, A), item(2, U)] + [item(i, A if i % 2 else T) for i in range(3, 60)] + [item(60, A, True)]
    assert strategy._select_prefix(loop, 0) == (0, 2)
    assert strategy._select_prefix(loop, 0, tail_limit=10_000) == (0, 60)


def test_codex_custom_tool_calls_are_a_safe_history_boundary():
    from afu_protocol_adapters.shared.history import safe_prefix

    items = [
        {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "rules"}]},
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "look at the repo"}]},
        {"type": "reasoning", "summary": []},
        {"type": "custom_tool_call", "call_id": "c1", "name": "exec", "input": "ls"},
        {"type": "custom_tool_call_output", "call_id": "c1", "output": "README.md"},
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "done"}]},
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "next"}]},
    ]
    assert safe_prefix(items, "responses") == items[:-1]
    # Inside the summarized range only the cut matters; an unanswered call is
    # removed with the range. An output kept after the cut whose call is
    # before it is never allowed: the cut moves to an earlier user message.
    assert safe_prefix(items[:4] + items[5:], "responses") == items[:4] + items[5:-1]
    # (here the only later user message would leave c1's output behind it).
    split = items[:4] + [items[6], items[4], items[5]]
    assert safe_prefix(split, "responses") == []


def test_custom_tool_call_reply_is_not_a_final_turn():
    from afu_context.local_proxy import Observation

    o = Observation("responses", False)
    o.finish({"status": "completed", "output": [{"type": "custom_tool_call", "call_id": "c", "name": "exec", "input": "ls"}]})
    assert not o.final_turn
    o.finish({"status": "completed", "output": [{"type": "message", "role": "assistant", "content": []}]})
    assert o.final_turn


def test_codex_native_compaction_item_is_completed_history():
    from afu_protocol_adapters.shared.history import safe_prefix

    items = [
        {"type": "additional_tools", "role": "developer", "tools": []},
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "earlier request"}]},
        {"type": "compaction", "id": "c", "encrypted_content": "opaque"},
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "continue"}]},
        {"type": "custom_tool_call", "call_id": "t", "name": "exec", "input": "ls"},
        {"type": "custom_tool_call_output", "call_id": "t", "output": "x"},
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "done"}]},
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "now"}]},
    ]
    assert safe_prefix(items, "responses") == items[:-1]


async def test_worker_follows_the_host_context_measurement_for_the_trigger(tmp_path):
    """Pi/DSH report the whole request size (system prompt and tool definitions
    included). The worker's own estimate covers messages only and can stay just
    below the trigger the dashboard shows as reached; the host's number wins."""
    from afu_context.compact import build_default_plugin
    from afu_context_compact.compression import ExtractiveSummaryCompressor
    from afu_context_core import ContextRequest, ContextItem, SourceRef

    plugin = build_default_plugin(state_path=tmp_path / "s.sqlite", compressor=ExtractiveSummaryCompressor(), trigger_tokens=20_000)
    src = SourceRef(provider="fixture", source_id="s")
    items = [ContextItem(id=f"m{i}", kind="user" if i % 2 == 0 else "assistant", content="word " * 1500, source=src) for i in range(10)]
    items.append(ContextItem(id="now", kind="user", content="current question", source=src))
    base = dict(items=items, token_budget=1_000_000, mode="sync")

    def applied(result):
        return any(i.kind == "artifact" for i in result.items)

    below = await plugin.compact(ContextRequest(**base, session_id="pi-1", metadata={"host_context_tokens": 19_000}))
    assert not applied(below)
    reached = await plugin.compact(ContextRequest(**base, session_id="pi-2", metadata={"host_context_tokens": 22_000}))
    assert applied(reached)


async def test_a_failed_summary_of_the_same_history_is_not_retried_on_every_request(tmp_path):
    """A summary that fails (e.g. the model stops at its output limit) used to be
    re-run on every turn of a Pi/DSH session: dozens of full model calls, and the
    session never compacted. The same history waits before it is tried again."""
    from afu_context.compact import build_default_plugin
    from afu_context_core import ContextRequest, ContextItem, SourceRef

    class Failing:
        calls = 0

        def compress(self, request):
            Failing.calls += 1
            raise RuntimeError("summary incomplete")

    plugin = build_default_plugin(state_path=tmp_path / "s.sqlite", compressor=Failing(), trigger_tokens=2_000)
    src = SourceRef(provider="fixture", source_id="s")
    items = [ContextItem(id=f"m{i}", kind="user" if i % 2 == 0 else "assistant", content="word " * 1500, source=src) for i in range(10)]
    items.append(ContextItem(id="now", kind="user", content="current question", source=src))
    request = ContextRequest(items=items, token_budget=1_000_000, mode="async", session_id="pi-x")
    for _ in range(5):
        await plugin.compact(request)
        await plugin.drain()
    assert Failing.calls == 1


async def test_host_measurement_decides_the_trigger_and_the_summary_scope(tmp_path):
    """Pi/DSH report the real context size. A local estimate that runs high
    (numeric tool output) must neither trigger early nor leave a large tool
    turn out of the summary as if it did not fit the model."""
    from afu_context.compact import build_default_plugin
    from afu_context_compact.compression import ExtractiveSummaryCompressor
    from afu_context_core import ContextRequest, ContextItem, SourceRef

    plugin = build_default_plugin(state_path=tmp_path / "s.sqlite", compressor=ExtractiveSummaryCompressor(), trigger_tokens=20_000)
    src = SourceRef(provider="fixture", source_id="s")
    numbers = " ".join(str(100 + (i * 37) % 900) for i in range(6000))
    items = [ContextItem(id="u0", kind="user", content="hello", source=src),
             ContextItem(id="a0", kind="assistant", content="hi", source=src),
             ContextItem(id="u1", kind="user", content="read the file", source=src)]
    items += [ContextItem(id=f"t{i}", kind="tool" if i % 2 else "assistant", content=numbers, source=src) for i in range(8)]
    items += [ContextItem(id="a1", kind="assistant", content="OK", source=src),
              ContextItem(id="u2", kind="user", content="next question", source=src, required=True)]
    base = dict(items=items, token_budget=40_000, mode="sync")

    def covered(result):
        return [i for i in result.items if i.kind == "artifact"]

    early = await plugin.compact(ContextRequest(**base, session_id="p-early", metadata={"host_context_tokens": 19_500}))
    assert not covered(early)  # the host says 19.5K < 20K, whatever the local estimate
    reached = await plugin.compact(ContextRequest(**base, session_id="p-reached", metadata={"host_context_tokens": 21_000}))
    kept = [i.id for i in reached.items if i.kind != "artifact"]
    assert covered(reached) and "t7" not in kept  # the long tool turn is summarized, not left in place


async def test_a_turn_queued_while_its_summary_was_made_does_not_summarize_again(tmp_path):
    """Pi/DSH report the context before the host uses a ready summary. A turn
    that finishes while the summary is still being made must not start another
    one: the ready summary already covers that history."""
    from afu_context.compact import build_default_plugin
    from afu_context_compact.compression import ExtractiveSummaryCompressor
    from afu_context_core import ContextRequest, ContextItem, SourceRef

    calls = {"n": 0}

    from afu_context_compact import CompressionOutput

    class Counting:
        # A model summary is short, unlike the extractive no-model baseline.
        def compress(self, request):
            calls["n"] += 1
            return CompressionOutput(content="Summary of the earlier questions and answers.")

    plugin = build_default_plugin(state_path=tmp_path / "s.sqlite", compressor=Counting(), trigger_tokens=20_000)
    src = SourceRef(provider="fixture", source_id="s")
    history = []
    for i in range(10):
        history += [ContextItem(id=f"u{i}", kind="user", content=f"question {i}", source=src),
                    ContextItem(id=f"a{i}", kind="assistant", content="word " * 2500, source=src)]

    def turn(extra):
        items = history + [ContextItem(id=f"q{j}", kind="user" if j % 2 == 0 else "assistant", content="short", source=src) for j in range(extra)]
        items[-1] = items[-1].model_copy(update={"required": True})
        return ContextRequest(items=items, token_budget=200_000, mode="sync", session_id="pi-s",
                              metadata={"host_context_tokens": 30_000})

    await plugin.compact(turn(1))
    assert calls["n"] == 1
    # Two more turns end before the host commits the summary; it still reports 30K.
    await plugin.compact(turn(3))
    await plugin.compact(turn(5))
    assert calls["n"] == 1


async def test_without_a_host_measurement_the_trigger_follows_the_text_not_the_adapter_counts(tmp_path):
    """DSH/Pi attach quick character-weight token counts (one per CJK character).
    When the host's own meter is unavailable, those must not decide the
    trigger: Chinese tool output would be priced at twice what the model
    charges and a session well below the threshold would be compacted."""
    from afu_context.compact import build_default_plugin
    from afu_context_core import ContextRequest, ContextItem, SourceRef
    from afu_context_compact import CompressionOutput

    class Short:
        def compress(self, request):
            return CompressionOutput(content="Summary of the earlier reading.")

    plugin = build_default_plugin(state_path=tmp_path / "s.sqlite", compressor=Short(), trigger_tokens=157_286, tool_result_max_chars=None)
    src = SourceRef(provider="dsh.surface", source_id="s")
    cjk = "这是一个中文句子，用来测试估算。" * 800  # 12.8K characters: the adapter says 12.8K tokens, the model about 6.4K

    def item(n, kind, text):
        weight = sum(1 if ord(c) >= 0x4E00 else 0.25 for c in text)
        return ContextItem(id=f"m{n}", kind=kind, content=text, source=src, token_count=max(1, int(weight + 0.999)))

    items, n = [], 0
    for turn in range(12):
        for kind, text in (("user", f"请读第{turn}段"), ("assistant", "好"), ("tool", cjk), ("assistant", "读完")):
            items.append(item(n, kind, text)); n += 1
    items.append(item(n, "user", "再看一次"))
    assert sum(i.token_count for i in items) > 140_000  # what the adapter counts
    base = dict(items=items, token_budget=262_144, mode="sync")

    def applied(result):
        return any(i.kind == "artifact" for i in result.items)

    assert not applied(await plugin.compact(ContextRequest(**base, session_id="unmeasured")))
    # The host's number, when present, still decides in both directions.
    assert applied(await plugin.compact(ContextRequest(**base, session_id="host-over", metadata={"host_context_tokens": 160_000})))
    assert not applied(await plugin.compact(ContextRequest(**base, session_id="host-under", metadata={"host_context_tokens": 150_000})))
    # Text the model really prices above the trigger compacts without a host number too.
    big = [item(i, "tool" if i % 2 else "user", ("the quick brown fox jumps over the lazy dog. " * 400) if i % 2 else f"q{i}") for i in range(90)]
    big.append(item(99, "user", "now"))
    assert applied(await plugin.compact(ContextRequest(items=big, token_budget=262_144, mode="sync", session_id="big")))
