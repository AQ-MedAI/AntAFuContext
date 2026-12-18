"""Reclaim only proven released generations; unknown ownership always pins data."""
import os
import hashlib
import re
import shutil
import sys
import time
import urllib.request
from pathlib import Path
from contextlib import contextmanager

from . import native_install as n
from .lifecycle import lease_state
from .platform_runtime import process_alive


@contextmanager
def cache_guard(base):
    guard=base/'.gc-lock'
    base.mkdir(parents=True,exist_ok=True,mode=0o700)
    # same atomic directory guard used by npm startup leases.
    try:
        guard.mkdir(mode=0o700)
    except FileExistsError:
        # Recover only a guard whose recorded owner is provably gone.
        try:
            owner=n.read(guard/'owner.json').get('pid')
        except (OSError,ValueError):
            owner=None
        if owner is None or alive(owner):
            raise
        (guard/'owner.json').unlink(missing_ok=True)
        guard.rmdir()
        guard.mkdir(mode=0o700)
    n.write(guard/'owner.json', {'pid':os.getpid()})
    try:
        yield
    finally:
        (guard/'owner.json').unlink()
        guard.rmdir()


def alive(pid):
    if os.name != "posix":return True  # No Windows process probing/retirement.
    if type(pid) is not int or pid<=0:return True
    try:os.kill(pid,0);return True
    except ProcessLookupError:return False
    except PermissionError:return True


LOG_MAX_AGE=30*86400       # logs are kept 30 days (the dashboard's range)


def log_writer_alive(pid):
    if os.name != "nt":return alive(pid)
    if type(pid) is not int or not 0 < pid <= 0xffffffff:return True
    # query only; an unknown/inaccessible process must retain its logs.
    # Keep generation/cache retirement's more conservative policy unchanged.
    try:return process_alive(pid)
    except OSError:return True


def prune_logs(state, *, dry_run=True, now=None):
    """Remove event logs older than LOG_MAX_AGE whose writer has exited.

    Covers every log name: current files, numbered rotations (.N.jsonl and
    .N.jsonl.gz) and the .previous.jsonl of older releases.
    """
    from .diagnostics import LOG_NAME
    now=time.time() if now is None else now
    logs=state/'logs'
    if not logs.is_dir() or logs.is_symlink():return []
    results=[]
    for path in sorted(logs.iterdir()):
        try:
            if path.is_symlink() or not path.is_file():continue
            match=LOG_NAME.fullmatch(path.name)
            if not match or now-path.stat().st_mtime<LOG_MAX_AGE:continue
        except OSError:continue
        if log_writer_alive(int(match.group(1))):continue
        if not dry_run:path.unlink(missing_ok=True)
        results.append({'kind':'log','name':path.name,'action':'would_remove' if dry_run else 'removed','reason':None})
    return results


