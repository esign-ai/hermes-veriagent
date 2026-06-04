"""VeriAgent Hermes Agent Plugin.

Registers VeriAgent identity, certificate, and signing tools with Hermes Agent
via a persistent Node.js bridge subprocess that calls @esign-cn/veriagent-core.
"""

import json
import os
import shutil
import subprocess
import sys
import threading

from .config import resolve_config, resolve_bridge_path
from .schemas import (
    INSTALL_SCHEMA,
    INIT_CONTINUE_SCHEMA,
    STATUS_SCHEMA,
    LIST_AGENTS_SCHEMA,
    SIGN_SCHEMA,
    VERIFY_SCHEMA,
)
from .tools import (
    handle_install,
    handle_init_continue,
    handle_status,
    handle_list_agents,
    handle_sign,
    handle_verify,
    get_bridge,
)


def _log(ctx, message):
    """Safely log a message via ctx.log."""
    try:
        ctx.log.log(str(message))
    except Exception:
        pass


def _error(ctx, message):
    """Safely log an error via ctx.log."""
    try:
        ctx.log.error(str(message))
    except Exception:
        pass


def _bootstrap(ctx):
    """Auto-install npm dependencies if needed.

    Returns True on success, False on failure.
    """
    plugin_dir = os.path.dirname(__file__)
    core_path = os.path.join(
        plugin_dir, "node_modules", "@esign-cn", "veriagent-core"
    )

    # Already installed
    if os.path.isdir(core_path):
        return True

    # Find node
    node = shutil.which("node")
    if not node:
        _error(ctx, "VeriAgent 插件需要 Node.js >= 18，请先安装 Node.js")
        return False

    # Find npm
    npm = shutil.which("npm")
    if not npm:
        _error(ctx, "VeriAgent 插件需要 npm，请确认 Node.js 安装完整")
        return False

    _log(ctx, "VeriAgent 正在安装依赖...")

    try:
        result = subprocess.run(
            [npm, "install", "--production", "--no-audit", "--no-fund"],
            cwd=plugin_dir,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if result.returncode != 0:
            _error(ctx, f"VeriAgent 依赖安装失败: {result.stderr.strip()}")
            return False
        _log(ctx, "VeriAgent 依赖安装完成")
        return True
    except subprocess.TimeoutExpired:
        _error(ctx, "VeriAgent 依赖安装超时（120s）")
        return False
    except Exception as e:
        _error(ctx, f"VeriAgent 依赖安装异常: {e}")
        return False


def _setup_cli(parser):
    """Configure `hermes veriagent ...` subcommands."""
    subparsers = parser.add_subparsers(dest="veriagent_command", required=True)

    init = subparsers.add_parser(
        "init",
        help="初始化 VeriAgent 身份和证书",
        description="初始化 VeriAgent 浏览器授权与证书流程，并在终端实时输出进度。",
    )
    subparsers.add_parser("status", help="查看当前 VeriAgent 本地安装状态")
    subparsers.add_parser("list-agents", help="列出本地已保存的 VeriAgent 智能体材料")


def _print_bridge_message(message):
    """Print one bridge message in CLI mode."""
    msg_type = message.get("type")
    if msg_type == "progress":
        text = str(message.get("message", "")).strip()
        if text:
            print(text, flush=True)
        return None

    if "id" not in message:
        return None

    if "error" in message:
        raise RuntimeError(str(message["error"]))

    return message.get("result", {})


def _run_bridge_cli(bridge_path, env_config, method, params=None):
    """Run one bridge command and stream progress to the terminal."""
    node = shutil.which("node")
    if not node:
        raise RuntimeError("VeriAgent 插件需要 Node.js >= 18，请先安装 Node.js")

    env = os.environ.copy()
    env.update(env_config)
    process = subprocess.Popen(
        [node, bridge_path],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )

    def drain_stderr():
        if not process.stderr:
            return
        for raw in iter(process.stderr.readline, ""):
            line = raw.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
                text = msg.get("message", line) if isinstance(msg, dict) else line
            except json.JSONDecodeError:
                text = line
            print(str(text), file=sys.stderr, flush=True)

    stderr_thread = threading.Thread(target=drain_stderr, daemon=True)
    stderr_thread.start()

    request = json.dumps({
        "id": 1,
        "method": method,
        "params": params or {},
    }, ensure_ascii=False) + "\n"

    try:
        process.stdin.write(request)
        process.stdin.flush()

        while True:
            line = process.stdout.readline()
            if not line:
                if process.poll() is not None:
                    raise RuntimeError("Bridge 进程意外退出")
                continue

            line = line.strip()
            if not line:
                continue

            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                print(line, flush=True)
                continue

            result = _print_bridge_message(message)
            if result is not None:
                return result
    finally:
        if process.poll() is None:
            try:
                process.terminate()
                process.wait(timeout=5)
            except Exception:
                try:
                    process.kill()
                except Exception:
                    pass


def _make_cli_handler(ctx, config):
    """Build the `hermes veriagent` CLI command handler."""
    def handler(args):
        if not _bootstrap(ctx):
            print("VeriAgent 依赖检查或安装失败，请查看 Hermes 日志。", file=sys.stderr)
            raise SystemExit(1)

        try:
            bridge_path = resolve_bridge_path(ctx)
        except FileNotFoundError as e:
            print(str(e), file=sys.stderr)
            raise SystemExit(1)

        command = args.veriagent_command
        method = command.replace("-", "_")
        params = {}
        if command == "init":
            method = "install"
            # CLI 强制走长流程模式，保留终端实时进度输出。
            params["mode"] = "cli"
            print("VeriAgent 初始化开始。授权页会自动在浏览器中打开。", flush=True)

        try:
            result = _run_bridge_cli(bridge_path, config, method, params)
        except KeyboardInterrupt:
            print("\n已中断 VeriAgent 命令。", file=sys.stderr)
            raise SystemExit(130)
        except Exception as e:
            print(f"VeriAgent 命令失败: {e}", file=sys.stderr)
            raise SystemExit(1)

        if command == "init" and result.get("status") == "completed":
            result = result.get("result", {})

        print("\n执行结果：")
        print(json.dumps(result, ensure_ascii=False, indent=2))

    return handler


def register(ctx):
    """Register VeriAgent tools with Hermes Agent."""
    config = resolve_config(ctx)

    try:
        ctx.register_cli_command(
            name="veriagent",
            help="VeriAgent 身份授权、证书安装和本地状态管理",
            setup_fn=_setup_cli,
            handler_fn=_make_cli_handler(ctx, config),
            description="VeriAgent 身份授权、证书安装和本地状态管理。",
        )
    except Exception as e:
        _error(ctx, f"VeriAgent CLI 命令注册失败: {e}")

    # Auto-install dependencies
    if not _bootstrap(ctx):
        return

    try:
        bridge_path = resolve_bridge_path(ctx)
    except FileNotFoundError as e:
        _error(ctx, str(e))
        return

    # Initialize the persistent bridge
    try:
        get_bridge(ctx, bridge_path, config)
    except Exception as e:
        _error(ctx, f"hermes-bridge 启动失败: {e}")
        return

    def make_handler(tool_handler):
        """Wrap a tool handler to inject bridge_path and config."""
        def handler(params, **kwargs):
            try:
                return tool_handler(params, ctx, bridge_path, config)
            except Exception as e:
                return json.dumps(
                    {"error": str(e)}, ensure_ascii=False, indent=2
                )
        return handler

    ctx.register_tool(
        name="veriagent_init",
        toolset="default",
        schema=INSTALL_SCHEMA,
        handler=make_handler(handle_install),
        description="开始或继续 VeriAgent 浏览器授权与证书安装流程。",
    )

    ctx.register_tool(
        name="veriagent_init_continue",
        toolset="default",
        schema=INIT_CONTINUE_SCHEMA,
        handler=make_handler(handle_init_continue),
        description="继续推进 VeriAgent 初始化安装流程。",
    )

    ctx.register_tool(
        name="veriagent_status",
        toolset="default",
        schema=STATUS_SCHEMA,
        handler=make_handler(handle_status),
        description="查看当前 VeriAgent 本地安装状态。",
    )

    ctx.register_tool(
        name="veriagent_list_agents",
        toolset="default",
        schema=LIST_AGENTS_SCHEMA,
        handler=make_handler(handle_list_agents),
        description="列出本地已保存的 VeriAgent 智能体材料。",
    )

    ctx.register_tool(
        name="veriagent_sign",
        toolset="default",
        schema=SIGN_SCHEMA,
        handler=make_handler(handle_sign),
        description="使用本地 VeriAgent 智能体证书对文本或文件签名。",
    )

    ctx.register_tool(
        name="veriagent_verify",
        toolset="default",
        schema=VERIFY_SCHEMA,
        handler=make_handler(handle_verify),
        description="使用本地 VeriAgent 智能体证书对文本或文件验签。",
    )
