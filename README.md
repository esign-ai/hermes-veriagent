# VeriAgent Hermes Plugin

VeriAgent 身份认证、证书管理与签名验签能力的 Hermes Agent 原生插件。

## 概述

本插件让 Hermes Agent 框架的用户可以使用 VeriAgent 提供的能力：

- **身份安装** — 通过浏览器授权流程获得本地证书
- **状态查询** — 查看本地与远端的安装状态
- **签名/验签** — 使用本地证书对文本或文件进行签名和验签
- **智能体管理** — 列出和清理本地智能体材料

## 工具

| 工具名 | 参数 | 说明 |
|--------|------|------|
| `veriagent_init` | 无 | 开始或继续会话式安装；未开始时返回授权地址，已授权或进行中时自动持续推进 |
| `veriagent_init_continue` | 无 | 默认在工具内部持续轮询并推进初始化安装状态机，直到终态或达到等待上限 |
| `veriagent_status` | 无 | 查询本地与远端状态 |
| `veriagent_list_agents` | 无 | 列出本地智能体材料 |
| `veriagent_sign` | `agentId`, `text` 或 `filePath` | 使用本地证书签名 |
| `veriagent_verify` | `agentId`, `signature`, `text` 或 `filePath` | 使用本地证书验签 |
