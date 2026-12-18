"""Codex Responses launch routing without modifying login or persistent config."""
import json

CONFIG_ENV = "CODEX_HOME"
CONFIG_DIRECTORY = ".codex"
CONFIG_FILE = "config.toml"


def launch_command(executable, extra, env, *, url):
    result = dict(env)
    if env.get("AFU_CODEX_AUTH_MODE") == "chatgpt":
        # Keep the built-in provider identity so existing Codex sessions resume.
        return [executable, "-c", 'model_provider="openai"', "-c",
                "openai_base_url=" + json.dumps(url), *extra], result
    args = [
        executable,
        "-c",
        'model_provider="afu_local"',
        "-c",
        'model_providers.afu_local.name="AFU Local"',
        "-c",
        "model_providers.afu_local.base_url=" + json.dumps(url),
        "-c",
        'model_providers.afu_local.wire_api="responses"',
        "-c",
        'model_providers.afu_local.env_key="OPENAI_API_KEY"',
        "-c",
        "model_providers.afu_local.supports_websockets=false",
    ]
    return [*args, *extra], result
