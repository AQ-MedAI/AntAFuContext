import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from afu_context import native_install as n
from afu_context.lifecycle import GatewayLifecycle,process_identity,lease_state
from afu_context.garbage_collect import collect

async def test_retirement_protects_active_client_requests_jobs_and_unknown(tmp_path):
    child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'])
    stop=asyncio.Event();life=GatewayLifecycle(tmp_path,stop,idle_seconds=0)
    life.proxy=SimpleNamespace(jobs={});n.atomic(tmp_path/'retired','yes')
    try:
        n.write(tmp_path/'leases/client.json',process_identity(child.pid))
        assert not await life.retire()
        child.terminate();child.wait(timeout=5)
        life.active=1;assert not await life.retire();life.active=0
        life.proxy.jobs['summary']=object();assert not await life.retire();life.proxy.jobs.clear()
        n.atomic(tmp_path/'untracked-client','unknown');assert not await life.retire();(tmp_path/'untracked-client').unlink()
        if os.name == "nt":
            # Windows has no verified process ancestry: keep unknown clients safe.
            assert process_identity(child.pid) is None
            assert lease_state(tmp_path) == 'unknown'
            assert not await life.retire() and not stop.is_set()
        else:
            assert await life.retire() and stop.is_set()
    finally:
        if child.poll() is None:child.terminate();child.wait(timeout=5)


def test_gc_cache_leases_retention_and_references(tmp_path):
    state=tmp_path/'state';base=tmp_path/'runtime';build='a'*64;folder=base/build
    n.write(folder/'afu-ready.json',{'build':build,'cache_protocol':1})
    n.write(base/'.clients/live.json',{'pid':os.getpid(),'build':build})
    entries=collect(state,dry_run=False,runtime_dir=base,min_age=0)
    assert folder.exists() and entries[-1]['reason']=='runtime_in_use'
    (base/'.clients/live.json').unlink()
    n.write(state/'native/old/install.json',{'runtime_prefix':str(folder)})
    assert collect(state,dry_run=False,runtime_dir=base,min_age=0)[-1]['reason']=='runtime_in_use'
    (state/'native/old/install.json').unlink()
    assert collect(state,dry_run=True,runtime_dir=base,min_age=0)[-1]['action']=='would_remove' and folder.exists()
    assert collect(state,dry_run=False,runtime_dir=base,min_age=0)[-1]['action']=='removed' and not folder.exists()


def test_gc_retains_unknown_and_pending_generations(tmp_path):
    for name in ['legacy','pending']:
        root=tmp_path/'native'/name;n.write(root/'install.json',{'host':'claude','directory':str(tmp_path/'config')});n.atomic(root/'retired','yes')
    n.write(tmp_path/'native/pending/upgrade-pending.json',{})
    entries=collect(tmp_path,runtime_dir=tmp_path/'cache')
    assert {x['reason'] for x in entries}=={'legacy_ownership_unknown','pending_upgrade'}


def test_cache_shared_state_and_install_guard(tmp_path):
    state=tmp_path/'one';other=tmp_path/'two';base=tmp_path/'cache';build='b'*64;folder=base/build
    n.write(folder/'afu-ready.json',{'build':build,'cache_protocol':1})
    n.write(base/'.owners/other.json',{'state':str(other)})
    n.write(other/'native/live/install.json',{'runtime_prefix':str(folder)})
    assert collect(state,dry_run=False,runtime_dir=base,min_age=0)[-1]['reason']=='runtime_in_use'
    assert folder.exists()
    (other/'native/live/install.json').unlink()
    (base/'.gc-lock').mkdir()
    assert folder.exists()
    collect(state,dry_run=False,runtime_dir=base,min_age=0)
    assert folder.exists()


def test_prune_logs_removes_only_old_closed_logs_of_every_kind(tmp_path):
    import os, time
    from afu_context.garbage_collect import prune_logs
    logs = tmp_path / 'logs'; logs.mkdir()
    old = time.time() - 40 * 86400
    dead = 2_000_000_001
    names = [f'events-{dead}-{"a"*32}.jsonl', f'events-{dead}-{"b"*32}.previous.jsonl',
             f'events-codex-0554d33db26b-{dead}-{"c"*32}.3.jsonl.gz', f'events-pi-adapter-{dead}-{"d"*32}.jsonl',
             f'events-{os.getpid()}-{"e"*32}.jsonl']          # writer still running
    for name in names:
        f = logs / name; f.write_text('{}\n'); os.utime(f, (old, old))
    recent = logs / f'events-{dead}-{"f"*32}.jsonl'; recent.write_text('{}\n')   # 0 days old
    other = logs / 'management-error.json'; other.write_text('{}'); os.utime(other, (old, old))
    assert len(prune_logs(tmp_path, dry_run=True)) == 4 and len(list(logs.iterdir())) == 7
    prune_logs(tmp_path, dry_run=False)
    assert {p.name for p in logs.iterdir()} == {names[4], recent.name, other.name}
    # Many recent files are all kept (no count limit within 30 days).
    for i in range(80):
        (logs / f'events-{dead}-{i:032x}.jsonl').write_text('{}\n')
    assert prune_logs(tmp_path, dry_run=False) == []


