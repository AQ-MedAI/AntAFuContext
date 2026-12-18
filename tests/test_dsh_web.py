import json
from pathlib import Path
from afu_context.dsh_web import compatibility_profile, profile_name


def test_compat_profile_is_private_and_preserves_original(tmp_path):
    original = tmp_path / 'profiles/web'
    original.mkdir(parents=True)
    manifest = original / 'package.json'
    source = '{"dsh":{"profile":{"patchReload":"live","bundles":["web"]}}}'
    manifest.write_text(source)
    (original/'cordis.patch.yml').write_text('[]')
    (original/'node_modules').mkdir()
    args = ['--profile=web', '--patch', '/original.yml', '--no-open']
    with compatibility_profile(original, args) as result:
        copied = original.parent / result[1]
        assert result[2:] == ['--patch', '/original.yml', '--no-open']
        assert json.loads((copied/'package.json').read_text())['dsh']['profile']['patchReload'] == 'startup'
        assert manifest.read_text() == source
        assert (copied/'node_modules').resolve() == original/'node_modules'
    assert not copied.exists()
    assert manifest.read_text() == source
    assert profile_name(['--profile','custom']) == 'custom'


def test_manifest_symlink_is_not_overwritten_and_exception_cleans(tmp_path):
    import pytest
    original=tmp_path/'web';original.mkdir()
    target=tmp_path/'source.json';target.write_text('{}')
    (original/'package.json').symlink_to(target)
    with pytest.raises(RuntimeError):
        with compatibility_profile(original,[]) as result:
            copied=original.parent/result[1]
            raise RuntimeError('interrupted')
    assert target.read_text()=='{}'
    assert not copied.exists()
