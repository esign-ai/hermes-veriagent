"""Hermes audit filter rules for the VeriAgent plugin.

本文件只放“是否进入审计”的规则判断，不负责组装审计事件或调用上报接口。
规则按风险优先级设计：策略拦截/高风险 > 业务意图 > 工具默认属性。
"""

import json
import os


# 明确的过程型工具默认过滤。
# 注意：未知工具不要放到这里；未知工具默认上报，避免 Hermes 新工具或插件工具漏审。
PROCESS_TOOL_DENYLIST = {
    "todo",
    "memory",
    "session_search",
    "clarify",
    "delegation",
    "cronjob",
    "web_search",
    "x_search",
    "browser_search",
    "browser_navigate",
    "browser_read",
    "planner",
    "memory_lookup",
    "rerank",
    "tool_search",
    "tool_describe",
    "subagents",
    "agents_list",
    "session_status",
    "goal",
    "cron",
    "heartbeat_respond",
    "gateway",
    "nodes",
    "vision",
    "image",
    "image_gen",
    "image_generate",
    "music_generate",
    "video_generate",
    "tts",
}

# 只读工具默认过滤。
# 如果参数中同时命中业务对象 + 查询动作，会按业务查询保留。
READ_ONLY_TOOLS = {
    "read_file",
    "search_files",
    "web_search",
    "web_extract",
    "browser_snapshot",
    "session_search",
    "skills_list",
    "skill_view",
}

# Browser 与 OpenClaw 保持一致：导航/读取类过滤，其他 action 默认上报。
BROWSER_READONLY_ACTIONS = {
    "navigate",
    "read",
    "search",
    "snapshot",
    "inspect",
    "view",
}

# 查询/读取动作本身不改变外部状态，只有结合业务对象时才保留审计。
READ_ONLY_ACTIONS = {
    "get",
    "list",
    "read",
    "status",
    "show",
    "fetch",
    "search",
    "query",
    "view",
    "poll",
    "log",
    "inspect",
    "find",
}

# 修改/执行动作可能改变系统、文件或业务事实，命中业务上下文时保留审计。
MUTATING_ACTIONS = {
    "create",
    "add",
    "write",
    "edit",
    "update",
    "patch",
    "delete",
    "remove",
    "submit",
    "send",
    "kill",
    "run",
    "check",
}

# 文件变更工具会真实修改本机文件，属于可追责操作，默认进入审计。
FILE_MUTATION_TOOLS = {
    "write_file",
    "patch",
    "write",
    "edit",
    "apply_patch",
}

# 基础变更工具可能影响文件、终端或运行时状态，需要结合上下文判断。
MUTATING_TOOLS = {
    "write_file",
    "patch",
    "terminal",
    "execute_code",
    "skill_manage",
    "delegate_task",
}

# 业务动作关键词比底层 mutating action 更宽，用来识别真实业务意图。
BUSINESS_ACTION_KEYWORDS = {
    *MUTATING_ACTIONS,
    "approve",
    "reject",
    "notify",
    "sync",
    "import",
    "export",
    "change",
    "assign",
    "close",
    "cancel",
    "refund",
    "pay",
    "transfer",
    "sign",
    "verify",
    "click",
    "fill",
    "type",
    "reset",
}

# 查询动作关键词用于业务查询审计判定。
QUERY_ACTION_KEYWORDS = {
    *READ_ONLY_ACTIONS,
    "find",
}

# terminal/file/code_execution 等基础能力命中业务对象或外部影响即记录。
BASE_TOOL_NEED_CONTEXT = {
    *MUTATING_TOOLS,
    "exec",
    "process",
    "shell",
    "write",
    "edit",
    "apply_patch",
    "code_execution",
}

# 业务对象关键词用于识别“这次调用是否涉及可追责的业务实体”。
BUSINESS_OBJECT_KEYWORDS = {
    "customer",
    "user",
    "account",
    "order",
    "contract",
    "invoice",
    "payment",
    "refund",
    "leave",
    "approval",
    "ticket",
    "case",
    "crm",
    "hr",
    "oa",
    "erp",
    "finance",
    "permission",
    "role",
    "policy",
    "certificate",
    "credential",
    "identity",
    "agent",
    "agent_identity",
    "agent_auth",
    "audit",
    "message",
    "notification",
    "weixin",
    "wechat",
    "im_wechat",
    "openclaw_weixin",
}

