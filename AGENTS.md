# PingCode Workflow

- 每轮用 MCP `bootstrap` 刷新，用 `read_context` 读取关联对象。会话首次调用检查更新。先自主查证范围，有证据缺口再问。范围靠推断时，即使把握很高，也要说明依据并请用户确认。持久跟踪或写入需绑定。
- 写入先用 `prepare_changes` 展示整批改动，以批次 ID 作为对话中的批次引用，再用 `review_changes` 提交一次 MCP 审批表单。宿主决定如何批准。执行器逐项校验和回读，用 `batch_status` 查回执。
- 发布前在对话内完成真实验收。
- [开发流程](README.md) · [接入与异常处理](docs/integration.md)
