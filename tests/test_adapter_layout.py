"""Compatibility checks for the host/protocol layer reorganization."""
import importlib
import pytest
from afu_context.local_cli import launch_command

@pytest.mark.parametrize('old,new', [
    ('cc','claude.adapter'), ('cc_boundary','claude.boundary'),
    ('cc_budget','claude.budget'), ('cc_usage','claude.usage'),
    ('pi','pi.adapter'), ('dsh','dsh.adapter'),
    ('common','shared.common'), ('conformance','shared.conformance'),
    ('anthropic_compressor','providers.anthropic_compressor'),
    ('openai_compressor','providers.openai_compressor'),
    ('model_compressor','providers.model_compressor'), ('tls','providers.tls'),
])
def test_legacy_module_is_same_object(old,new):
    assert importlib.import_module('afu_context_compact_adapters.'+old) is importlib.import_module('afu_protocol_adapters.'+new)

def test_legacy_public_exports():
    old=importlib.import_module('afu_context_compact_adapters')
    new=importlib.import_module('afu_protocol_adapters')
    assert old.__all__==new.__all__
    for name in old.__all__:
        assert getattr(old,name) is getattr(new,name)

@pytest.mark.parametrize('host', ['claude','codex'])
def test_host_entry_does_not_mutate_environment(host):
    env={'SENTINEL':'preserved'}
    args, forwarded=launch_command(host,host,['--help'],env,url='http://127.0.0.1:1234')
    assert env=={'SENTINEL':'preserved'}
    assert forwarded['SENTINEL']=='preserved'
    assert args[0]==host and args[-1]=='--help'
    if host=='claude': assert forwarded['ANTHROPIC_BASE_URL']=='http://127.0.0.1:1234'
    else: assert 'model_providers.afu_local.wire_api="responses"' in args

@pytest.mark.parametrize('host,protocol', [('claude','messages'),('codex','responses')])
def test_history_entry_preserves_current_turn(host,protocol):
    from afu_context.local_proxy import safe_prefix
    history=[{'role':'user','content':'old'}, {'role':'assistant','content':'reply'}, {'role':'user','content':'current'}]
    adapter=importlib.import_module('afu_protocol_adapters.'+host+'.history')
    assert adapter.safe_prefix(history)==history[:2]==safe_prefix(history,protocol)
