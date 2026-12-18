"""Dashboard labels sessions with the titles hosts already store."""

import json
import sqlite3

from backports import zstd

from afu_context import session_titles as st


def test_titles_for_every_host(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setattr(st.Path, "home", lambda: home)
    for key in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "PI_CODING_AGENT_DIR", "DSH_HOME"):
        monkeypatch.delenv(key, raising=False)
    st._cache.clear()

    claude = home / ".claude/projects/-work"
    claude.mkdir(parents=True)
    (claude / "c-ai.jsonl").write_text(
        json.dumps({"type": "user", "message": {"content": "first prompt"}}) + "\n"
        + json.dumps({"type": "ai-title", "aiTitle": "Old title"}) + "\n"
        + json.dumps({"type": "ai-title", "aiTitle": "Fix the gateway"}) + "\n")
    (claude / "c-custom.jsonl").write_text(
        json.dumps({"type": "custom-title", "customTitle": "My  rename"}) + "\n"
        + json.dumps({"type": "ai-title", "aiTitle": "AI"}) + "\n")
    (claude / "c-plain.jsonl").write_text(
        json.dumps({"type": "user", "isMeta": True, "message": {"content": "meta"}}) + "\n"
        + json.dumps({"type": "user", "message": {"content": "<command-name>/x</command-name>"}}) + "\n"
        + json.dumps({"type": "user", "message": {"content": "plain question"}}) + "\n")

    codex = home / ".codex"
    codex.mkdir()
    (codex / "session_index.jsonl").write_text(json.dumps({"id": "x-renamed", "thread_name": "Renamed thread"}) + "\n")
    db = sqlite3.connect(codex / "state_5.sqlite")
    db.execute("create table threads (id text, title text, first_user_message text)")
    db.executemany("insert into threads values (?,?,?)", [("x-renamed", "auto", "auto"), ("x-db", "", "What is a vector tax")])
    db.commit()
    db.close()

    pi = home / ".pi/agent/sessions/--work--"
    pi.mkdir(parents=True)
    (pi / "2026-01-01T00-00-00-000Z_p-1.jsonl").write_text(
        json.dumps({"type": "session", "id": "p-1"}) + "\n"
        + json.dumps({"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": "hello pi"}]}}) + "\n"
        + json.dumps({"type": "session_info", "name": "Pi named"}) + "\n")

    dsh = home / ".dsh/sessions/--work--/session-d1"
    dsh.mkdir(parents=True)
    body = (json.dumps({"type": "session/title", "data": {"title": "hi"}}) + "\n"
            + json.dumps({"type": "session/title", "data": {"title": "Simple greeting"}}) + "\n{\"type\":\"partial")
    (dsh / "session.v3.jsonl.zstd").write_bytes(zstd.compress(body.encode()))

    sessions = [
        {"host": "claude", "id": "a1", "host_session": st.tag("c-ai")},
        {"host": "claude", "id": "a2", "host_session": st.tag("c-custom")},
        {"host": "claude", "id": "a3", "host_session": st.tag("c-plain")},
        {"host": "claude", "id": "a4"},  # unattributed: no host session
        {"host": "codex", "id": "b1", "host_session": st.tag("x-renamed")},
        {"host": "codex", "id": "b2", "host_session": st.tag("x-db")},
        {"host": "pi", "id": st.tag("p-1")},
        {"host": "dsh", "id": st.tag("session-d1")},
    ]
    found = st.titles(tmp_path / "state", sessions)
    assert found == {
        ("claude", "a1"): "Fix the gateway",
        ("claude", "a2"): "My rename",
        ("claude", "a3"): "plain question",
        ("codex", "b1"): "Renamed thread",
        ("codex", "b2"): "What is a vector tax",
        ("pi", st.tag("p-1")): "Pi named",
        ("dsh", st.tag("session-d1")): "Simple greeting",
    }
    assert st.titles(tmp_path / "state", []) == {}


