from afu_context import (
    AdapterConformanceCase,
    DshAdapter,
    PiAdapter,
    assert_adapter_conformance,
)


def test_pi_adapter_conforms_to_runtime_protocol() -> None:
    native = {
        "session_id": "pi-conformance",
        "token_budget": 128_000,
        "messages": [
            {"id": "system", "role": "system", "content": "policy"},
            {
                "id": "call",
                "role": "assistant",
                "content": "calling",
                "callId": "weather-1",
            },
            {
                "id": "result",
                "role": "toolResult",
                "content": "sunny",
                "callId": "weather-1",
            },
            {"id": "current", "role": "user", "content": "continue"},
        ],
        "required_ids": ["system", "current"],
    }
    report = assert_adapter_conformance(
        PiAdapter(),
        AdapterConformanceCase(
            native_context=native,
            expected_item_ids=("system", "call", "result", "current"),
            expected_required_ids=frozenset({"system", "current"}),
            expected_atomic_groups={
                "call": "tool:weather-1",
                "result": "tool:weather-1",
            },
            expected_kinds={
                "system": "system",
                "call": "assistant",
                "result": "tool",
                "current": "user",
            },
        ),
    )

    assert report.checks[-1] == "passthrough_result"
    assert report.native_result.materialized_messages[-1]["content"] == "continue"


def test_dsh_adapter_conforms_to_runtime_protocol() -> None:
    native = {
        "session_id": "dsh-conformance",
        "token_budget": 128_000,
        "surface": [
            {"seq": 1, "data": {"role": "user", "content": "old"}},
            {"seq": 2, "data": {"role": "user", "content": "current"}},
        ],
        "required_seqs": [2],
    }
    report = assert_adapter_conformance(
        DshAdapter(),
        AdapterConformanceCase(
            native_context=native,
            expected_item_ids=("1", "2"),
            expected_required_ids=frozenset({"2"}),
            expected_kinds={"1": "user", "2": "user"},
        ),
    )

    assert report.native_result.materialized_messages[-1]["content"] == "current"