def test_windows_log_probe_retains_unknown_processes(monkeypatch):
    from afu_context import garbage_collect as gc
    monkeypatch.setattr(gc, 'os', SimpleNamespace(name='nt'))
    def unknown(pid):
        raise OSError('query unavailable')
    monkeypatch.setattr(gc, 'process_alive', unknown)
    assert gc.log_writer_alive(123)
    for pid in (0, -1, 2**32, None, True):
        assert gc.log_writer_alive(pid)
    monkeypatch.setattr(gc, 'process_alive', lambda pid: False)
    assert not gc.log_writer_alive(123)
    assert gc.alive(123)  # Generation/cache retirement remains conservative.


def test_untracked_request_blocks_retirement_only_until_quiet(tmp_path):
    """An unattributed request keeps an old generation alive for a while, not forever."""
    import afu_context.lifecycle as lc
    n.atomic(tmp_path/'untracked-client','unattributed request; retain gateway\n')
    assert lease_state(tmp_path) == 'unknown'
    old = time.time() - lc.UNTRACKED_GRACE_SECONDS - 5
    os.utime(tmp_path/'untracked-client', (old, old))
    assert lease_state(tmp_path) == 'released'
    if os.name != 'nt':
        child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'])
        try:
            n.write(tmp_path/'leases/client.json',process_identity(child.pid))
            assert lease_state(tmp_path) == 'active'  # a live tracked client still wins
        finally:
            child.terminate();child.wait(timeout=5)
        assert lease_state(tmp_path) == 'released'


async def test_a_generation_no_client_ever_used_retires(tmp_path):
    """Replaced by an upgrade right after install, before any session: no lease
    and no untracked request was ever recorded. It used to stay 'unknown' and
    run forever under its login service."""
    assert lease_state(tmp_path) == 'released'
    stop=asyncio.Event();life=GatewayLifecycle(tmp_path,stop,idle_seconds=0)
    life.proxy=SimpleNamespace(jobs={})
    assert not await life.retire()  # not retired yet: it is the current generation
    n.atomic(tmp_path/'retired','new sessions use a newer generation\n')
    assert await life.retire() and stop.is_set()


async def test_compact_store_keeps_recent_sessions_and_what_they_refer_to(tmp_path):
    """Pi/DSH compaction state of a session untouched for 30 days is removed;
    a recent session keeps its snapshots, summaries and recovery sources."""
    import sqlite3
    from afu_context.compact import build_default_plugin
    from afu_context.garbage_collect import prune_compact_store, LOG_MAX_AGE
    from afu_context_core import ContextRequest, ContextItem, SourceRef
    from afu_context_compact import CompressionOutput

    class Short:
        def compress(self, request):
            return CompressionOutput(content="Summary.")
    plugin = build_default_plugin(state_path=tmp_path / "compact.sqlite", compressor=Short(), trigger_tokens=100)
    src = SourceRef(provider="pi.session", source_id="s")
    def request(session, tag):
        items = [ContextItem(id=f"{tag}{i}", kind="user" if i % 2 == 0 else "assistant", content=f"{tag} " * 200, source=src) for i in range(6)]
        items.append(ContextItem(id=f"{tag}-now", kind="user", content="now", source=src))
        return ContextRequest(items=items, token_budget=100_000, mode="sync", session_id=session, metadata={"host_context_tokens": 5_000})
    await plugin.compact(request("old", "o"))
    await plugin.compact(request("new", "n"))
    db = sqlite3.connect(tmp_path / "compact.sqlite")
    db.execute("UPDATE compact_snapshot SET created_at='2000-01-01T00:00:00+00:00' WHERE session_id='old'")
    db.commit()
    counts = lambda: {t: db.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("compact_snapshot", "context_artifact", "context_source")}
    before = counts()
    assert prune_compact_store(tmp_path, dry_run=True)[0]["action"] == "would_remove" and counts() == before
    prune_compact_store(tmp_path, dry_run=False)
    after = counts()
    assert after["compact_snapshot"] == db.execute("SELECT count(*) FROM compact_snapshot WHERE session_id='new'").fetchone()[0] > 0
    assert 0 < after["context_artifact"] < before["context_artifact"]
    assert 0 < after["context_source"] < before["context_source"]
    # The recent session still compacts from its stored state.
    result = await plugin.compact(request("new", "n"))
    assert any(i.kind == "artifact" for i in result.items)
