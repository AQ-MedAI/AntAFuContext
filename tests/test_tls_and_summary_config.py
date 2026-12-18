import ssl
import pytest
from afu_protocol_adapters.providers.tls import client_ssl_context
from afu_protocol_adapters.providers.anthropic_compressor import anthropic_compressor_from_env


def test_system_trust_keeps_verification(monkeypatch):
    monkeypatch.delenv('SSL_CERT_FILE', raising=False)
    monkeypatch.delenv('SSL_CERT_DIR', raising=False)
    context=client_ssl_context()
    assert context.verify_mode==ssl.CERT_REQUIRED
    assert context.check_hostname


def test_invalid_explicit_ca_fails_closed(monkeypatch,tmp_path):
    monkeypatch.setenv('SSL_CERT_FILE',str(tmp_path/'missing.pem'))
    # ssl's default environment path may silently fall back; explicitly supplied
    # paths must be validated by the factory rather than disabling verification.
    with pytest.raises(FileNotFoundError):
        client_ssl_context()


@pytest.mark.parametrize('base',['https://api.anthropic.com','https://example.invalid'])
def test_anthropic_summary_default_cap_and_override(base):
    env={'ANTHROPIC_API_KEY':'fake','ANTHROPIC_MODEL':'test','ANTHROPIC_BASE_URL':base}
    assert anthropic_compressor_from_env(env).max_tokens==4096
    env['AFU_CONTEXT_COMPRESSION_MAX_OUTPUT_TOKENS']='2048'
    assert anthropic_compressor_from_env(env).max_tokens==2048
    env['AFU_CONTEXT_COMPRESSION_MAX_OUTPUT_TOKENS']='0'
    with pytest.raises(ValueError):anthropic_compressor_from_env(env)
