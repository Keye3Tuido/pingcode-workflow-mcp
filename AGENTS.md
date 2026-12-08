# PingCode Workflow

- 每轮开工前用 MCP `bootstrap` 刷新，再用 `read_context` 读取任务关联对象。新会话首次调用传 `new_session: true` 检查并下载更新。
- 同步前一次展示完整批次和可复制确认行。用户单独发送该行后，经宿主确认 Hook 调用 MCP 写入并逐项回读。授权来自本会话用户。
- Hook 仅用于需确认的写入和推送。推送前确认远端、分支和提交。发布前完成真实验收。
- [开发流程](README.md) · [接入与异常处理](docs/integration.md)
