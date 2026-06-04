"""Tool handlers for VeriAgent Hermes plugin.

Each handler sends a JSON-RPC request to the persistent hermes-bridge.js
subprocess and returns the parsed result as a formatted string.

Protocol:
  stdout line: {"id": N, "result": {...}}                 (response)
  stdout line: {"type":"progress","message":"..."}        (install progress)
"""

import json
import select as select_mod
import subprocess
import threading
import os
import time


class HermesBridge:
    """Persistent bridge subprocess manager.

    Spawns a single long-running `node hermes-bridge.js` process,
    communicates via stdin/stdout using JSON lines protocol.
    """

    def __init__(self, bridge_path, env_config, logger):
        self.bridge_path = bridge_path
        self.env_config = env_config
        self.logger = logger
        self._process = None
        self._lock = threading.Lock()
        self._request_id = 0

    def _ensure_process(self):
        """Start the bridge subprocess if not already running."""
        if self._process is not None and self._process.poll() is None:
            return

        cmd = ["node", self.bridge_path]
        env = os.environ.copy()
        env.update(self.env_config)

        self._process = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )

        # Drain stderr to logger in background
        def drain_stderr():
            if not self._process or not self._process.stderr:
                return
            try:
                for line in iter(self._process.stderr.readline, ''):
                    line = line.strip()
                    if line:
                        try:
                            self.logger.log(f"[veriagent] {line}")
                        except Exception:
                            pass
            except Exception:
                pass

        t = threading.Thread(target=drain_stderr, daemon=True)
        t.start()

    def _read_response(self):
        """Read stdout lines until a response line ({"id": N, ...}) is found.

        Progress lines ({"type":"progress"}) are logged and skipped.
        """
        while True:
            line = self._process.stdout.readline()
            if not line:
                raise RuntimeError("Bridge 进程意外退出")
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
                # Response line
                if "id" in msg:
                    return msg
                # Progress line — log and skip
                if msg.get("type") == "progress":
                    try:
                        self.logger.log(f"[veriagent] {msg.get('message', '')}")
                    except Exception:
                        pass
                    continue
                # Other JSON — skip
                continue
            except json.JSONDecodeError:
                # Non-JSON line — skip
                continue

    def call(self, method, params=None, timeout=300):
        """Send a JSON-RPC request and return the result.

        Simple readline-based approach — progress lines are logged and skipped.
        This is fast for operations that return immediately (status, sign, etc).
        """
        with self._lock:
            self._ensure_process()
            self._request_id += 1
            request_id = self._request_id

            request = json.dumps({
                "id": request_id,
                "method": method,
                "params": params or {},
            }) + "\n"

            self._process.stdin.write(request)
            self._process.stdin.flush()

            response = self._read_response()

        if "error" in response:
            raise RuntimeError(response["error"])

        return response.get("result", {})

    def call_with_progress(self, method, params=None, timeout=300, progress_callback=None):
        """Call a method and report progress via callback.

        Uses select() to poll stdout so progress lines can be flushed
        to the callback before the final response arrives.
        """
        with self._lock:
            self._ensure_process()
            self._request_id += 1
            request_id = self._request_id

            request = json.dumps({
                "id": request_id,
                "method": method,
                "params": params or {},
            }) + "\n"

            self._process.stdin.write(request)
            self._process.stdin.flush()

            deadline = timeout

            while deadline > 0:
                # Flush stderr progress
                if self._process.stderr:
                    try:
                        # Non-blocking stderr check
                        old_timeout = None
                        import fcntl
                        fd = self._process.stderr.fileno()
                        flags = fcntl.fcntl(fd, fcntl.F_GETFL)
                        fcntl.fcntl(fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)
                        try:
                            while True:
                                data = self._process.stderr.read(4096)
                                if not data:
                                    break
                                for line in data.split('\n'):
                                    line = line.strip()
                                    if line:
                                        try:
                                            self.logger.log(f"[veriagent] {line}")
                                        except Exception:
                                            pass
                        except (IOError, BlockingIOError):
                            pass
                        finally:
                            fcntl.fcntl(fd, fcntl.F_SETFL, flags)
                    except Exception:
                        pass

                # Check stdout with select
                try:
                    fds = select_mod.select([self._process.stdout], [], [], 1.0)
                    if fds[0]:
                        line = self._process.stdout.readline()
                        if line:
                            line = line.strip()
                            if not line:
                                deadline -= 1
                                continue
                            try:
                                msg = json.loads(line)
                                if "id" in msg:
                                    # This is the response
                                    if "error" in msg:
                                        raise RuntimeError(msg["error"])
                                    return msg.get("result", {})
                                if msg.get("type") == "progress":
                                    message = msg.get("message", "")
                                    try:
                                        self.logger.log(f"[veriagent] {message}")
                                    except Exception:
                                        pass
                                    if progress_callback:
                                        progress_callback([message])
                            except json.JSONDecodeError:
                                pass
                            deadline -= 1
                            continue
                except (ValueError, OSError):
                    # select not available (Windows) — fallback
                    time.sleep(1)
                    deadline -= 1

                # Check if process died
                if self._process.poll() is not None:
                    # Drain remaining stdout
                    remaining = self._process.stdout.read()
                    if remaining:
                        for line in remaining.strip().split('\n'):
                            try:
                                msg = json.loads(line.strip())
                                if "id" in msg:
                                    if "error" in msg:
                                        raise RuntimeError(msg["error"])
                                    return msg.get("result", {})
                            except json.JSONDecodeError:
                                pass
                    break

                deadline -= 1

            raise RuntimeError("Bridge 进程意外退出或响应超时")

    def stop(self):
        """Terminate the bridge subprocess."""
        if self._process and self._process.poll() is None:
            try:
                self._process.stdin.close()
                self._process.terminate()
                self._process.wait(timeout=5)
            except Exception:
                try:
                    self._process.kill()
                except Exception:
                    pass