def test_long_titles_are_shortened_and_missing_dirs_are_fine(tmp_path, monkeypatch):
    monkeypatch.setattr(st.Path, "home", lambda: tmp_path / "nobody")
    assert st.clean("x" * 500).endswith("…") and len(st.clean("x" * 500)) == st.MAX_TITLE
    assert st.titles(tmp_path, [{"host": "codex", "id": "a", "host_session": "0" * 16}]) == {}


def test_codex_segments_are_matched_against_the_transcript(tmp_path, monkeypatch):
    """Requests the host recorded are the conversation; a background request is not."""
    home = tmp_path / "home"
    monkeypatch.setattr(st.Path, "home", lambda: home)
    for key in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "PI_CODING_AGENT_DIR", "DSH_HOME"):
        monkeypatch.delenv(key, raising=False)
    st._cache.clear()
    sid = "00000000-0000-7000-8000-000000000006"
    folder = home / ".codex/sessions/2026/11/10"
    folder.mkdir(parents=True)
    usage = lambda t, i, c, o: json.dumps({"timestamp": t, "type": "event_msg", "payload": {
        "type": "token_count", "info": {"last_token_usage": {"input_tokens": i, "cached_input_tokens": c, "output_tokens": o}}}})
    # A resumed thread: rollout-<time>-<thread id>_<other id>.jsonl
    (folder / f"rollout-2026-11-10T03-39-35-{sid}_00000000-0000-4000-8000-000000000099.jsonl").write_text("\n".join([
        json.dumps({"type": "session_meta", "payload": {"id": sid}}),
        usage("2026-11-10T03:40:13.000Z", 10000, 1024, 198),
        usage("2026-11-10T03:40:19.000Z", 10500, 9000, 150),
    ]) + "\n")
    receipt = lambda session, t, i, c, o: {"event": "request_receipt", "host": "codex", "session": session, "time": t,
                                           "upstream_success": True, "input_tokens": i, "cache_read_input_tokens": c, "output_tokens": o}
    events = {
        ("codex", "main"): [receipt("main", "2026-11-10T03:40:12+00:00", 10000, 1024, 198),
                            receipt("main", "2026-11-10T03:40:19+00:00", 10500, 9000, 150)],
        ("codex", "side"): [receipt("side", "2026-11-10T03:40:34+00:00", 10100, 5888, 3073),
                            # Before the oldest call the transcript tail covers: not judged.
                            receipt("side", "2026-11-10T03:00:00+00:00", 1, 2, 3)],
    }
    tagged = st.tag(sid)
    sessions = [{"host": "codex", "id": "main", "host_session": tagged}, {"host": "codex", "id": "side", "host_session": tagged},
                {"host": "codex", "id": "other", "host_session": "0" * 16}]
    assert st.recorded(tmp_path / "state", sessions, events) == {
        ("codex", "main"): {"matched": 2, "checked": 2, "latest": True},
        ("codex", "side"): {"matched": 0, "checked": 1},
    }


