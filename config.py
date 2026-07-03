"""Configuration resolution for VeriAgent Hermes plugin.

Priority order: plugin.yaml config > environment variables > defaults.
"""

import os
import shutil
import socket
from pathlib import Path


DEFAULT_PLUGIN_HOME = os.path.join(Path.home(), ".hermes", "veriagent")
DEFAULT_API_BASE_URL = "https://api.veriagent.ai"
DEFAULT_CLIENT_ID = "hermes_veriagent_prod"
DEFAULT_SCOPE = "agent.onboarding agent.certificate.read agent.certificate.write"
DEFAULT_INSTALL_PROFILE = "prod"


def resolve_config(ctx):
    """Resolve runtime configuration from ctx.config, env vars, and defaults.

    Returns a dict suitable for building subprocess environment.
    """
    plugin_config = {}
    try:
        plugin_config = ctx.config or {}
    except Exception:
        pass

    def get_value(key, env_var, default):
        """Get value with priority: plugin_config > env > default."""
        plugin_val = plugin_config.get(key)
        if plugin_val:
            return str(plugin_val).strip()
        env_val = os.environ.get(env_var, "").strip()
        if env_val:
            return env_val
        return default

    return {
        "VERIAGENT_PLUGIN_HOME": get_value(
            "plugin_home", "VERIAGENT_PLUGIN_HOME", DEFAULT_PLUGIN_HOME
        ),
        "VERIAGENT_API_BASE_URL": get_value(
            "api_base_url", "VERIAGENT_API_BASE_URL", DEFAULT_API_BASE_URL
        ),
        "VERIAGENT_CLIENT_ID": get_value(
            "client_id", "VERIAGENT_CLIENT_ID", DEFAULT_CLIENT_ID
        ),
        "VERIAGENT_INSTANCE_NAME": get_value(
            "instance_name", "VERIAGENT_INSTANCE_NAME", socket.gethostname()
        ),
        "VERIAGENT_SCOPE": get_value("scope", "VERIAGENT_SCOPE", DEFAULT_SCOPE),
        "VERIAGENT_INSTALL_PROFILE": get_value(
            "install_profile", "VERIAGENT_INSTALL_PROFILE", DEFAULT_INSTALL_PROFILE
        ),
        "VERIAGENT_TERMINAL_TYPE": "HERMES_PLUGIN",
    }


def resolve_bridge_path(ctx):
    """Resolve the path to the hermes-bridge.js script.

    Search order:
    1. Env var VERIAGENT_BRIDGE_PATH
    2. Same directory as __init__.py (scripts/hermes-bridge.js)
    3. Relative to plugin_home (dev mode: ../../plugins/veriagent-hermes/scripts/hermes-bridge.js)

    Returns the resolved path or raises FileNotFoundError.
    """
    env_path = os.environ.get("VERIAGENT_BRIDGE_PATH", "").strip()
    if env_path:
        return env_path

    # Try relative to this file
    candidate = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "scripts", "hermes-bridge.js")
    )
    if os.path.isfile(candidate):
        return candidate

    # Try relative to ctx.plugin_home
    try:
        plugin_home = ctx.plugin_home
    except Exception:
        plugin_home = None

    if plugin_home:
        candidate = os.path.abspath(
            os.path.join(
                plugin_home,
                "..", "..", "plugins", "veriagent-hermes", "scripts", "hermes-bridge.js"
            )
        )
        if os.path.isfile(candidate):
            return candidate

    raise FileNotFoundError(
        "找不到 hermes-bridge.js。\n"
        "请设置环境变量 VERIAGENT_BRIDGE_PATH 指向 hermes-bridge.js 的绝对路径，\n"
        "或确认插件目录结构完整（scripts/hermes-bridge.js）。"
    )
