"""Small local CLI for installation checks and a deterministic demo."""

from __future__ import annotations

import argparse
import json
import platform
from collections.abc import Sequence
from pathlib import Path

from afu_context_core import (
    PROTOCOL_SCHEMA_VERSION,
    ContextItem,
    ContextRequest,
    ItemKind,
    SourceRef,
    protocol_schemas,
)

from afu_context.bundle import build_default_registry
from afu_context.compact import build_default_plugin


def _print_json(value: object) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, default=str))


def _doctor() -> int:
    registry = build_default_registry()
    _print_json(
        {
            "status": "ok",
            "package": "afu_context",
            "plugin": "compact",
            "python": platform.python_version(),
            "strategies": [item.model_dump(mode="json") for item in registry.list()],
        }
    )
    return 0


def _strategy_list() -> int:
    registry = build_default_registry()
    _print_json([item.model_dump(mode="json") for item in registry.list()])
    return 0


def _write_schemas(output_dir: Path) -> int:
    output_dir.mkdir(parents=True, exist_ok=True)
    files: list[str] = []
    for filename, schema in protocol_schemas().items():
        target = output_dir / filename
        target.write_text(
            json.dumps(schema, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        files.append(str(target))
    _print_json(
        {
            "status": "ok",
            "schema_version": PROTOCOL_SCHEMA_VERSION,
            "files": files,
        }
    )
    return 0


async def _run_demo() -> int:
    source = SourceRef(provider="demo", source_id="conversation")
    request = ContextRequest(
        token_budget=512,
        session_id="demo",
        items=[
            ContextItem(
                id="system",
                kind=ItemKind.SYSTEM,
                content="Follow the user's instructions.",
                source=source,
                required=True,
            ),
            ContextItem(
                id="fact-1",
                kind=ItemKind.ASSISTANT,
                content="The project uses independently installable strategies.",
                source=source,
            ),
            ContextItem(
                id="fact-2",
                kind=ItemKind.ASSISTANT,
                content="  The project uses independently installable strategies. ",
                source=source,
            ),
        ],
    )
    plugin = build_default_plugin(trigger_tokens=None)
    result = await plugin.compact(request)
    await plugin.drain()
    _print_json(result.model_dump(mode="json"))
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="afu-context")
    plugins = parser.add_subparsers(dest="plugin", required=True)
    compact = plugins.add_parser("compact", help="run the Compact plugin")
    subparsers = compact.add_subparsers(dest="command", required=True)
    subparsers.add_parser("doctor", help="validate the Compact installation")
    subparsers.add_parser("demo", help="run a deterministic Compact demo")
    strategy = subparsers.add_parser("strategy", help="inspect installed Compact strategies")
    strategy_subparsers = strategy.add_subparsers(dest="strategy_command", required=True)
    strategy_subparsers.add_parser("list", help="list default strategies")
    schema = subparsers.add_parser("schema", help="write versioned protocol JSON Schemas")
    schema.add_argument("--output-dir", required=True, type=Path)
    worker = subparsers.add_parser("worker", help="serve the JSON-lines Runtime bridge")
    worker.add_argument("--factory", help="no-argument module:attribute CompactPlugin factory")
    worker.add_argument("--state-path", type=Path, help="optional SQLite state file")
    worker.add_argument("--trigger-tokens", type=int, default=20_000)
    worker.add_argument("--retain-recent-tokens", type=int, default=0)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "doctor":
        return _doctor()
    if args.command == "strategy" and args.strategy_command == "list":
        return _strategy_list()
    if args.command == "schema":
        return _write_schemas(args.output_dir)
    if args.command == "demo":
        import asyncio

        return asyncio.run(_run_demo())
    if args.command == "worker":
        import asyncio

        from afu_context.worker import run_worker

        asyncio.run(
            run_worker(
                factory=args.factory,
                state_path=args.state_path,
                trigger_tokens=args.trigger_tokens,
                retain_recent_tokens=args.retain_recent_tokens,
            )
        )
        return 0
    raise AssertionError("unreachable command")
