import asyncio
import json
from afu_context.management import main,native_location
from afu_context.native_install import read
from test_native_install import cleanup

async def test_manual_settings_reset_to_auto_with_isolated_generations(tmp_path,capsys,monkeypatch):
    monkeypatch.setenv('AFU_RUNTIME_DIR',str(tmp_path/'runtime'))
    state=tmp_path/'state';config=tmp_path/'config'
    common=['claude','--state',str(state),'--config-dir',str(config),'--no-autostart','--upstream','http://127.0.0.1:9']
    try:
        assert await asyncio.to_thread(main,['install',*common,'--context-window','1000000','--ratio','0.25'])==0
        _,old,_=native_location(state,'claude',str(config))
        assert read(old/'service.json')['ratio']==.25
        assert await asyncio.to_thread(main,['install',*common,'--context-window','auto','--ratio','auto'])==0
        _,new,_=native_location(state,'claude',str(config))
        assert old!=new and read(new/'service.json')['window'] is None and read(new/'service.json')['ratio'] is None
        assert await asyncio.to_thread(main,['install',*common])==0
        assert native_location(state,'claude',str(config))[1]==new
    finally:
        for root in (state/'native').glob('*'):cleanup(root)