def test_claude_segments_are_matched_by_the_reply_ids_claude_code_recorded(tmp_path, monkeypatch):
    """The segment that produced the latest main-line reply is the one the user is on."""
    home = tmp_path / "home"
    monkeypatch.setattr(st.Path, "home", lambda: home)
    for key in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "PI_CODING_AGENT_DIR", "DSH_HOME"):
        monkeypatch.delenv(key, raising=False)
    st._cache.clear()
    from afu_context.local_proxy import reply_tag
    sid = "00000000-0000-4000-8000-000000000001"
    folder = home / ".claude/projects/-work"
    folder.mkdir(parents=True)
    reply = lambda t, rid, **extra: json.dumps({"type": "assistant", "timestamp": t, **extra,
                                                "message": {"id": rid, "model": extra.pop("model", "m"), "content": []}})
    (folder / f"{sid}.jsonl").write_text("\n".join([
        json.dumps({"type": "user", "timestamp": "2026-11-11T12:00:00Z", "message": {"content": "hi"}}),
        reply("2026-11-11T12:05:00Z", "probe-1"),
        reply("2026-11-11T13:20:00Z", "live-1"),
        reply("2026-11-11T13:20:01Z", "live-1"),  # the same reply split into entries
        reply("2026-11-11T13:21:00Z", "live-2"),
        reply("2026-11-11T13:21:30Z", "00000000-0000-4000-8000-000000000007", model="<synthetic>"),
    ]) + "\n")
    receipt = lambda session, t, rid: {"event": "request_receipt", "host": "claude", "session": session, "time": t,
                                       "upstream_success": True, "reply": reply_tag(rid)}
    events = {
        # A --resume probe of the same session, not compacted: larger context, but not the user's line.
        ("claude", "probe"): [receipt("probe", "2026-11-11T12:05:00+00:00", "probe-1")],
        ("claude", "live"): [receipt("live", "2026-11-11T13:20:00+00:00", "live-1"),
                             receipt("live", "2026-11-11T13:21:00+00:00", "live-2"),
                             # An older gateway logged no reply tag: not judged.
                             {"event": "request_receipt", "host": "claude", "session": "live",
                              "time": "2026-11-11T13:00:00+00:00", "upstream_success": True}],
        # A title request is never written to the transcript.
        ("claude", "title"): [receipt("title", "2026-11-11T13:21:05+00:00", "title-1")],
    }
    tagged = st.tag(sid)
    sessions = [{"host": "claude", "id": i, "host_session": tagged} for i in ("probe", "live", "title")]
    assert st.recorded(tmp_path / "state", sessions, events) == {
        ("claude", "probe"): {"matched": 1, "checked": 1},
        ("claude", "live"): {"matched": 2, "checked": 2, "latest": True},
        ("claude", "title"): {"matched": 0, "checked": 1},
    }


def test_the_codex_segment_that_made_the_latest_call_is_marked(tmp_path, monkeypatch):
    """Two recorded segments (a model switch starts a new one): the latest call names the current one."""
    home = tmp_path / "home"
    monkeypatch.setattr(st.Path, "home", lambda: home)
    for key in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "PI_CODING_AGENT_DIR", "DSH_HOME"):
        monkeypatch.delenv(key, raising=False)
    st._cache.clear()
    sid = "00000000-0000-7000-8000-000000000002"
    folder = home / ".codex/sessions/2026/11/11"
    folder.mkdir(parents=True)
    usage = lambda t, i, c, o: json.dumps({"timestamp": t, "type": "event_msg", "payload": {
        "type": "token_count", "info": {"last_token_usage": {"input_tokens": i, "cached_input_tokens": c, "output_tokens": o}}}})
    (folder / f"rollout-2026-11-11T10-00-00-{sid}.jsonl").write_text("\n".join([
        usage("2026-11-11T10:00:10.000Z", 398000, 390000, 100),   # old model, never compacted
        usage("2026-11-11T11:00:10.000Z", 153000, 150000, 200),   # new model, compacted by AFU
    ]) + "\n")
    receipt = lambda session, t, i, c, o: {"event": "request_receipt", "host": "codex", "session": session, "time": t,
                                           "upstream_success": True, "input_tokens": i, "cache_read_input_tokens": c, "output_tokens": o}
    events = {("codex", "old"): [receipt("old", "2026-11-11T10:00:10+00:00", 398000, 390000, 100)],
              ("codex", "new"): [receipt("new", "2026-11-11T11:00:10+00:00", 153000, 150000, 200)]}
    tagged = st.tag(sid)
    sessions = [{"host": "codex", "id": i, "host_session": tagged} for i in ("old", "new")]
    assert st.recorded(tmp_path / "state", sessions, events) == {
        ("codex", "old"): {"matched": 1, "checked": 1},
        ("codex", "new"): {"matched": 1, "checked": 1, "latest": True},
    }