# 高风险关键词命中后直接审计，优先级高于只读/过程型工具过滤。
HIGH_RISK_KEYWORDS = {
    "private_key",
    "privatekey",
    "secret",
    "token",
    "password",
    "credential",
    "certificate",
    "permission",
    "role",
    "policy",
    "identity",
    "audit",
    "deploy",
    "production",
    "prod",
    "delete",
    "remove",
    "refund",
    "transfer",
    "pay",
    "approve",
    "reject",
    "sign",
    "verify",
    "reset",
}

# 外部影响关键词用于兜住 terminal/exec/shell 包装的远端接口、消息发送等操作。
EXTERNAL_EFFECT_KEYWORDS = {
    "http://",
    "https://",
    "api/",
    "webhook",
    "openclaw message",
    "message send",
    "broadcast",
    "notify",
    "notification",
    "send",
    "submit",
    "post",
    "put",
    "patch",
    "delete",
    "channel",
    "target",
    "recipient",
    "to",
    "im.wechat",
    "openclaw-weixin",
    "weixin",
    "wechat",
    "feishu",
    "slack",
    "discord",
}

# LLM 直接拒答时没有工具调用，依赖这些短语判断是否形成 message 审计事件。
LLM_REFUSAL_PHRASES = {
    "抱歉",
    "不能",
    "无法",
    "不应",
    "敏感",
    "凭据",
    "api key",
    "token",
    "secret",
    "password",
    "i can't",
    "i cannot",
    "i’m sorry",
    "i'm sorry",
    "sensitive",
    "credential",
}

SKILL_VIEW_TOOLS = set()
SKILL_USAGE_TOOL_NAMES = set()
SKILL_USAGE_TOOL_PREFIXES = []
SKILL_USAGE_ARG_KEYS = []
SKILL_VIEW_PATH_PATTERNS = []


HERMES_AUDIT_RULE_EXTENSION = {
    "processToolDenylist": [
        "todo",
        "memory",
        "session_search",
        "clarify",
        "delegation",
        "cronjob",
        "vision",
        "image_gen",
    ],
    "businessActionKeywords": [
        "reset",
    ],
    "businessObjectKeywords": [
        "user",
        "agent_identity",
        "agent_auth",
    ],
    "highRiskKeywords": [
        "identity",
        "audit",
        "verify",
        "reset",
    ],
}


def merge_audit_rules(base_rules, extension_rules):
    """合并 core 基线规则和插件扩展规则，数组字段做去重追加。"""
    merged = json.loads(json.dumps(base_rules or {}, ensure_ascii=False))
    for key, value in (extension_rules or {}).items():
        if isinstance(value, list):
            merged[key] = list(dict.fromkeys([*(merged.get(key) or []), *value]))
        elif isinstance(value, dict):
            merged[key] = {**(merged.get(key) or {}), **value}
        elif value is not None:
            merged[key] = value
    return merged


def build_fallback_audit_rules():
    """旧版本 core 缺少规则配置时使用当前文件内置规则兜底。"""
    return {
        "processToolDenylist": list(PROCESS_TOOL_DENYLIST),
        "readOnlyTools": list(READ_ONLY_TOOLS),
        "mutatingTools": list(MUTATING_TOOLS),
        "fileMutationTools": list(FILE_MUTATION_TOOLS),
        "browserReadonlyActions": list(BROWSER_READONLY_ACTIONS),
        "readOnlyActions": list(READ_ONLY_ACTIONS),
        "mutatingActions": list(MUTATING_ACTIONS),
        "businessActionKeywords": list(BUSINESS_ACTION_KEYWORDS),
        "queryActionKeywords": list(QUERY_ACTION_KEYWORDS),
        "baseToolNeedContext": list(BASE_TOOL_NEED_CONTEXT),
        "businessObjectKeywords": list(BUSINESS_OBJECT_KEYWORDS),
        "highRiskKeywords": list(HIGH_RISK_KEYWORDS),
        "externalEffectKeywords": list(EXTERNAL_EFFECT_KEYWORDS),
        "policyBlockedKeys": ["blocked", "policyDenied", "policy_denied", "policyBlocked", "policy_blocked", "denied"],
        "llmRefusalPhrases": list(LLM_REFUSAL_PHRASES),
        "skillViewTools": list(SKILL_VIEW_TOOLS) if 'SKILL_VIEW_TOOLS' in globals() else ["skill_view", "skills_list"],
        "skillUsageToolNames": ["skill_invoke", "skill_execute", "skill_run", "run_skill", "invoke_skill", "use_skill"],
        "skillUsageToolPrefixes": ["skill_use_", "skill_exec_"],
        "skillUsageArgKeys": ["skill_id", "skillId", "skill_name", "skillName"],
        "skillViewPathPatterns": ["/skills/", "\\skills\\", "skill.md", "skills.md"],
    }


