import json
import os
import subprocess
from pathlib import Path

import pytest
from afu_context.host_command import host_command


@pytest.mark.skipif(os.name != 'nt', reason='Windows npm shim')
def test_real_node_entry_preserves_long_arguments_and_shell_characters(tmp_path):
    modules=tmp_path/'中文 空格'/'node_modules'
    shim=modules/'.bin/dsh.cmd';shim.parent.mkdir(parents=True)
    shim.write_text('@echo off\nexit /b 99\n')
    package=modules/'@deepseek-ai/dsh';package.mkdir(parents=True)
    (package/'package.json').write_text(json.dumps({'name':'@deepseek-ai/dsh','bin':{'dsh':'cli.js'}}))
    (package/'cli.js').write_text('console.log(JSON.stringify(process.argv.slice(2)))')
    text='x'*12000+' %PATH% & | > 中文'
    result=subprocess.run([*host_command(shim,'dsh'),text],capture_output=True,encoding='utf-8',check=True)
    assert json.loads(result.stdout)==[text]
    (package/'package.json').write_text(json.dumps({'name':'@deepseek-ai/dsh','bin':{'dsh':'../../escape.js'}}))
    with pytest.raises(ValueError,match='Invalid npm host entry'):
        host_command(shim,'dsh')


def test_codex_subscription_does_not_read_or_copy_login():
    from afu_context.local_cli import launch_command, require_model
    env={'AFU_CODEX_AUTH_MODE':'chatgpt'}
    require_model('codex',env)
    args,updated=launch_command('codex','codex',['exec','hello'],env,url='http://127.0.0.1:1/cap')
    assert 'model_provider="openai"' in args
    assert any(arg.startswith('openai_base_url=') for arg in args)
    assert not any('env_key' in arg for arg in args)
    assert updated==env


@pytest.mark.parametrize("platform", ["posix", "darwin", "linux"])
def test_non_windows_host_command_is_unchanged(platform):
    assert host_command("/opt/pi.cmd", "pi", platform=platform) == ["/opt/pi.cmd"]


def test_api_key_codex_provider_unchanged():
    from afu_host_integrations.codex import launch_command
    args, env = launch_command("codex", ["exec", "hello"], {"OPENAI_API_KEY":"fixture"}, url="http://127.0.0.1:1")
    assert 'model_provider="afu_local"' in args
    assert 'model_providers.afu_local.env_key="OPENAI_API_KEY"' in args
