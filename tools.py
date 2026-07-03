"""Tool handlers for VeriAgent Hermes plugin.

Each handler sends a JSON-RPC request to the persistent hermes-bridge.js
subprocess and returns the parsed result as a formatted string.

Protocol:
  stdout line: {"id": N, "result": {...}}                 (response)
  stdout line: {"type":"progress","message":"..."}        (install progress)
"""

import json
import hashlib
import select as select_mod
import subprocess
import threading
import os
import time

DEFAULT_SIGN_EVENT_TYPE = "business_event"
DEFAULT_SIGN_ACTION = "manual_sign"


def _format_log_message(message):
    """Normalize bridge log text before forwarding to Hermes."""
    text = str(message or "").strip()
    if text.startswith("[veriagent]"):
        text = text[len("[veriagent]"):].strip()
    return text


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
                            self.logger.log(_format_log_message(line))
                        except Exception:
                            pass
            except Exception:
                pass

        t = threading.Thread(target=drain_stderr, daemon=True)
        t.start()

    def _read_response(self, request_id, timeout=300):
        """Read stdout lines until a response line ({"id": N, ...}) is found.

        Progress lines ({"type":"progress"}) are logged and skipped.
        """
        deadline = time.monotonic() + max(1, float(timeout or 300))
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("Bridge 响应超时")
            try:
                fds = select_mod.select([self._process.stdout], [], [], remaining)
                if not fds[0]:
                    raise RuntimeError("Bridge 响应超时")
            except (ValueError, OSError):
                pass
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
                    if msg.get("id") == request_id:
                        return msg
                    try:
                        self.logger.log(
                            _format_log_message(
                                f"忽略迟到的 bridge 响应: expected={request_id} actual={msg.get('id')}"
                            )
                        )
                    except Exception:
                        pass
                    continue
                # Progress line — log and skip
                if msg.get("type") == "progress":
                    try:
                        self.logger.log(_format_log_message(msg.get('message', '')))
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

            response = self._read_response(request_id, timeout=timeout)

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
                                            self.logger.log(_format_log_message(line))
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
                                    if msg.get("id") != request_id:
                                        try:
                                            self.logger.log(
                                                _format_log_message(
                                                    f"忽略迟到的 bridge 响应: expected={request_id} actual={msg.get('id')}"
                                                )
                                            )
                                        except Exception:
                                            pass
                                        continue
                                    # This is the response
                                    if "error" in msg:
                                        raise RuntimeError(msg["error"])
                                    return msg.get("result", {})
                                if msg.get("type") == "progress":
                                    message = msg.get("message", "")
                                    try:
                                        self.logger.log(_format_log_message(message))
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
                                    if msg.get("id") != request_id:
                                        try:
                                            self.logger.log(
                                                _format_log_message(
                                                    f"忽略迟到的 bridge 响应: expected={request_id} actual={msg.get('id')}"
                                                )
                                            )
                                        except Exception:
                                            pass
                                        continue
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
            ctx.log.log(_format_log_message(line))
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


def _sha256_bytes(content):
    """Return a SHA256 hex digest for bytes content."""
    return hashlib.sha256(content).hexdigest()


def _build_payload_from_file(file_path):
    """Build a standard payload from file metadata and content hash."""
    resolved_path = os.path.abspath(str(file_path or "").strip())
    if not resolved_path:
        return None, "错误：缺少 filePath 参数，无法自动生成 payload。"
    if not os.path.isfile(resolved_path):
        return None, f"错误：filePath 不存在或不是文件：{resolved_path}"

    with open(resolved_path, "rb") as file_obj:
        content = file_obj.read()

    return {
        "file": {
            "path": resolved_path,
            "name": os.path.basename(resolved_path),
            "sizeBytes": len(content),
            "sha256": _sha256_bytes(content),
        }
    }, None


def _build_payload_from_text(text):
    """Build a standard payload from inline text length and content hash."""
    content = str(text).encode("utf-8")
    return {
        "text": {
            "encoding": "utf-8",
            "sizeBytes": len(content),
            "sha256": _sha256_bytes(content),
        }
    }


def _normalize_sign_params(params):
    """Fill payload from filePath/text when the caller omitted payload."""
    normalized = dict(params or {})
    normalized["eventType"] = str(
        normalized.get("eventType") or DEFAULT_SIGN_EVENT_TYPE
    ).strip() or DEFAULT_SIGN_EVENT_TYPE
    normalized["action"] = str(
        normalized.get("action") or DEFAULT_SIGN_ACTION
    ).strip() or DEFAULT_SIGN_ACTION
    payload = normalized.get("payload")

    if isinstance(payload, dict) and payload:
        return normalized, None
    if payload is not None and payload != {}:
        return None, "错误：payload 必须是结构化 JSON 对象。"

    text = normalized.get("text")
    file_path = normalized.get("filePath")
    has_text = isinstance(text, str) and text != ""
    has_file_path = isinstance(file_path, str) and file_path.strip() != ""

    if has_text and has_file_path:
        return None, "错误：text 和 filePath 只能二选一，无法自动生成唯一 payload。"
    if has_file_path:
        payload, error = _build_payload_from_file(file_path)
        if error:
            return None, error
        normalized["payload"] = payload
        context = normalized.get("context") if isinstance(normalized.get("context"), dict) else {}
        normalized["context"] = {**context, "target": context.get("target") or "file-signature"}
        return normalized, None
    if has_text:
        normalized["payload"] = _build_payload_from_text(text)
        context = normalized.get("context") if isinstance(normalized.get("context"), dict) else {}
        normalized["context"] = {**context, "target": context.get("target") or "text-signature"}
        return normalized, None

    return None, "错误：payload 不能为空；未传 payload 时请提供 text 或 filePath 以自动生成 payload。"