# Module-level singleton
_bridge = None


def get_bridge(ctx, bridge_path, env_config):
    """Get or create the bridge singleton."""
    global _bridge
    if _bridge is None:
        logger = ctx.log if hasattr(ctx, "log") else None
        if logger is None:
            class SimpleLogger:
                def log(self, msg):
                    pass
                def warn(self, msg):
                    pass
                def error(self, msg):
                    pass
            logger = SimpleLogger()
        _bridge = HermesBridge(bridge_path, env_config, logger)
    return _bridge


def _flush_progress(ctx, lines):
    """Flush progress lines via ctx.log."""
    for line in lines:
        try:
            ctx.log.log(f"[veriagent] {line}")
        except Exception:
            pass


def _format_install_logs(logs):
    """Format install logs for the final tool response."""
    if not isinstance(logs, list) or not logs:
        return ""

    seen = set()
    useful = []
    for item in logs:
        line = str(item).strip()
        if not line or line in seen:
            continue
        seen.add(line)
        if line.startswith("progress "):
            continue
        useful.append(line)

    if not useful:
        return ""

    return "\n\n安装过程日志：\n\n" + "\n".join(f"- {line}" for line in useful[-40:])


def _format_install_result(result):
    """Format install state with an explicit continuation hint for the agent."""
    body = json.dumps(result, ensure_ascii=False, indent=2)
    if not isinstance(result, dict):
        return body

    if result.get("shouldContinue") and result.get("nextTool"):
        hint = (
            f"下一步：继续调用 `{result.get('nextTool')}`，"
            f"建议等待 {result.get('nextPollAfterMs', 3000)}ms。"
        )
        instruction = str(result.get("agentInstruction") or "").strip()
        if instruction:
            hint = f"{hint}\n{instruction}"
        return f"{hint}\n\n{body}"

    if result.get("terminal"):
        return f"安装流程已结束。\n\n{body}"

    return body


def handle_install(params, ctx, bridge_path, env_config):
    """Trigger VeriAgent installation flow."""
    bridge = get_bridge(ctx, bridge_path, env_config)
    # 对话入口：未开始时返回授权链接；已授权或进行中时自动持续推进。
    result = bridge.call("init", params, timeout=60)
    return _format_install_result(result)


def handle_init_continue(params, ctx, bridge_path, env_config):
    """Continue VeriAgent install flow."""
    bridge = get_bridge(ctx, bridge_path, env_config)
    result = bridge.call("init_continue", params, timeout=60)
    return _format_install_result(result)


def handle_status(params, ctx, bridge_path, env_config):
    """Query VeriAgent local status."""
    bridge = get_bridge(ctx, bridge_path, env_config)
    result = bridge.call("status", params)
    return f"当前状态。\n\n{json.dumps(result, ensure_ascii=False, indent=2)}"


def handle_list_agents(params, ctx, bridge_path, env_config):
    """List local agents."""
    bridge = get_bridge(ctx, bridge_path, env_config)
    result = bridge.call("list_agents", params)
    if not result or (isinstance(result, list) and len(result) == 0):
        return "当前没有找到本地智能体材料。"
    return f"已找到 {len(result)} 个本地智能体。\n\n{json.dumps(result, ensure_ascii=False, indent=2)}"


def handle_sign(params, ctx, bridge_path, env_config):
    """Sign text or file with a local VeriAgent certificate."""
    agent_id = params.get("agentId", "").strip()
    if not agent_id:
        return "错误：缺少 agentId 参数。"

    text = params.get("text", "").strip()
    file_path = params.get("filePath", "").strip()

    if not text and not file_path:
        return "错误：请提供 text 或 filePath 参数。"

    bridge = get_bridge(ctx, bridge_path, env_config)
    result = bridge.call("sign", params)
    return f"签名完成。\n\n{json.dumps(result, ensure_ascii=False, indent=2)}\n\n可使用返回结果中的 signature 进行验签。"


def handle_verify(params, ctx, bridge_path, env_config):
    """Verify text or file signature with a local VeriAgent certificate."""
    agent_id = params.get("agentId", "").strip()
    signature = params.get("signature", "").strip()

    if not agent_id:
        return "错误：缺少 agentId 参数。"
    if not signature:
        return "错误：缺少 signature 参数。"

    text = params.get("text", "").strip()
    file_path = params.get("filePath", "").strip()

    if not text and not file_path:
        return "错误：请提供 text 或 filePath 参数。"

    bridge = get_bridge(ctx, bridge_path, env_config)
    result = bridge.call("verify", params)
    return f"验签完成。\n\n{json.dumps(result, ensure_ascii=False, indent=2)}"
