import pytest
from afu_context.local_cli import require_model
from afu_context.local_worker import create_plugin

@pytest.mark.parametrize('host',['pi','dsh'])
def test_host_auth_requires_no_independent_summary_credentials(host):
    require_model(host,{})

@pytest.mark.parametrize('url',['https://example.com','http://localhost/x','http://127.0.0.1@evil.test/x','http://127.0.0.1/x?target=elsewhere'])
def test_bridge_rejects_nonlocal_or_ambiguous_urls(monkeypatch,url):
    monkeypatch.setenv('AFU_HOST_SUMMARY_URL',url)
    monkeypatch.setenv('AFU_HOST_SUMMARY_TOKEN','fixture')
    with pytest.raises(ValueError,match='invalid host summary bridge'):create_plugin()


@pytest.mark.parametrize('window,ratio,expected',[(200000,None,120000),(999999,None,599999),(1000000,None,500000),(1048576,None,524288),(2000000,None,1000000),(1000000,'0.1',100000)])
def test_host_window_threshold(monkeypatch,tmp_path,window,ratio,expected):
    monkeypatch.setenv('AFU_HOST_SUMMARY_URL','http://127.0.0.1/fixture')
    monkeypatch.setenv('AFU_HOST_SUMMARY_TOKEN','fixture')
    monkeypatch.setenv('AFU_STATE_DIR',str(tmp_path))
    monkeypatch.setenv('AFU_CONTEXT_WINDOW',str(window))
    monkeypatch.delenv('AFU_TRIGGER_RATIO',raising=False)
    if ratio: monkeypatch.setenv('AFU_TRIGGER_RATIO',ratio)
    import afu_context.local_worker as worker
    monkeypatch.setattr(worker,'build_default_plugin',lambda **kwargs:kwargs)
    assert worker.create_plugin()['trigger_tokens']==expected