def _find_signed_file_path(params, result):
    """Find the source file path for a file signed object."""
    file_path = params.get("filePath")
    if isinstance(file_path, str) and file_path.strip():
        return os.path.abspath(file_path.strip())

    signed_object = result.get("signedObject") if isinstance(result, dict) else None
    payload = signed_object.get("payload") if isinstance(signed_object, dict) else None
    file_payload = payload.get("file") if isinstance(payload, dict) else None
    payload_path = file_payload.get("path") if isinstance(file_payload, dict) else None
    if isinstance(payload_path, str) and payload_path.strip():
        return os.path.abspath(payload_path.strip())

    return None


def _write_signed_object_file(result, params, env_config):
    """Persist a file signed object next to the source file."""
    signed_object = result.get("signedObject") if isinstance(result, dict) else None
    if not isinstance(signed_object, dict):
        return None

    source_file_path = _find_signed_file_path(params, result)
    if not source_file_path:
        return None

    output_path = f"{source_file_path}.signed.json"
    wrapper = {
        "requestId": result.get("requestId"),
        "apiBaseUrl": env_config.get("VERIAGENT_API_BASE_URL"),
        "signInterfaceUrl": (
            "local VeriAgent certificate signing via Hermes veriagent_sign tool; "
            "no remote HTTP endpoint was called for signing"
        ),
        "signedObject": signed_object,
    }

    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    with os.fdopen(os.open(output_path, flags, 0o600), "w", encoding="utf-8") as file_obj:
        json.dump(wrapper, file_obj, ensure_ascii=False, indent=2)
        file_obj.write("\n")

    return output_path


def _load_json_file(file_path):
    """Load a JSON file from disk."""
    with open(file_path, "r", encoding="utf-8") as file_obj:
        return json.load(file_obj)


def _resolve_signed_object_file(params):
    """Resolve the signed object wrapper file from explicit path or source file path."""
    signed_object_file = params.get("signedObjectFile")
    if isinstance(signed_object_file, str) and signed_object_file.strip():
        return os.path.abspath(signed_object_file.strip()), None

    file_path = params.get("filePath")
    if isinstance(file_path, str) and file_path.strip():
        return f"{os.path.abspath(file_path.strip())}.signed.json", None

    return None, "错误：缺少 signedObject 参数；也未提供 signedObjectFile 或 filePath 以自动读取签名文件。"


def _normalize_verify_params(params):
    """Fill signedObject from a .signed.json wrapper when omitted."""
    normalized = dict(params or {})
    signed_object = normalized.get("signedObject")

    if isinstance(signed_object, dict) and signed_object:
        return normalized, None
    if signed_object is not None and signed_object != {}:
        return None, "错误：signedObject 必须是结构化 JSON 对象。"

    signed_object_file, error = _resolve_signed_object_file(normalized)
    if error:
        return None, error
    if not os.path.isfile(signed_object_file):
        return None, f"错误：签名文件不存在：{signed_object_file}"

    try:
        wrapper = _load_json_file(signed_object_file)
    except Exception as exc:
        return None, f"错误：读取签名文件失败：{exc}"

    loaded_signed_object = wrapper.get("signedObject") if isinstance(wrapper, dict) else None
    if not isinstance(loaded_signed_object, dict) or not loaded_signed_object:
        return None, f"错误：签名文件缺少内层 signedObject：{signed_object_file}"

    normalized["signedObject"] = loaded_signed_object
    normalized["signedObjectFile"] = signed_object_file
    return normalized, None


def handle_sign(params, ctx, bridge_path, env_config):
    """Create a VeriAgent standard signed object."""
    normalized_params, error = _normalize_sign_params(params)
    if error:
        return error

    bridge = get_bridge(ctx, bridge_path, env_config)
    result = bridge.call("sign", normalized_params)
    signed_file_path = _write_signed_object_file(result, normalized_params, env_config)
    if signed_file_path:
        result = {**result, "signedObjectFile": signed_file_path}
        suffix = f"签名文件已保存：{signed_file_path}\n\n可将 signedObject 传给 veriagent_verify 验签。"
    else:
        suffix = "可将 signedObject 传给 veriagent_verify 验签。"
    return f"标准签名对象已生成。\n\n{json.dumps(result, ensure_ascii=False, indent=2)}\n\n{suffix}"


def handle_verify(params, ctx, bridge_path, env_config):
    """Verify a VeriAgent standard signed object."""
    normalized_params, error = _normalize_verify_params(params)
    if error:
        return error

    signed_object = normalized_params.get("signedObject")

    # 本地先拦截空对象或 wrapper 误传，避免把明显无效的验签请求继续打到后端。
    required_fields = [
        "schemaVersion",
        "eventType",
        "action",
        "payload",
        "payloadHash",
        "signedAt",
        "certificateSerialNo",
        "signatureAlgorithm",
        "signature",
    ]
    missing_fields = []
    for field in required_fields:
        value = signed_object.get(field)
        if value is None or value == "":
            missing_fields.append(field)

    if missing_fields:
        return (
            "错误：signedObject 缺少标准签名对象必填字段："
            f"{', '.join(missing_fields)}。"
            "请传入 .signed.json 文件中的内层 signedObject，不要传空对象或外层 wrapper。"
        )

    bridge = get_bridge(ctx, bridge_path, env_config)
    result = bridge.call("verify", normalized_params)
    return f"验签完成。\n\n{json.dumps(result, ensure_ascii=False, indent=2)}"
