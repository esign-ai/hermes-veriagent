"""Tool schemas for VeriAgent Hermes plugin.

Schemas match the MCP Server and OpenClaw plugin inputSchema definitions.
"""

INSTALL_SCHEMA = {
    "name": "veriagent_init",
    "description": (
        "开始 VeriAgent 会话式安装。首次调用返回浏览器授权链接；"
        "如果已授权或流程进行中，只返回状态并提示调用 veriagent_init_continue，不会自动继续推进。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "reset": {
                "type": "boolean",
                "description": "是否强制重新创建授权会话，默认 false。",
            },
        },
    },
}

INIT_CONTINUE_SCHEMA = {
    "name": "veriagent_init_continue",
    "description": (
        "轮询并推进 VeriAgent 安装状态机。每次只执行一个短步骤，"
        "返回 status、phase、progress、logs 和 nextPollAfterMs；"
        "默认会在工具内部持续轮询，直到 terminal=true 或达到 maxWaitMs。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "continuous": {
                "type": "boolean",
                "description": "是否在工具内部持续轮询，默认 true；设为 false 时只推进一步。",
            },
            "maxWaitMs": {
                "type": "integer",
                "description": "单次工具调用最长持续轮询时间，默认 600000ms。",
            },
        },
    },
}

STATUS_SCHEMA = {
    "name": "veriagent_status",
    "description": "查看当前 VeriAgent 本地安装状态。",
    "parameters": {
        "type": "object",
        "properties": {},
    },
}

LIST_AGENTS_SCHEMA = {
    "name": "veriagent_list_agents",
    "description": "列出本地已保存的 VeriAgent 智能体材料。",
    "parameters": {
        "type": "object",
        "properties": {},
    },
}

SIGN_SCHEMA = {
    "name": "veriagent_sign",
    "description": "使用本地 VeriAgent 智能体证书生成标准签名对象。",
    "parameters": {
        "type": "object",
        "properties": {
            "eventType": {
                "type": "string",
                "description": "事件类型，如 business_event / tool_call。",
            },
            "action": {
                "type": "string",
                "description": "签名动作语义，如 manual_sign / business_result_sign。",
            },
            "payload": {
                "type": "object",
                "description": "调用方提供的结构化 JSON 载荷。未传或传空对象时，可通过 text 或 filePath 自动生成。",
            },
            "text": {
                "type": "string",
                "description": "待签名文本。payload 缺失时用于自动生成 payload.text；与 filePath 二选一。",
            },
            "filePath": {
                "type": "string",
                "description": "待签名文件路径。payload 缺失时用于自动生成 payload.file，包含 path/name/sizeBytes/sha256；与 text 二选一。",
            },
            "context": {
                "type": "object",
                "description": "追踪上下文，agentId/hostType/sessionId/traceId/target 均只进入 extensions。",
            },
        },
        "required": [],
    },
}

VERIFY_SCHEMA = {
    "name": "veriagent_verify",
    "description": "提交 VeriAgent 标准签名对象到后端验签；未传 signedObject 时可通过 filePath 自动读取旁边的 .signed.json。",
    "parameters": {
        "type": "object",
        "properties": {
            "signedObject": {
                "type": "object",
                "description": "veriagent_sign 返回的标准签名对象。",
            },
            "signedObjectFile": {
                "type": "string",
                "description": "签名文件路径，通常为 <filePath>.signed.json；未传 signedObject 时读取其中的内层 signedObject。",
            },
            "filePath": {
                "type": "string",
                "description": "待验签原文件路径；未传 signedObject/signedObjectFile 时自动读取同目录 <filePath>.signed.json。",
            },
        },
        "required": [],
    },
}
