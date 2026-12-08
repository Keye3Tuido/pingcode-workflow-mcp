# PingCode Workflow

- 每轮用 MCP `bootstrap` 刷新，用 `read_context` 读取关联对象。会话首次调用检查更新。先自主查证范围，有证据缺口再问。范围靠推断时，即使把握很高，也要说明依据并请用户确认。持久跟踪或写入需绑定。
- 首次接入、审批设置变化或表单未出现时，用 `probe_approval` 验证对话审批。用 `prepare_changes` 与 `review_changes` 审核并确认整批一次。执行器逐项校验和回读。用 `batch_status` 查回执，异常按接入文档处理。
- 发布前在对话内完成真实验收。
- [开发流程](README.md) · [接入与异常处理](docs/integration.md)