def prune_compact_store(state, *, dry_run=True, now=None):
    """Remove Pi/DSH compaction state of sessions untouched for LOG_MAX_AGE.

    <state>/compact.sqlite keeps every snapshot, summary and recovery source
    the Pi/DSH worker wrote, without limit. A session whose newest snapshot
    is older than 30 days is finished; its rows go, with the summaries and
    sources no remaining snapshot refers to. A locked database (a worker
    writing now) is left for the next run.
    """
    import json
    import sqlite3
    now=time.time() if now is None else now
    path=state/'compact.sqlite'
    if not path.is_file() or path.is_symlink():return []
    from datetime import datetime,timezone
    cutoff=datetime.fromtimestamp(now-LOG_MAX_AGE,timezone.utc).isoformat()
    try:
        db=sqlite3.connect(path,timeout=0.5)
    except sqlite3.Error:
        return []
    try:
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'compact_snapshot' not in tables:return []
        old=[r[0] for r in db.execute(
            "SELECT session_id FROM compact_snapshot GROUP BY session_id HAVING MAX(created_at) < ?",(cutoff,))]
        if not old:return []
        if dry_run:
            return [{'kind':'compact_state','name':f'{len(old)} sessions','action':'would_remove','reason':None}]
        with db:
            db.executemany("DELETE FROM compact_snapshot WHERE session_id=?",[(s,) for s in old])
            # Summaries and sources still referenced by a kept snapshot stay.
            keep_artifacts,keep_sources=set(),set()
            for (raw,) in db.execute("SELECT snapshot_json FROM compact_snapshot"):
                try:snapshot=json.loads(raw)
                except ValueError:continue
                for artifact in snapshot.get('artifacts') or []:
                    if isinstance(artifact,dict) and isinstance(artifact.get('id'),str):
                        keep_artifacts.add(artifact['id'])
                text=raw
                keep_sources.update(re.findall(r'"source_id":\s*"([^"]+)"',text))
            if 'context_artifact' in tables:
                rows=list(db.execute("SELECT artifact_id, artifact_json FROM context_artifact"))
                parents={}
                for aid,raw in rows:
                    try:parents.setdefault(aid,set()).update(json.loads(raw).get('parent_artifact_ids') or [])
                    except (ValueError,AttributeError):pass
                # A kept summary keeps the summaries it was built on.
                pending=list(keep_artifacts)
                while pending:
                    for parent in parents.get(pending.pop(),()):
                        if isinstance(parent,str) and parent not in keep_artifacts:
                            keep_artifacts.add(parent);pending.append(parent)
                for aid,raw in rows:
                    if aid in keep_artifacts:
                        keep_sources.update(re.findall(r'"source_id":\s*"([^"]+)"',raw))
                        continue
                    db.execute("DELETE FROM context_artifact WHERE artifact_id=?",(aid,))
            if 'context_source' in tables:
                for (sid,) in list(db.execute("SELECT DISTINCT source_id FROM context_source")):
                    if sid not in keep_sources:
                        db.execute("DELETE FROM context_source WHERE source_id=?",(sid,))
        try:db.execute("VACUUM")
        except sqlite3.Error:pass
        return [{'kind':'compact_state','name':f'{len(old)} sessions','action':'removed','reason':None}]
    except sqlite3.OperationalError:
        return [{'kind':'compact_state','name':'compact.sqlite','action':'keep','reason':'database_busy'}]
    finally:
        db.close()


def keep_generation_logs(state, root):
    """Move a generation's event logs to <state>/logs before the generation is removed.

    Older releases wrote gateway logs inside the generation directory; they
    are the dashboard's history and must outlive it. Names get the generation
    as prefix so they stay unique.
    """
    from .diagnostics import LOG_NAME
    source=root/'logs'
    if not source.is_dir() or source.is_symlink():return
    target=state/'logs'
    target.mkdir(parents=True,exist_ok=True,mode=0o700)
    tag=re.sub(r'[^A-Za-z0-9]','',root.name.split('-generation-')[-1])[:40] or 'base'
    for path in source.iterdir():
        if path.is_symlink() or not path.is_file() or not LOG_NAME.fullmatch(path.name):continue
        host='claude' if root.name.startswith('claude') else 'codex' if root.name.startswith('codex') else 'unknown'
        name=path.name if path.name.startswith(f'events-{host}-') else path.name.replace('events-',f'events-{host}-{tag}-',1)
        destination=target/name
        if destination.exists():continue
        try:path.replace(destination)
        except OSError:shutil.copy2(path,destination)


