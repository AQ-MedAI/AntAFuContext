"""Claude Code launch routing; persistent native install remains in native_install."""
CONFIG_ENV = "CLAUDE_CONFIG_DIR"
CONFIG_DIRECTORY = ".claude"
CONFIG_FILE = "settings.json"


def launch_command(executable, extra, env, *, url):
    result = dict(env)
    result["ANTHROPIC_BASE_URL"] = url
    return [executable, *extra], result
