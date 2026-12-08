# PingCode Workflow

- 每轮用 MCP `bootstrap` 刷新，用 `read_context` 读取关联对象。会话首次调用检查更新。先自主查证范围，有证据缺口再问。范围靠推断时，即使把握很高，也要说明依据并请用户确认。持久跟踪或写入需绑定。
- 同步在对话内展示完整批次并确认一次。优先用 `prepare_changes(approval="user")` 与 `review_changes`，兼容宿主用同会话确认 Hook。用 `batch_status` 查逐项回执。接入或权限报错按文档处理。
- Hook 仅用于 PingCode 内容写入。发布前完成真实验收。
- [开发流程](README.md) · [接入与异常处理](docs/integration.md)
