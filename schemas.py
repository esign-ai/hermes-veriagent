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
    "description": "使用本地 VeriAgent 智能体证书对文本或文件签名。",
    "parameters": {
        "type": "object",
        "properties": {
            "agentId": {
                "type": "string",
                "description": "本地已安装智能体的 agentId。",
            },
            "text": {
                "type": "string",
                "description": "待签名文本，和 filePath 二选一。",
            },
            "filePath": {
                "type": "string",
                "description": "待签名文件路径，和 text 二选一。",
            },
        },
        "required": ["agentId"],
    },
}

VERIFY_SCHEMA = {
    "name": "veriagent_verify",
    "description": "使用本地 VeriAgent 智能体证书对文本或文件验签。",
    "parameters": {
        "type": "object",
        "properties": {
            "agentId": {
                "type": "string",
                "description": "本地已安装智能体的 agentId。",
            },
            "signature": {
                "type": "string",
                "description": "Base64 签名值。",
            },
            "text": {
                "type": "string",
                "description": "待验签文本，和 filePath 二选一。",
            },
            "filePath": {
                "type": "string",
                "description": "待验签文件路径，和 text 二选一。",
            },
        },
        "required": ["agentId", "signature"],
    },
}