def test_parent_rollout_calls_identified_across_native_compaction_and_unsegmented_replies(isolated_home, tmp_path):
    sid = "00000000-0000-7000-8000-000000000006"
    root_id = st.tag(sid)
    path = isolated_home / ".codex/sessions/2026/11/12" / f"rollout-current-{sid}.jsonl"
    path.parent.mkdir(parents=True)
    def call(t, reply, n, thread=sid):
        return {"type": "token_usage_record", "timestamp": t,
                "payload": {"thread_id": thread, "response_id": reply, "usage":
                            {"input_tokens": n, "cached_input_tokens": 3, "output_tokens": 6}}}

    def receipt(t, rid, n, **extra):
        return {"time": t, "event": "request_receipt", "request_id": rid, "upstream_success": True,
                "input_tokens": n, "cache_read_input_tokens": 3, "output_tokens": 6, **extra}

    t1, t2, t3 = [f"2026-11-12T01:00:{s:02}Z" for s in (0, 10, 20)]
    old, new, child = [dict(id=k, host="codex", host_session=root_id) for k in ("old", "new", "child")]
    child["derived_thread"] = True
    sessions = [old, new, child]
    group = {("codex", root_id): {}}
    events = {("codex", "old"): [receipt(t3, "a", 240000, reply=st.tag("old"))],  # arrives last
              ("codex", "new"): [receipt(t2, "b", 80000, reply=st.tag("new"), applied=False)],
              ("codex", "child"): [receipt(t3, "c", 180000, applied=True)]}
    no_segment = {("codex", root_id): [receipt(t3, "d", 180000, applied=False)]}
    rows = [call(t1, "old", 240000), {"type": "compacted", "payload": {}}, call(t2, "new", 80000),
            call(t3, "next", 180000), call(t3, "child", 180000, thread="child"),
            {"type": "event_msg", "timestamp": t3, "payload": {"type": "token_count",
             "info": {"last_token_usage": {"input_tokens": 180000, "cached_input_tokens": 3, "output_tokens": 6}}}}]
    def read():
        path.write_text("\n".join(map(json.dumps, rows)))
        return st.recorded(tmp_path, sessions, events, group, no_segment)
    statuses = read()
    main = group["codex", root_id]["main"]
    assert main["last_segment"] == "new" and "segment" not in main
    assert main["input_tokens"] == 180000 and main["applied"] is False
    assert [p.get("segment") for p in main["request_points"]] == ["old", "new", None]
    assert statuses["codex", "child"] == {"checked": 1, "matched": 0}
    rows.append(call("2026-11-12T01:01:00Z", "back", 55))
    events["codex", "old"].append(receipt(t3, "e", 55, reply=st.tag("back")))
    assert read()["codex", "old"] == {"checked": 2, "matched": 2, "latest": True}
    assert group["codex", root_id]["main"]["segment"] == "old"


def test_codex_legacy_matching_needs_a_unique_call_and_receipt_in_five_seconds():
    time = "2026-11-12T02:00:00Z"
    call = {"time": time, "counts": (10, 1, 2)}
    receipt = {"time": time, "input_tokens": 10, "cache_read_input_tokens": 1, "output_tokens": 2}
    rows = [("a", receipt, False)]
    assert st.match_calls("codex", [call], rows) == {0: 0}
    assert st.match_calls("codex", [call], rows * 2) == {}
    assert st.match_calls("codex", [call, call], rows) == {}
    assert st.match_calls("codex", [{**call, "time": "2026-11-12T02:00:06Z"}], rows) == {}
    assert st.match_calls("codex", [{**call, "reply": "x"}], [("a", {**receipt, "reply": "y"}, False)]) == {}


