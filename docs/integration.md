# 项目绑定与宿主接入

## 安装

下载 [发布包](https://github.com/Keye3Tuido/pingcode-workflow-mcp/releases) 或克隆项目。分别登记 MCP 和对应宿主的 Hook，然后绑定开发仓库。安装 PingCode 官方 `pc`，以 `pc --version`、`pc doctor` 核对环境，凭据由官方 CLI 保存。

```bash
git clone https://github.com/Keye3Tuido/pingcode-workflow-mcp.git
```

## 绑定一个开发目录

使用 Python 3.10+ 和官方 `pc`，当前脚本适用于 macOS/Linux。通过官方 skill 配置本机登录。把 [AGENTS.md](../AGENTS.md) 的流程合入开发仓库自己的 `AGENTS.md`。复制 [binding.json](../examples/binding.json)，替换项目、空间、产品和测试库 ID，再从需要绑定的仓库根目录执行。

```bash
python3 /absolute/path/pingcode-workflow-mcp/scripts/workflow.py --session setup bind /path/to/binding.json
```

- `watch` 跟踪指定对象。`lists` 跟踪已绑定父范围的列表首屏。`comments` 跟踪已核实内部 ID 的评论首屏。`contexts` 为一个开发任务绑定工作项、需求、发布、Wiki、测试等对象。`targets` 是允许更新或评论的已核实内部 ID。`parents` 是允许创建的父范围 ID。`state_plans` 按 `资源:父范围ID:类型ID` 绑定状态方案，Ship 需求的类型位置用 `default`。
- 绑定保存在用户的本机状态目录。子目录继承最近的绑定。独立工作树可绑定同一组 PingCode 资源。成员在各自机器使用自身凭据与绑定，团队通过 PingCode 共享内容。
- 开工前检查监视清单的变更。首次观察建立基线，会话间沿用项目快照。单轮最多跟踪 12 个对象或范围，每批并发读取 6 个。监视刷新每次 API 调用最多等待 12 秒，主动读取最多等待 30 秒，附件查询最多等待 60 秒。超时会回报具体范围。列表自动检测首屏，可用 `list --page N` 深入核查。
- 正文和评论可能出现在本地待确认计划中。状态目录应由当前账号独占，按团队的数据保留规则管理。例程不会把正文注入 Hook 上下文，Hook 仅返回资源标识、变更状态和批次标识。

## 安装并核验 Hook

```bash
python3 /absolute/path/pingcode-workflow-mcp/scripts/install_hooks.py codex
python3 /absolute/path/pingcode-workflow-mcp/scripts/install_hooks.py claude-code
```

按所用宿主选一条。用 `--preview` 查看事件与目标文件，或用 `--hook-config` 指定配置。安装器备份变化前的配置并保留既有 Hook。运行代码固定在带摘要的版本目录。工作流自身升级后重新登记，官方 PingCode skill 文档独立更新。更换本机 CLI 后用帮助和测试验证命令兼容性。

按宿主要求启用并信任后，打开一个新会话，通过宿主终端工具运行 `echo pingcode-workflow-probe` 验证拒绝提示，再验证正常本地命令和已绑定项目的只读刷新。安装和信任属于不同步骤。

Codex 的 `UserPromptSubmit` 只登记匹配当前批次的确认行，覆盖工具包装层未传递单独 `PreToolUse` 事件的 MCP 调用。MCP 执行前重新核对宿主会话的最新用户消息。Codex 和 Claude Code 的 `PreToolUse` 继续校验原生工具事件并保护推送入口。执行器逐项核实签名、顺序、已确认内容和有效期。

推送前展示 Git 远端、目标分支和完整提交 ID。使用独立命令 `git push <远端名> <完整提交ID>:refs/heads/<分支>`，并请用户回复写前检查给出的确认行。发布前用真实测试对象验收读取、确认、写入和回执。Git 提交沿用宿主及项目的待办验收流程。

会话内确认依赖宿主提供会话记录。MCP 能读却提示批次缺少确认时，检查写入相关 Hook 是否已登记并受信任。更新后使用重新加载服务的会话。宿主缺少可核实的会话记录时，写入会被拦截。

Hook 静态检查只覆盖宿主暴露的工具调用。动态脚本、浏览器、其他网络通道和同一账号手动运行的程序属于其覆盖范围之外。团队需要全局强制审批时，应将 PingCode 写凭据放在独立受控服务，由该服务处理审批与写入。

其他 Agent 可使用标准 MCP、资源绑定、读取和预览。没有 Hook 时，在项目指导中要求会话开始和每轮工作前调用 `bootstrap`。Agent 用 `--host generic` 准备变更，用户在自己的终端运行 `review`，查看并确认同一批次。接入宿主的可信用户消息与工具前置事件后，即可在会话内确认。Windows 需实现相应的进程间锁。

## 在会话内使用

### MCP

安装 `uv` 后，将同一脚本登记到所用宿主的本地 MCP。使用服务名 `pingcode_workflow_mcp`，它参与宿主 Hook 对写入入口的识别。

```bash
codex mcp add pingcode_workflow_mcp -- uv run --script /absolute/path/pingcode-workflow-mcp/scripts/server.py
claude mcp add --scope user pingcode_workflow_mcp -- uv run --script /absolute/path/pingcode-workflow-mcp/scripts/server.py
```

若宿主的工具时限短于服务端时限，可为 MCP 查询预留最多 5 分钟，供多批并发查询完成。Codex 在该服务的配置段设置 `tool_timeout_sec = 300`。Claude Code 的宿主设置使用毫秒，可设置 `MCP_TOOL_TIMEOUT=300000`。

| 工具 | 用法 |
| --- | --- |
| `bootstrap` | 恢复监视变化和批次状态，可选加载命名对象组。每个新会话首次调用传 `new_session: true`。复用同会话 5 秒内成功刷新的结果 |
| `read_context` | 并行读取命名对象组、明确 ID 和一层关联，默认返回摘要。可选 `relations: true` 查询官方跨资源关联首屏 |
| `read_resource` | 按 ID 或指定父范围读取完整内容、分页和评论。用 `attachments` 分页列附件，用 `attachment` 加 `attachment_id` 读取详情。评论附件可提供 `comment_id` |
| `prepare_changes` | 将本次所有必要变更打包为一个预览。返回 `confirmation_markdown` 供用户复制 |
| `apply_changes` | 核实会话确认后执行一次，每项写入均经过写前校验 |
| `batch_status`、`reconcile_batch` | 查逐项回执，或通过远端读取确认结果未知的动作 |
| `check_for_updates` | 主动检查发布源并下载经校验的新版 |
| `authorization_guide` | 按读取范围和写入动作生成令牌勾选清单及可打开的授权入口 |

同一任务只准备一份预览。将实际变更逐项列清，然后直接附上工具返回的复制块。用户仅确认其中一部分时，生成只含该部分的新批次。已授权动作依次执行，故障时停止后续写入，显示未尝试目标。更新前从上一版生成的待确认批次需要重新预览。

创建和清理测试工作项可放在同一批次。第一项为 `kind: workitem`、`action: create`，第二项为 `kind: workitem`、`action: delete_created`，其 `data` 为空对象。执行器回读确认创建结果后，才会按返回的 ID 删除，并回读验证删除结果。

附件详情返回 PingCode 提供的文件信息及下载地址。需要查看或下载文件时，可打开该地址。

### 命令行

从安装目录调用 `workflow.py`，指定绑定根目录、真实宿主名和会话 ID。读写入口共用下列全局选项。

```text
workflow.py --root <root> --host <host> --session <session> refresh
workflow.py --root <root> --host <host> --session <session> get wiki-content <page-id>
workflow.py --root <root> --host <host> --session <session> list testcase <library-id> --page 1
workflow.py --root <root> --host <host> --session <session> comments workitem <item-id> --page 1
workflow.py --root <root> --host <host> --session <session> prepare payload.json
workflow.py --root <root> --host <host> --session <session> apply <batch-id>
workflow.py --root <root> --host <host> --session <session> reconcile <batch-id>
workflow.py --root <root> --host <host> --session <session> status
workflow.py --root <root> --host generic --session <session> review <batch-id>
```

`payload.json` 是单个动作或动作数组。使用临时文件，并在准备后清理。更新和评论使用已核实的实际内部 ID。

```json
[
  {"kind":"workitem","action":"update","id":"verified-item-id","data":{"state_id":"verified-review-id"}},
  {"kind":"workitem","action":"comment","id":"verified-item-id","data":{"content":"PR 已待评审。关键测试通过，证据见 PR 检查记录。"}}
]
```

用户在当前会话发送 `确认 PingCode <批次ID> <摘要前12位>`。确认绑定租户配置、目标、原值、新值、宿主、会话，30 分钟内只可消费一次。批次含多个写动作时，用户确认完整预览内的全部动作。前序动作失败或待核对时停止后续动作。计划过期、范围或内容变化时重新预览并获取确认。记录显示 `sending` 时优先核对远端，避免重复创建或发评论。

写前回读能发现预览后已发生的字段变化。回读与写入是两次 API 调用，两次调用之间的远端编辑仍可能发生。同一本机绑定的执行批次串行处理。

## 模拟联调

```bash
uv run --with 'mcp==1.26.0' --with 'pydantic-settings==2.13.1' python -B -m unittest discover -s tests -v
```

联调测试通过真正的 MCP stdio 客户端调用服务，用隔离的 `pc` 测试替身提供对象和 HTTP 故障。测试检查四种业务对象的一次确认、缺失 Hook、跨会话、重复执行与写入后响应丢失。配置注册后另用宿主自带的 Hook 状态或探针核验实际托管运行。

## Skill 更新

发布者提供 GitHub Release，标签使用 `vX.Y.Z`，资产名为 `pingcode-workflow-mcp.zip`。资产使用 ZIP，顶层目录为 `pingcode-workflow-mcp/`，包含同版 `VERSION` 和 MCP 文件。GitHub 提供资产的 SHA-256。

```bash
python3 /absolute/path/pingcode-workflow-mcp/scripts/updates.py configure owner/repository
python3 /absolute/path/pingcode-workflow-mcp/scripts/updates.py check
```

由项目 `AGENTS.md` 指导各宿主在会话首次调用 `bootstrap(new_session: true)` 时检查并下载。所有宿主均可随时调用 `check_for_updates`。已校验的新版放在本机状态目录的 `downloads/`，回执包含版本和包路径。网络错误、摘要不符或 ZIP 结构异常时会报告原因。安装新版时替换部署目录并重新登记 Hook。[默认更新源](https://github.com/Keye3Tuido/pingcode-workflow-mcp)

[Codex Hooks](https://developers.openai.com/codex/hooks) · [Claude Code Hooks](https://code.claude.com/docs/en/hooks) · [官方 PingCode skills](https://github.com/pingcode-org/pingcode-skills)
