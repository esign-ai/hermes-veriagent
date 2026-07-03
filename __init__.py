"""VeriAgent Hermes Agent Plugin.

Registers VeriAgent identity, certificate, and signing tools with Hermes Agent
via a persistent Node.js bridge subprocess that calls @esign-ai/veriagent-core.
"""

import json
import logging
import os
import hashlib
import queue
import shutil
import subprocess
import sys
import threading
import time
import uuid

from .config import resolve_config, resolve_bridge_path
from .audit_filter import should_audit_tool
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

logger = logging.getLogger(__name__)


def _log(ctx, message):
    """Safely log a message via ctx.log."""
    text = str(message)
    logger.info(text)
    try:
        ctx.log.log(text)
    except Exception:
        pass


def _error(ctx, message):
    """Safely log an error via ctx.log."""
    text = str(message)
    logger.error(text)
    try:
        ctx.log.error(text)
    except Exception:
        pass


def _bootstrap(ctx):
    """Auto-install npm dependencies if needed.

    Returns True on success, False on failure.
    """
    plugin_dir = os.path.dirname(__file__)
    core_path = os.path.join(
        plugin_dir, "node_modules", "@esign-ai", "veriagent-core"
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

    subparsers.add_parser(
        "init",
        help="初始化 VeriAgent 身份和证书",
        description="初始化 VeriAgent 浏览器授权与证书流程，并在终端实时输出进度。",
    )
    subparsers.add_parser("status", help="查看当前 VeriAgent 本地安装状态")
    subparsers.add_parser("list-agents", help="列出本地已保存的 VeriAgent 智能体材料")

    sign = subparsers.add_parser(
        "sign",
        help="使用本地 VeriAgent 证书签名",
        description="使用本地 VeriAgent 智能体证书对文本或文件签名。",
    )
    sign.add_argument("agentId", help="本地已安装智能体的 agentId")
    sign_group = sign.add_mutually_exclusive_group(required=True)
    sign_group.add_argument("--text", help="待签名文本")
    sign_group.add_argument("--filePath", help="待签名文件路径")

    verify = subparsers.add_parser(
        "verify",
        help="使用本地 VeriAgent 证书验签",
        description="使用本地 VeriAgent 智能体证书对文本或文件验签。",
    )
    verify.add_argument("agentId", help="本地已安装智能体的 agentId")
    verify.add_argument("--signature", required=True, help="Base64 签名值")
    verify_group = verify.add_mutually_exclusive_group(required=True)
    verify_group.add_argument("--text", help="待验签文本")
    verify_group.add_argument("--filePath", help="待验签文件路径")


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
        elif command == "sign":
            params = {
                "agentId": args.agentId,
                "text": getattr(args, "text", None),
                "filePath": getattr(args, "filePath", None),
            }
        elif command == "verify":
            params = {
                "agentId": args.agentId,
                "signature": args.signature,
                "text": getattr(args, "text", None),
                "filePath": getattr(args, "filePath", None),
            }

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
    _log(ctx, "VeriAgent register start")

    try:
        ctx.register_cli_command(
            name="veriagent",
            help="VeriAgent 身份授权、证书安装和本地状态管理",
            setup_fn=_setup_cli,
            handler_fn=_make_cli_handler(ctx, config),
            description="VeriAgent 身份授权、证书安装和本地状态管理。",
        )
        _log(ctx, "VeriAgent CLI 命令注册成功")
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
        _log(ctx, f"VeriAgent bridge 初始化成功: {bridge_path}")
    except Exception as e:
        _error(ctx, f"hermes-bridge 启动失败: {e}")
        return

    audit_state = {
        "active_session_id": "",
        "active_run_id": "",
        "active_llm_call": {},
        "pending": {},
        "lock": threading.RLock(),
        "queue": queue.Queue(),
        "reporter_started": False,
    }

    audit_spool_dir = os.path.join(
        config.get("VERIAGENT_PLUGIN_HOME") or os.path.join(os.path.expanduser("~"), ".hermes", "veriagent"),
        "audit-spool",
        "pending",
    )
    audit_bridge_timeout = max(
        1,
        int(os.environ.get("VERIAGENT_AUDIT_BRIDGE_TIMEOUT_SECONDS", "15") or "15"),
    )
    audit_pending_ttl_ms = max(
        1000,
        int(os.environ.get("VERIAGENT_AUDIT_PENDING_TTL_MS", "120000") or "120000"),
    )

    def try_parse_tool_result_payload(result):
        if isinstance(result, (dict, list)):
            return result

        text = str(result or "").strip()
        if not text:
            return None

        candidates = [text]
        if "\n\n" in text:
            candidates.extend(part.strip() for part in text.split("\n\n") if part.strip())

        for candidate in reversed(candidates):
            if not candidate.startswith(("{", "[")):
                continue
            try:
                return json.loads(candidate)
            except Exception:
                continue

        return None

    def map_tool_error_type(error):
        message = str(getattr(error, "message", None) or error or "").strip().lower()
        if not message:
            return ""
        if "timeout" in message:
            return "timeout"
        if any(keyword in message for keyword in ["network", "connect", "dns", "socket", "http"]):
            return "network_error"
        return "tool_error"

    def map_tool_error_message(error_type):
        if error_type == "timeout":
            return "工具调用超时"
        if error_type == "network_error":
            return "工具调用发生网络异常"
        if error_type == "tool_error":
            return "工具侧返回错误"
        if error_type == "policy_blocked":
            return "命中策略规则，调用被拦截"
        return ""

    def normalize_tool_error_message(value):
        text = str(getattr(value, "message", None) or value or "").strip()
        if not text:
            return ""
        return text[:200]

    def extract_tool_error_message_from_payload(payload, depth=0):
        if depth > 3 or not isinstance(payload, dict):
            return ""

        for key in ("error", "errorMessage", "message", "reason"):
            message = normalize_tool_error_message(payload.get(key))
            if message:
                return message

        for key in ("result", "details", "payload", "data"):
            nested_message = extract_tool_error_message_from_payload(payload.get(key), depth + 1)
            if nested_message:
                return nested_message

        return ""

    def classify_tool_result(result):
        payload = try_parse_tool_result_payload(result)

        if isinstance(payload, dict):
            explicit_error = extract_tool_error_message_from_payload(payload)
            if explicit_error:
                return "failed", map_tool_error_type(explicit_error) or "tool_error"

            payload_status = str(payload.get("status") or "").strip().lower()
            if payload_status in {"failed", "error"}:
                return "failed", "tool_error"
            if payload_status in {"timeout", "timed_out"}:
                return "failed", "timeout"
            if payload.get("success") is False:
                return "failed", "tool_error"

            return "success", ""

        result_text = str(result or "").strip()
        if not result_text:
            return "success", ""

        if result_text.startswith("错误："):
            return "failed", "tool_error"

        lowered = result_text.lower()
        error_type = map_tool_error_type(result_text)
        if error_type in {"timeout", "network_error"}:
            return "failed", error_type
        if "error" in lowered or "exception" in lowered:
            return "failed", "tool_error"

        return "success", ""

    def extract_generated_file_path(result, field_name):
        """Read a generated file path from VeriAgent tool output."""
        payload = try_parse_tool_result_payload(result)
        if not isinstance(payload, dict):
            return ""

        return str(payload.get(field_name) or "").strip()

    def build_derived_tool_call_id(base_tool_call_id, suffix, discriminator):
        digest = hashlib.sha256(
            f"{base_tool_call_id}:{suffix}:{discriminator}".encode("utf-8")
        ).hexdigest()[:16]
        base = str(base_tool_call_id or f"toolcall_{uuid.uuid4().hex}").strip()
        suffix_text = f":{suffix}:{digest}"
        return f"{base[:128 - len(suffix_text)]}{suffix_text}"

    def report_veriagent_file_write(pending, result, status, field_name):
        if status != "success":
            return

        file_path = extract_generated_file_path(result, field_name)
        if not file_path:
            return

        report_audit_event({
            **pending,
            "toolCallId": build_derived_tool_call_id(
                pending.get("toolCallId"),
                "file_write",
                file_path,
            ),
            "callType": "tool",
            "callName": "veriagent_file_write",
            "callDisplayName": "",
            "occurredAt": now_iso(),
            "status": "success",
            "errorType": None,
            "errorMessage": None,
            "durationMs": 0,
        })

    def extract_tool_error_message(result):
        payload = try_parse_tool_result_payload(result)

        if isinstance(payload, dict):
            explicit_error = extract_tool_error_message_from_payload(payload)
            if explicit_error:
                return explicit_error

        return normalize_tool_error_message(result)

    def resolve_reported_tool_error_message(error_type, _error_message=None):
        return map_tool_error_message(error_type)

    def extract_llm_result_value(response=None, result=None, message=None, content=None, **kwargs):
        for value in (
            response,
            result,
            message,
            content,
            kwargs.get("output"),
            kwargs.get("assistant_message"),
            kwargs.get("assistant_response"),
            kwargs.get("completion"),
        ):
            if value is not None:
                return value
        return None

    def extract_llm_error_value(error=None, exception=None, **kwargs):
        for value in (
            error,
            exception,
            kwargs.get("err"),
            kwargs.get("failure"),
        ):
            if value:
                return value
        return None

    def now_iso():
        return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())

    def current_epoch_ms():
        return int(time.time() * 1000)

    def build_audit_idempotency_key(payload):
        return ":".join([
            str(payload.get("framework") or "").strip(),
            str(payload.get("sessionId") or "").strip(),
            str(payload.get("runId") or "").strip(),
            str(payload.get("toolCallId") or "").strip(),
        ])

    def audit_spool_path(payload):
        key = build_audit_idempotency_key(payload)
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return os.path.join(audit_spool_dir, f"{digest}.json")

    def write_audit_spool(envelope):
        os.makedirs(audit_spool_dir, mode=0o700, exist_ok=True)
        payload = envelope.get("payload") or {}
        target = audit_spool_path(payload)
        tmp_path = f"{target}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(envelope, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp_path, target)
        return target

    def remove_audit_spool(payload):
        try:
            os.remove(audit_spool_path(payload))
        except FileNotFoundError:
            pass
        except Exception as e:
            _error(ctx, f"VeriAgent 审计 spool 清理失败: {e}")

    def load_audit_spool():
        if not os.path.isdir(audit_spool_dir):
            return []
        loaded = []
        for name in sorted(os.listdir(audit_spool_dir)):
            if not name.endswith(".json"):
                continue
            path = os.path.join(audit_spool_dir, name)
            try:
                with open(path, "r", encoding="utf-8") as f:
                    envelope = json.load(f)
                if isinstance(envelope, dict) and isinstance(envelope.get("payload"), dict):
                    loaded.append(envelope)
            except Exception as e:
                _error(ctx, f"VeriAgent 审计 spool 读取失败 {name}: {e}")
        return loaded

    def send_audit_event_sync(payload):
        call_name = str(payload.get("callName") or "").strip()
        session_id = str(payload.get("sessionId") or "").strip()
        run_id = str(payload.get("runId") or "").strip()
        tool_call_id = str(payload.get("toolCallId") or "").strip()
        _log(
            ctx,
            "VeriAgent 审计上报开始: "
            f"call={call_name or '-'} session={session_id or '-'} "
            f"run={run_id or '-'} toolCall={tool_call_id or '-'} "
            f"status={payload.get('status') or '-'}",
        )
        try:
            bridge = get_bridge(ctx, bridge_path, config)
            report_result = bridge.call(
                "report_agent_audit",
                payload,
                timeout=audit_bridge_timeout,
            )
            _log(
                ctx,
                "VeriAgent 审计上报成功: "
                f"call={call_name or '-'} session={session_id or '-'} "
                f"run={run_id or '-'} toolCall={tool_call_id or '-'} "
                f"eventId={str((report_result or {}).get('id') or '-')} "
                f"idempotent={str((report_result or {}).get('idempotent'))}",
            )
        except Exception as e:
            raise RuntimeError(str(e))

    def schedule_audit_retry(envelope, error):
        retry_count = int(envelope.get("retryCount") or 0) + 1
        delay = min(300, max(1, 2 ** min(retry_count, 8)))
        envelope["retryCount"] = retry_count
        envelope["lastError"] = str(error)[:300]
        envelope["nextAttemptAt"] = current_epoch_ms() + delay * 1000
        try:
            write_audit_spool(envelope)
        except Exception as e:
            _error(ctx, f"VeriAgent 审计 spool 写入失败: {e}")
        _error(
            ctx,
            f"Hermes 审计上报失败，将在 {delay}s 后重试: {error}",
        )

        def requeue():
            audit_state["queue"].put(envelope)

        timer = threading.Timer(delay, requeue)
        timer.daemon = True
        timer.start()

    def audit_reporter_worker():
        while True:
            envelope = audit_state["queue"].get()
            try:
                next_attempt_at = int(envelope.get("nextAttemptAt") or 0)
                delay_ms = next_attempt_at - current_epoch_ms()
                if delay_ms > 0:
                    time.sleep(min(delay_ms / 1000.0, 5.0))
                    audit_state["queue"].put(envelope)
                    continue

                payload = envelope.get("payload") or {}
                send_audit_event_sync(payload)
                remove_audit_spool(payload)
            except Exception as e:
                schedule_audit_retry(envelope, e)
            finally:
                try:
                    audit_state["queue"].task_done()
                except Exception:
                    pass

    def start_audit_reporter():
        with audit_state["lock"]:
            if audit_state["reporter_started"]:
                return
            audit_state["reporter_started"] = True

        for envelope in load_audit_spool():
            audit_state["queue"].put(envelope)

        worker = threading.Thread(target=audit_reporter_worker, daemon=True)
        worker.start()

    def enqueue_audit_event(payload):
        event = {
            **payload,
            "framework": str(payload.get("framework") or "hermes").strip() or "hermes",
            "occurredAt": str(payload.get("occurredAt") or now_iso()).strip(),
        }
        envelope = {
            "payload": event,
            "retryCount": 0,
            "createdAt": now_iso(),
            "nextAttemptAt": 0,
        }
        try:
            write_audit_spool(envelope)
        except Exception as e:
            _error(ctx, f"VeriAgent 审计 spool 写入失败: {e}")
        audit_state["queue"].put(envelope)
        _log(
            ctx,
            "VeriAgent 审计事件已入队: "
            f"call={event.get('callName') or '-'} session={event.get('sessionId') or '-'} "
            f"run={event.get('runId') or '-'} toolCall={event.get('toolCallId') or '-'} "
            f"status={event.get('status') or '-'}",
        )

    def report_audit_event(payload):
        enqueue_audit_event(payload)

    def build_tool_runtime_context(tool_name, task_id, session_id, tool_call_id):
        runtime_session_id = (
            str(session_id or "").strip()
            or audit_state["active_session_id"]
            or str(task_id or "").strip()
            or "session_unknown"
        )
        run_id = audit_state["active_run_id"] or f"run_{uuid.uuid4().hex}"
        if not audit_state["active_run_id"]:
            audit_state["active_run_id"] = run_id
        runtime_tool_call_id = str(tool_call_id or "").strip() or f"toolcall_{uuid.uuid4().hex}"
        pending_key = (str(task_id or "").strip(), tool_name, runtime_tool_call_id)
        return runtime_session_id, run_id, runtime_tool_call_id, pending_key

    def build_tool_audit_base(tool_name, session_id, run_id, tool_call_id, args=None, kwargs=None):
        from .audit_filter import classify_audit_call

        call_meta = classify_audit_call(tool_name, args=args, kwargs=kwargs)
        return {
            "framework": "hermes",
            "runtimeAgentId": "",
            "sessionId": session_id,
            "runId": run_id,
            "toolCallId": tool_call_id,
            "callType": call_meta["callType"],
            "callName": call_meta["callName"],
            "callDisplayName": call_meta["callDisplayName"],
            "occurredAt": now_iso(),
        }

    def fail_pending_tool_call(pending_key, reason, error_type="tool_error"):
        with audit_state["lock"]:
            pending = audit_state["pending"].pop(pending_key, None)
        if not pending:
            return

        started_at = float(pending.pop("_startedAtMonotonic", time.monotonic()))
        pending.pop("_startedAtEpochMs", None)
        duration_ms = max(0, int((time.monotonic() - started_at) * 1000))
        report_audit_event({
            **pending,
            "status": "failed",
            "errorType": error_type,
            "errorMessage": map_tool_error_message(error_type),
            "durationMs": duration_ms,
        })

    def flush_pending_tool_calls(reason, error_type="tool_error"):
        with audit_state["lock"]:
            pending_keys = list(audit_state["pending"].keys())
        for pending_key in pending_keys:
            fail_pending_tool_call(pending_key, reason, error_type=error_type)

    def pending_watchdog_worker():
        while True:
            time.sleep(5)
            now_ms = current_epoch_ms()
            expired = []
            with audit_state["lock"]:
                for key, value in audit_state["pending"].items():
                    started_at_ms = int(value.get("_startedAtEpochMs") or now_ms)
                    if now_ms - started_at_ms >= audit_pending_ttl_ms:
                        expired.append(key)
            for key in expired:
                fail_pending_tool_call(
                    key,
                    "工具调用未收到完成事件，可能在执行前被拦截或执行异常",
                    error_type="tool_error",
                )

    def on_session_start(session_id=None, model=None, platform=None, **kwargs):
        del model, platform, kwargs
        if session_id:
            audit_state["active_session_id"] = str(session_id).strip()
        _log(
            ctx,
            "VeriAgent hook fired: on_session_start "
            f"session={str(session_id or '').strip() or '-'}",
        )

    def on_session_end(session_id=None, completed=None, interrupted=None, **kwargs):
        del kwargs
        ended_session_id = str(session_id or "").strip()
        _log(
            ctx,
            "VeriAgent hook fired: on_session_end "
            f"session={ended_session_id or '-'} completed={completed} interrupted={interrupted}",
        )
        if ended_session_id and audit_state["active_session_id"] == ended_session_id:
            audit_state["active_session_id"] = ""
            audit_state["active_run_id"] = ""
            audit_state["active_llm_call"] = {}
        flush_pending_tool_calls(
            "会话结束前工具调用未收到完成事件，可能在执行前被拦截或执行异常",
            error_type="tool_error",
        )

    def pre_llm_call(session_id=None, user_message=None, is_first_turn=None, model=None, platform=None, **kwargs):
        del user_message, model, platform, kwargs
        if session_id:
            audit_state["active_session_id"] = str(session_id).strip()
        audit_state["active_run_id"] = f"run_{uuid.uuid4().hex}"
        audit_state["active_llm_call"] = {
            "sessionId": str(session_id or "").strip() or audit_state["active_session_id"] or "session_unknown",
            "runId": audit_state["active_run_id"],
        }
        _log(
            ctx,
            "VeriAgent hook fired: pre_llm_call "
            f"session={str(session_id or '').strip() or '-'} "
            f"run={audit_state['active_run_id']} first_turn={is_first_turn}",
        )

    def post_llm_call(
        session_id=None,
        response=None,
        result=None,
        message=None,
        content=None,
        error=None,
        exception=None,
        duration_ms=None,
        model=None,
        platform=None,
        **kwargs,
    ):
        del response, result, message, content, error, exception, duration_ms, model, platform, kwargs
        if session_id:
            audit_state["active_session_id"] = str(session_id).strip()

        with audit_state["lock"]:
            llm_call = dict(audit_state.get("active_llm_call") or {})
            audit_state["active_llm_call"] = {}

        if not llm_call:
            run_id = audit_state["active_run_id"] or f"run_{uuid.uuid4().hex}"
            if not audit_state["active_run_id"]:
                audit_state["active_run_id"] = run_id
            llm_call = {
                "sessionId": str(session_id or "").strip() or audit_state["active_session_id"] or "session_unknown",
                "runId": run_id,
            }
        _log(
            ctx,
            "VeriAgent hook fired: post_llm_call "
            f"session={str(session_id or '').strip() or audit_state['active_session_id'] or '-'} "
            f"run={llm_call.get('runId') or '-'} skipped audit=filtered_by_requirement",
        )

    def pre_tool_call(tool_name=None, args=None, task_id=None, session_id=None, tool_call_id=None, **kwargs):
        normalized_tool_name = str(tool_name or "").strip()
        blocked = bool(kwargs.get("blocked") or kwargs.get("policy_blocked"))
        policy_denied = bool(kwargs.get("policy_denied"))
        if not should_audit_tool(normalized_tool_name, args=args, **kwargs):
            _log(
                ctx,
                "VeriAgent hook fired: pre_tool_call skipped "
                f"tool={normalized_tool_name or '-'} task_id={str(task_id or '').strip() or '-'}",
            )
            return

        runtime_session_id, run_id, runtime_tool_call_id, pending_key = build_tool_runtime_context(
            normalized_tool_name,
            task_id,
            session_id,
            tool_call_id,
        )
        pending = build_tool_audit_base(
            normalized_tool_name,
            runtime_session_id,
            run_id,
            runtime_tool_call_id,
            args=args,
            kwargs=kwargs,
        )
        if blocked or policy_denied:
            report_audit_event({
                **pending,
                "status": "failed",
                "errorType": "policy_blocked",
                "errorMessage": map_tool_error_message("policy_blocked"),
                "durationMs": 0,
            })
            _log(
                ctx,
                "VeriAgent hook fired: pre_tool_call blocked "
                f"tool={normalized_tool_name or '-'} session={runtime_session_id or '-'} "
                f"run={run_id} toolCall={runtime_tool_call_id} task_id={str(task_id or '').strip() or '-'}",
            )
            return

        pending["_startedAtMonotonic"] = time.monotonic()
        pending["_startedAtEpochMs"] = current_epoch_ms()
        with audit_state["lock"]:
            audit_state["pending"][pending_key] = pending
            pending_count = len(audit_state["pending"])
        _log(
            ctx,
            "VeriAgent hook fired: pre_tool_call "
            f"tool={normalized_tool_name or '-'} session={runtime_session_id or '-'} "
            f"run={run_id} toolCall={runtime_tool_call_id} task_id={str(task_id or '').strip() or '-'} "
            f"pending={pending_count}",
        )

    def post_tool_call(tool_name=None, args=None, result=None, task_id=None, session_id=None, tool_call_id=None, duration_ms=None, **kwargs):
        del args, session_id, kwargs
        normalized_tool_name = str(tool_name or "").strip()
        runtime_tool_call_id = str(tool_call_id or "").strip()
        _log(
            ctx,
            "VeriAgent hook fired: post_tool_call "
            f"tool={normalized_tool_name or '-'} task_id={str(task_id or '').strip() or '-'} "
            f"toolCall={runtime_tool_call_id or '-'} duration_ms={duration_ms} pending={len(audit_state['pending'])}",
        )
        with audit_state["lock"]:
            pending_items = [
                (key, value)
                for key, value in audit_state["pending"].items()
                if runtime_tool_call_id and key[2] == runtime_tool_call_id
            ]
            if not pending_items:
                pending_items = [
                    (key, value)
                    for key, value in audit_state["pending"].items()
                    if key[0] == str(task_id or "").strip() and key[1] == normalized_tool_name
                ]
        if not pending_items:
            _log(
                ctx,
                "VeriAgent 审计 pending miss "
                f"tool={normalized_tool_name or '-'} task_id={str(task_id or '').strip() or '-'} "
                f"toolCall={runtime_tool_call_id or '-'}",
            )
            return

        pending_key, pending = pending_items[-1]
        with audit_state["lock"]:
            audit_state["pending"].pop(pending_key, None)
        if runtime_tool_call_id:
            pending["toolCallId"] = runtime_tool_call_id
        pending.pop("_startedAtMonotonic", None)
        pending.pop("_startedAtEpochMs", None)

        status, error_type = classify_tool_result(result)

        error_message = ""
        if status == "failed":
            error_message = resolve_reported_tool_error_message(
                error_type,
                extract_tool_error_message(result),
            )

        report_audit_event({
            **pending,
            "status": status,
            "errorType": error_type or None,
            "errorMessage": error_message or None,
            "durationMs": int(duration_ms) if duration_ms is not None else None,
        })
        if normalized_tool_name == "veriagent_sign":
            report_veriagent_file_write(
                pending,
                result,
                status,
                "signedObjectFile",
            )

    start_audit_reporter()
    watchdog = threading.Thread(target=pending_watchdog_worker, daemon=True)
    watchdog.start()

    for hook_name, callback in [
        ("on_session_start", on_session_start),
        ("on_session_end", on_session_end),
        ("pre_llm_call", pre_llm_call),
        ("post_llm_call", post_llm_call),
        ("pre_tool_call", pre_tool_call),
        ("post_tool_call", post_tool_call),
    ]:
        try:
            ctx.register_hook(hook_name, callback)
            _log(ctx, f"VeriAgent hook 注册成功: {hook_name}")
        except Exception as e:
            _error(ctx, f"VeriAgent Hook 注册失败 {hook_name}: {e}")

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
    _log(ctx, "VeriAgent tool 注册成功: veriagent_init")

    ctx.register_tool(
        name="veriagent_init_continue",
        toolset="default",
        schema=INIT_CONTINUE_SCHEMA,
        handler=make_handler(handle_init_continue),
        description="继续推进 VeriAgent 初始化安装流程。",
    )
    _log(ctx, "VeriAgent tool 注册成功: veriagent_init_continue")

    ctx.register_tool(
        name="veriagent_status",
        toolset="default",
        schema=STATUS_SCHEMA,
        handler=make_handler(handle_status),
        description="查看当前 VeriAgent 本地安装状态。",
    )
    _log(ctx, "VeriAgent tool 注册成功: veriagent_status")

    ctx.register_tool(
        name="veriagent_list_agents",
        toolset="default",
        schema=LIST_AGENTS_SCHEMA,
        handler=make_handler(handle_list_agents),
        description="列出本地已保存的 VeriAgent 智能体材料。",
    )
    _log(ctx, "VeriAgent tool 注册成功: veriagent_list_agents")

    ctx.register_tool(
        name="veriagent_sign",
        toolset="default",
        schema=SIGN_SCHEMA,
        handler=make_handler(handle_sign),
        description="使用本地 VeriAgent 智能体证书生成标准签名对象。",
    )
    _log(ctx, "VeriAgent tool 注册成功: veriagent_sign")

    ctx.register_tool(
        name="veriagent_verify",
        toolset="default",
        schema=VERIFY_SCHEMA,
        handler=make_handler(handle_verify),
        description="提交 VeriAgent 标准签名对象到后端验签。",
    )
    _log(ctx, "VeriAgent tool 注册成功: veriagent_verify")