def test_claude_native_boundary_retires_only_proven_parent_history(tmp_path, isolated_home):
    sid = "demo"
    folder = isolated_home / ".claude/projects/-work"
    folder.mkdir(parents=True)
    tag = st.tag(sid)
    sessions = [dict(host="claude", host_session=tag, id=x) for x in ("A", "B")]
    t = "2026-11-12T02:00:00Z"

    def assistant(reply, **extra):
        return {"type": "assistant", "sessionId": sid, "timestamp": t, "message": {"id": reply,
                "usage": {"input_tokens": 1, "cache_read_input_tokens": 2, "cache_creation_input_tokens": 3}}, **extra}
    rows = [assistant("one"), {"type": "system", "subtype": "compact_boundary", "sessionId": sid},
            assistant("two"), assistant("side", isSidechain=True), assistant("wrong", sessionId="else")]
    (folder / "demo.jsonl").write_text("\n".join(map(json.dumps, rows)))
    events = {("claude", seg): [{"event": "request_receipt", "time": t, "upstream_success": True, "reply": st.tag(name)}]
              for seg, name in [("A", "one"), ("B", "two")]}
    groups = {("claude", tag): {}}
    seen = st.recorded(tmp_path, sessions, events, groups)
    assert seen == {("claude", "A"): {"checked": 1, "matched": 1, "superseded": True},
                    ("claude", "B"): {"checked": 1, "matched": 1, "latest": True}}
    main = groups["claude", tag]["main"]
    assert main["segment"] == "B" and main["input_tokens"] == 6
    assert len(main["request_points"]) == 2


def test_windowed_mixed_codex_transcript_skips_mirrors_and_damaged_rows(tmp_path, isolated_home):
    sid = "00000000-0000-7000-8000-000000000006"
    path = isolated_home / ".codex/sessions/2026/11/12" / f"rollout-{sid}.jsonl"
    path.parent.mkdir(parents=True)
    t = lambda day: f"2026-11-{day:02}T01:00:00Z"
    def usage(n):
        return dict(input_tokens=n, cached_input_tokens=n-1, output_tokens=1)
    def legacy(day, n):
        return {"timestamp": t(day), "type": "event_msg", "payload": {"type": "token_count", "info": {"last_token_usage": usage(n)}}}
    path.write_text("\n".join(map(json.dumps, [
        legacy(8, 100),
        {"type": "token_usage_record", "timestamp": t(10),
         "payload": {"thread_id": sid, "response_id": "r2", "usage": usage(200)}},
        legacy(10, 200),  # mirror
        {"type": "event_msg", "timestamp": t(11), "payload": {"type": "token_count", "info": "incompatible"}},
        {"type": "token_usage_record", "timestamp": t(11), "payload": {"usage": 7}},
        legacy(12, 300)])))
    assert [p["counts"][0] for p in st.codex_usage(path)] == [100, 200, 300]
    key = "codex", st.tag(sid)
    groups = {key: {}}
    st.recorded(tmp_path, [], {}, groups, since=st._instant(t(10)))
    assert [p["input_tokens"] for p in groups[key]["main"]["request_points"]] == [200, 300]
    groups = {key: {}}
    st.recorded(tmp_path, [], {}, groups, since=st._instant(t(13)))
    assert "main" not in groups[key]


def test_bad_transcript_does_not_hide_other_claude_conversations(tmp_path, isolated_home):
    folder = isolated_home / ".claude/projects/-work"
    folder.mkdir(parents=True)
    for sid, message in [("bad", "unexpected"), ("good", {"id": "ok", "usage": {"input_tokens": 4}})]:
        (folder / f"{sid}.jsonl").write_text(json.dumps({"type": "assistant", "message": message,
            "timestamp": "2026-11-12T00:00:00Z"}))
    groups = {("claude", st.tag(sid)): {} for sid in ("bad", "good")}
    st.recorded(tmp_path, [], {}, groups)
    assert "main" not in groups["claude", st.tag("bad")]
    assert groups["claude", st.tag("good")]["main"]["input_tokens"] == 4