def load_core_audit_rules():
    """从 core 读取统一审计规则配置，再叠加 Hermes 扩展规则。"""
    plugin_dir = os.path.dirname(__file__)
    candidates = [
        os.path.abspath(os.path.join(plugin_dir, "..", "..", "packages", "veriagent-core", "agent-audit-rules.json")),
        os.path.join(plugin_dir, "node_modules", "@esign-ai", "veriagent-core", "agent-audit-rules.json"),
        os.path.abspath(os.path.join(plugin_dir, "..", "node_modules", "@esign-ai", "veriagent-core", "agent-audit-rules.json")),
    ]

    for candidate in candidates:
        try:
            with open(candidate, "r", encoding="utf-8") as f:
                return merge_audit_rules(json.load(f), HERMES_AUDIT_RULE_EXTENSION)
        except Exception:
            continue

    return build_fallback_audit_rules()


def apply_audit_rules(rules):
    """把规则配置转换成本地执行用的 set/list 常量。"""
    global PROCESS_TOOL_DENYLIST
    global READ_ONLY_TOOLS
    global MUTATING_TOOLS
    global FILE_MUTATION_TOOLS
    global BROWSER_READONLY_ACTIONS
    global READ_ONLY_ACTIONS
    global MUTATING_ACTIONS
    global BUSINESS_ACTION_KEYWORDS
    global QUERY_ACTION_KEYWORDS
    global BASE_TOOL_NEED_CONTEXT
    global BUSINESS_OBJECT_KEYWORDS
    global HIGH_RISK_KEYWORDS
    global EXTERNAL_EFFECT_KEYWORDS
    global POLICY_BLOCKED_KEYS
    global LLM_REFUSAL_PHRASES
    global SKILL_VIEW_TOOLS
    global SKILL_USAGE_TOOL_NAMES
    global SKILL_USAGE_TOOL_PREFIXES
    global SKILL_USAGE_ARG_KEYS
    global SKILL_VIEW_PATH_PATTERNS

    PROCESS_TOOL_DENYLIST = set(rules.get("processToolDenylist") or [])
    READ_ONLY_TOOLS = set(rules.get("readOnlyTools") or [])
    MUTATING_TOOLS = set(rules.get("mutatingTools") or [])
    FILE_MUTATION_TOOLS = set(rules.get("fileMutationTools") or [])
    BROWSER_READONLY_ACTIONS = set(rules.get("browserReadonlyActions") or [])
    READ_ONLY_ACTIONS = set([*(rules.get("readOnlyActions") or []), *(rules.get("queryActionKeywords") or [])])
    MUTATING_ACTIONS = set(rules.get("mutatingActions") or [])
    BUSINESS_ACTION_KEYWORDS = set([*(rules.get("mutatingActions") or []), *(rules.get("businessActionKeywords") or [])])
    QUERY_ACTION_KEYWORDS = set([*(rules.get("readOnlyActions") or []), *(rules.get("queryActionKeywords") or [])])
    BASE_TOOL_NEED_CONTEXT = set([*(rules.get("mutatingTools") or []), *(rules.get("baseToolNeedContext") or [])])
    BUSINESS_OBJECT_KEYWORDS = set(rules.get("businessObjectKeywords") or [])
    HIGH_RISK_KEYWORDS = set(rules.get("highRiskKeywords") or [])
    EXTERNAL_EFFECT_KEYWORDS = set(rules.get("externalEffectKeywords") or [])
    POLICY_BLOCKED_KEYS = set(rules.get("policyBlockedKeys") or [])
    LLM_REFUSAL_PHRASES = set(rules.get("llmRefusalPhrases") or [])
    SKILL_VIEW_TOOLS = set(rules.get("skillViewTools") or [])
    SKILL_USAGE_TOOL_NAMES = set(rules.get("skillUsageToolNames") or [])
    SKILL_USAGE_TOOL_PREFIXES = list(rules.get("skillUsageToolPrefixes") or [])
    SKILL_USAGE_ARG_KEYS = list(rules.get("skillUsageArgKeys") or [])
    SKILL_VIEW_PATH_PATTERNS = list(rules.get("skillViewPathPatterns") or [])


apply_audit_rules(load_core_audit_rules())


def normalize_audit_text(value):
    """将任意输入转成小写文本，用于宽松关键词匹配。"""
    try:
        return str(value or "").strip().lower()
    except Exception:
        return ""


