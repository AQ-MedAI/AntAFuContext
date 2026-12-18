import json
import os
import sqlite3
import time

from afu_context.codex_sessions import rebind


def thread(home, name, provider, *, age=600, archived=False):
    folder = home / ("archived_sessions" if archived else "sessions/2026/11/05")
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"rollout-2026-11-05T00-00-00-{name}.jsonl"
    meta = {"timestamp": "t", "type": "session_meta", "payload": {"id": name, "model_provider": provider, "cwd": "/x"}}
    body = [{"type": "response_item", "payload": {"text": "mentions \"model_provider\":\"afu_native\" in content"}}]
    path.write_text("\n".join(json.dumps(r, separators=(",", ":")) for r in [meta, *body]) + "\n")
    past = time.time() - age
    os.utime(path, (past, past))
    return path


def database(home, rows):
    db = sqlite3.connect(home / "state_5.sqlite")
    db.execute("create table threads (id text primary key, rollout_path text, model_provider text)")
    db.executemany("insert into threads values (?,?,?)", rows)
    db.commit()
    db.close()


def providers(home):
    with sqlite3.connect(home / "state_5.sqlite") as db:
        return dict(db.execute("select id, model_provider from threads"))


def test_rebinds_only_afu_native_conversations(tmp_path):
    a = thread(tmp_path, "a", "afu_native")
    b = thread(tmp_path, "b", "openai")
    c = thread(tmp_path, "c", "my_gateway")
    database(tmp_path, [("a", str(a), "afu_native"), ("b", str(b), "openai"), ("c", str(c), "my_gateway")])
    body_before = a.read_text().splitlines()[1:]
    assert rebind(tmp_path) == {"rebound": 1, "deferred": 0}
    assert providers(tmp_path) == {"a": "openai", "b": "openai", "c": "my_gateway"}
    lines = a.read_text().splitlines()
    assert json.loads(lines[0])["payload"]["model_provider"] == "openai"
    assert lines[1:] == body_before  # message content is never rewritten
    assert json.loads(c.read_text().splitlines()[0])["payload"]["model_provider"] == "my_gateway"
    assert rebind(tmp_path) == {"rebound": 0, "deferred": 0}


def test_active_conversation_is_deferred(tmp_path):
    a = thread(tmp_path, "a", "afu_native", age=5)
    database(tmp_path, [("a", str(a), "afu_native")])
    assert rebind(tmp_path) == {"rebound": 0, "deferred": 1}
    assert providers(tmp_path) == {"a": "afu_native"}
    past = time.time() - 600
    os.utime(a, (past, past))
    assert rebind(tmp_path)["rebound"] == 1 and providers(tmp_path) == {"a": "openai"}


def test_archived_files_without_database(tmp_path):
    a = thread(tmp_path, "a", "afu_native", archived=True)
    assert rebind(tmp_path) == {"rebound": 1, "deferred": 0}
    assert json.loads(a.read_text().splitlines()[0])["payload"]["model_provider"] == "openai"


def test_paths_outside_codex_home_are_not_touched(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    outside = thread(tmp_path / "elsewhere", "a", "afu_native")
    database(home, [("a", str(outside), "afu_native")])
    rebind(home)
    assert json.loads(outside.read_text().splitlines()[0])["payload"]["model_provider"] == "afu_native"