def test_zero_usage_placeholders_are_not_context(tmp_path, isolated_home):
    """Zero-usage entries must not reset the displayed context size."""
    from afu_context.local_proxy import reply_tag
    sid = "00000000-0000-4000-8000-000000000008"
    path = isolated_home / ".claude/projects/-work" / f"{sid}.jsonl"
    path.parent.mkdir(parents=True)
    zero = {"input_tokens": 0, "output_tokens": 0}
    entry = lambda t, rid, usage: {"type": "assistant", "timestamp": f"2026-11-12T07:57:{t:02}Z", "sessionId": sid,
                                   "message": {"id": rid, "model": "fixture-model", "usage": usage, "content": []}}
    path.write_text("\n".join(map(json.dumps, [
        # Claude Code writes one reply as several entries; only the last carries the provider's count.
        entry(1, "r1", zero), entry(2, "r1", zero),
        entry(3, "r1", {"input_tokens": 909, "cache_read_input_tokens": 4000, "cache_creation_input_tokens": 0, "output_tokens": 846}),
        # A reply whose usage never arrived has no context, not zero.
        entry(5, "r2", zero),
    ])) + "\n")
    calls = st.claude_replies(path)
    assert [(c["reply"], c.get("input_tokens"), c["time"][-3:]) for c in calls] == [
        (reply_tag("r1"), 4909, "01Z"), (reply_tag("r2"), None, "05Z")]
    # The gateway's receipt then supplies the count for the second reply.
    receipt = {"event": "request_receipt", "host": "claude", "session": "seg", "time": "2026-11-12T07:57:05+00:00",
               "upstream_success": True, "reply": reply_tag("r2"), "input_tokens": 49000, "request_id": "q"}
    key = "claude", st.tag(sid)
    groups = {key: {}}
    st.recorded(tmp_path, [{"host": "claude", "id": "seg", "host_session": key[1]}], {("claude", "seg"): [receipt]}, groups)
    assert [p.get("input_tokens") for p in groups[key]["main"]["request_points"]] == [4909, 49000]

    codex_sid = "00000000-0000-7000-8000-000000000009"
    rollout = isolated_home / ".codex/sessions/2026/11/12" / f"rollout-{codex_sid}.jsonl"
    rollout.parent.mkdir(parents=True)
    count = lambda t, n: {"timestamp": f"2026-11-12T01:00:{t:02}Z", "type": "event_msg", "payload": {"type": "token_count",
                          "info": {"last_token_usage": {"input_tokens": n, "cached_input_tokens": max(0, n - 1), "output_tokens": 1 if n else 0}}}}
    rollout.write_text("\n".join(map(json.dumps, [count(1, 14500), count(2, 0), count(3, 3200)])))
    assert [c["counts"][0] for c in st.codex_usage(rollout)] == [14500, 3200]


def test_a_new_codex_thread_title_shows_before_the_database_checkpoint(tmp_path, isolated_home):
    """Codex writes new threads to state_N.sqlite-wal; the main file's mtime stays put until a checkpoint."""
    import os
    codex = isolated_home / ".codex"
    codex.mkdir(parents=True, exist_ok=True)
    db_path = codex / "state_5.sqlite"
    db = sqlite3.connect(db_path)
    db.execute("pragma journal_mode=wal")
    db.execute("pragma wal_autocheckpoint=0")
    db.execute("create table threads (id text, title text, first_user_message text)")
    db.execute("insert into threads values ('old-thread', 'Old', '')")
    db.commit()
    db.execute("pragma wal_checkpoint(truncate)")
    st._cache.clear()
    old, new = st.tag("old-thread"), st.tag("00000000-0000-7000-8000-00000000000a")
    assert st.codex_titles(codex, {old, new}) == {old: "Old"}
    before = db_path.stat()
    db.execute("insert into threads values ('00000000-0000-7000-8000-00000000000a', 'Reply with just: ok', '')")
    db.commit()
    os.utime(db_path, ns=(before.st_atime_ns, before.st_mtime_ns))  # only the WAL changed
    assert db_path.stat().st_size == before.st_size
    assert st.codex_titles(codex, {old, new}) == {old: "Old", new: "Reply with just: ok"}
    db.close()