def collect(state, *, dry_run=True, runtime_dir=None, min_age=86400):
    results=[]
    with n.lock(state/'integrations'):
        current={n.read(p).get('location') for p in (state/'integrations').glob('*.json')}
        current={name for name in current if isinstance(name,str) and name not in ('.','..') and Path(name).name==name and not n.read(state/'native'/name/'install.json').get('removed')}
        for root in (state/'native').iterdir() if (state/'native').exists() else []:
            if not root.is_dir() or root.is_symlink():continue
            if root.name.endswith(".summaries") and not (root / "install.json").exists():
                continue  # Profile-level summary cache shared by gateway generations.
            reason=None
            receipt=n.read(root/'install.json')
            if root.name in current:reason='current_generation'
            elif (root/'upgrade-pending.json').exists():reason='pending_upgrade'
            elif not (root/'retired').exists():reason='not_retired'
            elif receipt.get('lifecycle_protocol')!=1:reason='legacy_ownership_unknown'
            elif lease_state(root)!='released':reason='client_active_or_unknown'
            health=n.health_info(n.read(root/'service.json'))
            if not reason and health:
                reason='awaiting_idle_retirement'
                if not dry_run and health.get('lifecycle_protocol')==1:
                    request=urllib.request.Request(n.url(n.read(root/'service.json'))+'/_afu/retire',data=b'',method='POST')
                    try:
                        urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request,timeout=2).close()
                    except OSError:pass
            if not reason and not (root/'retirement-complete').exists():reason='retirement_not_confirmed'
            if not reason:
                try:
                    if alive(int((root/'pid').read_text())):reason='process_still_alive'
                except (ValueError,OSError):reason='process_identity_unknown'
            if not reason and not dry_run:
                # No PID is terminated. Only an already-exited, retired gateway
                # with released leases is deleted, under its lifecycle guard.
                with n.lock(root,'lifecycle.lock'):
                    if lease_state(root)=='released':
                        keep_generation_logs(state,root)
                        shutil.rmtree(root)
                    else:reason='client_active_or_unknown'
            results.append({'kind':'gateway','name':root.name,'action':'keep' if reason else ('would_remove' if dry_run else 'removed'),'reason':reason})
    results.extend(prune_logs(state,dry_run=dry_run))
    results.extend(prune_compact_store(state,dry_run=dry_run))
    base=Path(runtime_dir or os.environ.get('AFU_RUNTIME_DIR',state/'runtimes')).expanduser().resolve()
    if not base.exists():return results
    try:
        with cache_guard(base):
            if not dry_run:
                n.write(base/'.owners'/(hashlib.sha256(str(state.resolve()).encode()).hexdigest()+'.json'),{'state':str(state.resolve())})
            states={state.resolve()}
            for owner in (base/'.owners').glob('*.json'):
                value=n.read(owner).get('state')
                if isinstance(value,str) and Path(value).is_absolute():states.add(Path(value))
            referenced={Path(n.read(p).get('runtime_prefix','/')).resolve() for directory in states for p in (directory/'native').glob('*/install.json')}
            referenced.add(Path(sys.prefix).resolve())
            protected=set()
            for file in (base/'.clients').glob('*.json'):
                record=n.read(file)
                if alive(record.get('pid')):protected.add(record.get('build'))
                elif not dry_run:file.unlink()
            for folder in base.iterdir():
                if not folder.is_dir() or folder.is_symlink() or not re.fullmatch(r'[a-f0-9]{64}(?:-(?:repair|pi-generation|dsh-generation)-[a-f0-9-]+)?',folder.name):continue
                build=folder.name[:64]
                reason=None
                if folder.resolve() in referenced or build in protected:reason='runtime_in_use'
                elif any(base.glob(build+'*.lock')):reason='installation_in_progress'
                elif time.time()-folder.stat().st_mtime<min_age:reason='retention_period'
                elif (n.read(folder/'afu-ready.json') or n.read(folder/'platform-ready.json')).get('cache_protocol')!=1:reason='legacy_cache_ownership_unknown'
                if not reason and not dry_run:shutil.rmtree(folder)
                results.append({'kind':'runtime','name':folder.name,'action':'keep' if reason else ('would_remove' if dry_run else 'removed'),'reason':reason})
    except FileExistsError:
        results.append({'kind':'runtime','action':'keep','reason':'cache_startup_in_progress'})
    return results