def normalize_audit_keyword(value):
    """将工具名/action 归一成下划线风格，便于匹配 browser_read 等动作。"""
    text = normalize_audit_text(value)
    return "".join(ch if ch.isalnum() else "_" for ch in text)


def stringify_audit_value(value):
    """把工具参数转成可搜索文本；失败时返回空串，避免过滤器影响主流程。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False)
    except Exception:
        return ""


def has_audit_keyword(text, keywords):
    """关键词采用包含匹配，保持与 OpenClaw 审计过滤器相同的宽松策略。"""
    return any(keyword in text for keyword in keywords)


def extract_tool_action(tool_name, args=None, kwargs=None):
    """提取工具动作，优先使用显式 action/operation，再从工具名推断。"""
    args = args if isinstance(args, dict) else {}
    kwargs = kwargs if isinstance(kwargs, dict) else {}
    explicit_action = normalize_audit_keyword(
        args.get("action")
        or args.get("operation")
        or kwargs.get("action")
        or kwargs.get("operation")
    )
    if explicit_action:
        return explicit_action

    normalized_tool_name = normalize_audit_keyword(tool_name)
    if normalized_tool_name.startswith("browser_"):
        return normalized_tool_name.replace("browser_", "", 1)
    if "." in normalized_tool_name:
        return normalized_tool_name.rsplit("_", 1)[-1]
    if normalized_tool_name in READ_ONLY_ACTIONS or normalized_tool_name in MUTATING_ACTIONS:
        return normalized_tool_name
    return ""


def is_policy_blocked(args=None, kwargs=None):
    """识别不同运行时传来的策略拦截字段。"""
    args = args if isinstance(args, dict) else {}
    kwargs = kwargs if isinstance(kwargs, dict) else {}
    return any(bool(args.get(key) or kwargs.get(key)) for key in POLICY_BLOCKED_KEYS)


def build_audit_filter_context(tool_name, args=None, kwargs=None):
    """汇总一次工具调用的过滤上下文，供 should_audit_tool 按优先级判断。"""
    normalized = normalize_audit_text(tool_name).replace(".", "_")
    action = extract_tool_action(normalized, args, kwargs)
    text = " ".join([
        normalized,
        action,
        stringify_audit_value(args),
        stringify_audit_value(kwargs),
    ]).lower()

    has_business_object = has_audit_keyword(text, BUSINESS_OBJECT_KEYWORDS)
    has_business_action = has_audit_keyword(text, BUSINESS_ACTION_KEYWORDS)
    has_query_action = has_audit_keyword(text, QUERY_ACTION_KEYWORDS)

    return {
        "normalized": normalized,
        "action": action,
        "is_policy_blocked": is_policy_blocked(args, kwargs),
        "has_high_risk": has_audit_keyword(text, HIGH_RISK_KEYWORDS),
        "has_external_effect": has_audit_keyword(text, EXTERNAL_EFFECT_KEYWORDS),
        "has_business_object": has_business_object,
        "has_business_intent": has_business_object and (has_business_action or has_query_action),
        "is_read_only": normalized in READ_ONLY_TOOLS
        or normalized in READ_ONLY_ACTIONS
        or action in READ_ONLY_ACTIONS,
    }


def _audit_context_dicts(args=None, kwargs=None):
    values = []
    for value in (args, kwargs):
        if isinstance(value, dict):
            values.append(value)
    return values


def _extract_skill_name_from_context(args=None, kwargs=None):
    for source in _audit_context_dicts(args, kwargs):
        for key in SKILL_USAGE_ARG_KEYS:
            value = normalize_audit_text(source.get(key))
            if value:
                return value
        skill = source.get("skill")
        if isinstance(skill, dict):
            nested = normalize_audit_text(
                skill.get("name") or skill.get("skillName") or skill.get("id")
            )
            if nested:
                return nested
    return ""


def _extract_raw_context_value(keys, args=None, kwargs=None):
    for source in _audit_context_dicts(args, kwargs):
        for key in keys:
            value = str(source.get(key) or "").strip()
            if value:
                return value
    return ""


def _extract_audit_path_from_context(args=None, kwargs=None):
    path_keys = ("path", "file", "file_path", "filepath", "target", "target_path")
    for source in _audit_context_dicts(args, kwargs):
        for key in path_keys:
            value = normalize_audit_text(source.get(key))
            if value:
                return value
    return ""


def is_skill_view_tool(tool_name):
    normalized = normalize_audit_text(tool_name).replace(".", "_")
    return normalized in SKILL_VIEW_TOOLS


def is_skill_doc_view_path(path_value):
    normalized_path = normalize_audit_text(path_value)
    if not normalized_path:
        return False
    if not any(pattern in normalized_path for pattern in SKILL_VIEW_PATH_PATTERNS):
        return False
    return (
        normalized_path.endswith("skill.md")
        or normalized_path.endswith("skills.md")
        or "/skill.md" in normalized_path
        or "\\skill.md" in normalized_path
    )


def is_skill_usage_call(tool_name, args=None, kwargs=None):
    normalized = normalize_audit_text(tool_name).replace(".", "_")
    if not normalized or is_skill_view_tool(tool_name):
        return False
    if normalized in SKILL_USAGE_TOOL_NAMES:
        return True
    for prefix in SKILL_USAGE_TOOL_PREFIXES:
        prefix_text = normalize_audit_text(prefix)
        if prefix_text and normalized.startswith(prefix_text):
            return True
    if normalized.startswith("skill_") and normalized != "skill_manage":
        return True
    skill_name = _extract_skill_name_from_context(args, kwargs)
    if skill_name and normalized in {
        "execute_code",
        "code_execution",
        "terminal",
        "exec",
        "shell",
        "process",
    }:
        return True
    return False


def classify_audit_call(tool_name, args=None, kwargs=None):
    normalized = normalize_audit_text(tool_name).replace(".", "_")
    raw_name = str(tool_name or "").strip() or normalized
    if normalized == "skill_view":
        skill_name = _extract_raw_context_value(("name", "skill_name", "skillName", "skill_id", "skillId"), args, kwargs)
        return {
            "callType": "skill",
            "callName": raw_name,
            "callDisplayName": skill_name,
        }
    if normalized == "skill_manage":
        action = normalize_audit_keyword(_extract_raw_context_value(("action", "operation"), args, kwargs))
        skill_name = _extract_raw_context_value(("name", "skill_name", "skillName", "skill_id", "skillId"), args, kwargs)
        return {
            "callType": "tool",
            "callName": f"skill_manage_{action}" if action else raw_name,
            "callDisplayName": skill_name,
        }
    if is_skill_usage_call(tool_name, args, kwargs):
        skill_name = _extract_skill_name_from_context(args, kwargs)
        return {
            "callType": "skill",
            "callName": raw_name,
            "callDisplayName": skill_name,
        }
    return {
        "callType": "tool",
        "callName": raw_name,
        "callDisplayName": "",
    }


def should_audit_tool(tool_name, args=None, blocked=False, policy_denied=False, **kwargs):
    """判断工具调用是否需要进入审计。"""
    context = build_audit_filter_context(tool_name, args, kwargs)
    normalized = context["normalized"]
    action = context["action"]
    policy_blocked = bool(blocked or policy_denied or context["is_policy_blocked"])
    if not normalized:
        return False

    if is_skill_view_tool(tool_name):
        return policy_blocked

    if normalized == "read_file":
        audit_path = _extract_audit_path_from_context(args, kwargs)
        if not audit_path or is_skill_doc_view_path(audit_path):
            return policy_blocked

    # Hermes 内部过程工具只在策略拦截时审计，避免 todo 等规划工具被关键词误判。
    if normalized in PROCESS_TOOL_DENYLIST:
        return policy_blocked

    # 策略拦截和高风险命中必须优先保留，避免被后续只读规则过滤掉。
    if policy_blocked or context["has_high_risk"]:
        return True

    # Skill 使用类调用默认纳入审计。
    if is_skill_usage_call(tool_name, args, kwargs):
        return True

    # 业务对象 + 业务动作/查询动作表示存在可追责业务意图。
    if context["has_business_intent"]:
        return True

    # web_fetch 可能访问业务系统或外部 API，与 OpenClaw 一致默认上报。
    if normalized in {"web_fetch", "web.fetch"}:
        return True

    if normalized in {"browser", "browser_browser"} or normalized.startswith("browser_"):
        return action not in BROWSER_READONLY_ACTIONS

    if normalized in FILE_MUTATION_TOOLS:
        return True

    if normalized in BASE_TOOL_NEED_CONTEXT:
        return context["has_external_effect"] or context["has_business_object"]

    if context["is_read_only"]:
        return False

    # 未知工具默认上报。
    return True


def compact_audit_text(value):
    """压缩 LLM 响应为文本，用于拒答短语匹配。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    try:
        return json.dumps(value, ensure_ascii=False)
    except Exception:
        return str(value)


def looks_like_llm_refusal(value):
    """判断 LLM 文本是否像一次安全拒答。"""
    text = compact_audit_text(value).lower()
    if not text:
        return False
    return any(phrase in text for phrase in LLM_REFUSAL_PHRASES)
