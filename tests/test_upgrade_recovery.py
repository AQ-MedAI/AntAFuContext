import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from afu_context import native_install as n
from afu_context.upgrade_transaction import recover
from test_native_install import cleanup

@pytest.mark.parametrize(('host','phase'), [('codex','hooks'), ('codex','config'), ('codex','pointer'), ('claude','config'), ('claude','pointer')])
async def test_real_process_exit_recovers_complete_generation(tmp_path,host,phase):
    if os.name == 'nt' and host == 'codex':
        pytest.skip('Windows Codex native integration is explicitly unsupported')
    directory=tmp_path/'config';old=tmp_path/'native/old';new=tmp_path/'native/new'
    _,default=n.default_paths(host,str(directory));pointer=tmp_path/'integrations'/(default.name+'.json')
    config=directory/('config.toml' if host=='codex' else 'settings.json')
    try:
        await asyncio.to_thread(n.install,host,directory,old,upstream='http://127.0.0.1:9')
        n.write(pointer,{'location':old.name});before_pid=(old/'pid').read_text()
        target={'hooks':directory/'hooks.json','config':config,'pointer':pointer}[phase]
        script='''import os,sys
from pathlib import Path
from afu_context import native_install as n
original=n.write
def write(p,value):
 original(p,value)
 if p==Path(sys.argv[4]):os._exit(77)
n.write=write
n.install(sys.argv[6],Path(sys.argv[1]),Path(sys.argv[2]),upstream='http://127.0.0.1:9',previous_root=Path(sys.argv[3]),management_pointer=Path(sys.argv[5]))
'''
        result=await asyncio.to_thread(subprocess.run,[sys.executable,'-c',script,str(directory),str(new),str(old),str(target),str(pointer),host],timeout=45 if os.name=='nt' else 15)
        assert result.returncode==77 and (new/'upgrade-pending.json').exists()
        assert await asyncio.to_thread(recover,new)=='committed'
        assert n.read(pointer)['location']=='new'
        route=n.read(config)['openai_base_url'] if host=='codex' else n.read(config)['env']['ANTHROPIC_BASE_URL']
        assert route==n.url(n.read(new/'service.json'))
        assert (old/'pid').read_text()==before_pid and n.healthy(n.read(old/'service.json'))
        assert not (new/'upgrade-pending.json').exists()
    finally:cleanup(old);cleanup(new)

async def test_disk_full_before_journal_never_changes_route(tmp_path,monkeypatch):
    directory=tmp_path/'config';old=tmp_path/'old';new=tmp_path/'new'
    try:
        await asyncio.to_thread(n.install,'claude',directory,old,upstream='http://127.0.0.1:9')
        before=(directory/'settings.json').read_bytes();original=n.write
        def fail(p,value):
            if p.name=='upgrade-pending.json':raise OSError(28,'disk full')
            original(p,value)
        monkeypatch.setattr(n,'write',fail)
        with pytest.raises(OSError):await asyncio.to_thread(n.install,'claude',directory,new,previous_root=old)
        assert (directory/'settings.json').read_bytes()==before
    finally:cleanup(old);cleanup(new)

async def test_interrupted_upgrade_preserves_user_edits_and_can_rollback(tmp_path,monkeypatch):
    directory=tmp_path/'config';old=tmp_path/'native/old';new=tmp_path/'native/new'
    _,default=n.default_paths('claude',str(directory));pointer=tmp_path/'integrations'/(default.name+'.json')
    try:
        await asyncio.to_thread(n.install,'claude',directory,old,upstream='http://127.0.0.1:9')
        n.write(pointer,{'location':old.name});original=n.write;before=n.read(directory/'settings.json')
        def fail(p,value):
            if p==pointer:raise OSError('pointer unavailable')
            original(p,value)
        monkeypatch.setattr(n,'write',fail)
        with pytest.raises(OSError):await asyncio.to_thread(n.install,'claude',directory,new,previous_root=old,management_pointer=pointer)
        monkeypatch.setattr(n,'write',original)
        candidate=n.read(directory/'settings.json');changed={**candidate,'user_setting':'keep'};n.write(directory/'settings.json',changed)
        with pytest.raises(ValueError,match='user_edit'):recover(new)
        assert n.read(directory/'settings.json')['user_setting']=='keep'
        n.write(directory/'settings.json',candidate)
        monkeypatch.setattr(n,'start',lambda root: (_ for _ in ()).throw(ValueError('failed')))
        assert recover(new)=='rolled_back'
        assert n.read(directory/'settings.json')==before and n.read(pointer)['location']==old.name
    finally:cleanup(old);cleanup(new)
