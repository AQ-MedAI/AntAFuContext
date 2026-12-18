import argparse
import json
from pathlib import Path
import pytest
from afu_context import management as m
from afu_context import native_install as n
from afu_context import upgrade_transaction as u
from afu_context.local_cli import resolve_host_policy
from afu_context.management_errors import diagnostic

@pytest.mark.parametrize('host',['pi','dsh'])
def test_saved_policy_and_precedence(tmp_path,monkeypatch,capsys,host):
    monkeypatch.setenv('AFU_STATE_DIR',str(tmp_path/'state'))
    monkeypatch.setenv('AFU_RUNTIME_DIR',str(tmp_path/'cache'))
    monkeypatch.delenv('AFU_CONTEXT_WINDOW',raising=False);monkeypatch.delenv('AFU_TRIGGER_RATIO',raising=False)
    (tmp_path/f'src/afu_host_integrations/{host}/dist').mkdir(parents=True)
    (tmp_path/f'src/afu_host_integrations/{host}/dist/index.js').touch()
    monkeypatch.setattr('afu_context.local_cli.install_root',lambda:tmp_path)
    assert m.main(['install',host,'--ratio','0.2','--context-window','100000'])==0
    args=argparse.Namespace(platform=host);resolve_host_policy(args)
    assert (args.context_window,args.ratio)==(100000,.2)
    monkeypatch.setenv('AFU_TRIGGER_RATIO','0.3')
    args=argparse.Namespace(platform=host);resolve_host_policy(args);assert args.ratio==.3
    args=argparse.Namespace(platform=host,context_window=None,ratio=None);resolve_host_policy(args);assert args.ratio is None
    assert m.main(['upgrade',host])==0
    assert n.read(tmp_path/f'state/integrations/{host}.json')['ratio']==.2
    assert m.main(['install',host,'--ratio','auto','--context-window','auto'])==0
    saved=n.read(tmp_path/f'state/integrations/{host}.json');assert saved['ratio'] is None and saved['window'] is None
    assert m.main(['install',host,'--ratio','nan'])==1
    error=json.loads(capsys.readouterr().out.splitlines()[-1]);assert error['reason']=='INVALID_TRIGGER_RATIO'
    assert n.read(tmp_path/f'state/integrations/{host}.json')==saved


def test_unrelated_recovery_conflict_does_not_block(tmp_path,monkeypatch):
    for name,host in [('a','claude'),('b','codex')]:
        n.write(tmp_path/f'native/{name}/install.json',{'host':host,'directory':str(tmp_path/name)})
        n.write(tmp_path/f'native/{name}/upgrade-pending.json',{})
    seen=[]
    def recover(root):
        seen.append(root.name)
        if root.name=='a':raise ValueError('upgrade_user_edit_conflict')
        return 'committed'
    monkeypatch.setattr(u,'recover',recover)
    assert u.recover_all(tmp_path,host='codex',directory=tmp_path/'b')==['committed']
    assert seen==['b']
    with pytest.raises(ValueError):u.recover_all(tmp_path,host='claude',directory=tmp_path/'a')


def test_diagnostics_never_log_exception_secrets(tmp_path,monkeypatch,capsys):
    monkeypatch.setattr(m,'report',lambda *a,**k: (_ for _ in ()).throw(RuntimeError('secret-token-test https://example.com/?key=secret')))
    assert m.main(['status','--state',str(tmp_path),'--json'])==1
    output=capsys.readouterr().out;record=(tmp_path/'logs/management-error.json').read_text()
    assert 'secret' not in output+record
    assert json.loads(output)['phase']=='status'
    assert diagnostic(PermissionError(), 'install')['reason']=='PERMISSION_DENIED'


def test_an_unreachable_model_service_at_install_says_so_without_the_url():
    error = ValueError("cannot reach https://chatgpt.com (connect_timeout); nothing was changed. connecting to the model server timed out")
    result = diagnostic(error, 'install')
    assert result['reason'] == 'UPSTREAM_UNREACHABLE' and 'proxy' in result['hint']
    assert 'chatgpt.com' not in json.dumps(result)


def test_linux_startup_reports_registration_separately_from_health(tmp_path, monkeypatch):
    monkeypatch.setattr(m.sys, 'platform', 'linux')
    assert m.linux_startup_status(tmp_path, False, 'codex')['startup']['mode'] == 'not_installed'
    manual = m.linux_startup_status(tmp_path, True, 'codex')['startup']
    assert manual['mode'] == 'manual'
    assert '--no-autostart' in manual['help'] and '--config-dir/--state' in manual['help']
    unit = tmp_path / 'test.service'; unit.write_text('owned service')
    n.write(tmp_path / 'autostart.json', {'path': str(unit), 'content': 'owned service'})
    registered = m.linux_startup_status(tmp_path, True, 'codex')['startup']
    assert registered['mode'] == 'registration_recorded'
    assert registered['manager_state'] == 'not_probed'
    unit.write_text('user changed service')
    assert m.linux_startup_status(tmp_path, True, 'codex')['startup']['mode'] == 'registration_file_changed_or_missing'
    unit.unlink()
    assert m.linux_startup_status(tmp_path, True, 'codex')['startup']['mode'] == 'registration_file_changed_or_missing'
    assert m.linux_startup_status(tmp_path, False, 'codex')['startup']['mode'] == 'not_installed'
    monkeypatch.setattr(m.sys, 'platform', 'darwin')
    assert m.linux_startup_status(tmp_path, True, 'codex') == {}
