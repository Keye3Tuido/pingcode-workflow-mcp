# PingCode Workflow

- 每轮用 MCP `bootstrap` 刷新，用 `read_context` 读取关联对象。会话首次调用检查更新。先自主查证范围，有证据缺口再问。范围靠推断时，即使把握很高，也要说明依据并请用户确认。持久跟踪或写入需绑定。
- 同步前一次展示完整批次和可复制确认行。用户单独发送该行后，经宿主确认 Hook 调用 MCP 写入并逐项回读。绑定或权限报错时走接入指引，所有 PingCode 写入仍需确认。
- Hook 仅用于 PingCode 内容写入。发布前完成真实验收。
- [开发流程](README.md) · [接入与异常处理](docs/integration.md)
