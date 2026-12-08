# 项目绑定与宿主接入

## 安装

下载发布包或克隆项目，安装 `uv` 和 PingCode 官方 `pc`。凭据由官方 CLI 保存。 [GitHub Releases](https://github.com/Keye3Tuido/pingcode-workflow-mcp/releases)

```bash
git clone https://github.com/Keye3Tuido/pingcode-workflow-mcp.git
```

在任意支持本地 stdio MCP 的客户端登记下列服务。使用客户端设置支持的格式填写 `command` 和 `args`。

```json
{
  "mcpServers": {
    "pingcode_workflow_mcp": {
      "command": "uv",
      "args": ["run", "--script", "/absolute/path/pingcode-workflow-mcp/scripts/server.py"]
    }
  }
}
```

项目工具使用本地 `project` 绝对路径和客户端可稳定提供的 `session_id`。服务按仓库保存共享审批批次。写入时，客户端需支持标准 MCP 表单 `elicitation/create`，并把表单交给当前用户。确认客户端的审批设置要求用户本人核对后，在该 MCP 服务的环境配置中设置 `PINGCODE_WORKFLOW_TRUST_HOST_APPROVAL=1`，然后重新连接。首次接入或变更审批设置后，在实际使用的对话里调用 `probe_approval` 验证表单往返。 [MCP 表单规范](https://modelcontextprotocol.io/specification/2025-11-25/client/elicitation)

## 绑定一个开发目录

使用 Python 3.10+ 和官方 `pc`，当前脚本适用于 macOS/Linux。通过官方 skill 配置本机登录。把 [AGENTS.md](../AGENTS.md) 的流程合入开发仓库自己的 `AGENTS.md`。复制 [binding.json](../examples/binding.json)，替换项目、空间、产品和测试库 ID，再从需要绑定的仓库根目录执行。

```bash
python3 /absolute/path/pingcode-workflow-mcp/scripts/workflow.py bind /path/to/binding.json
```

- `watch` 跟踪指定对象。`lists` 跟踪已绑定父范围的列表首屏。`comments` 跟踪已核实内部 ID 的评论首屏。`contexts` 为一个开发任务绑定工作项、需求、发布、Wiki、测试等对象。`targets` 是允许更新或评论的已核实内部 ID。`parents` 是允许创建的父范围 ID。`state_plans` 按 `资源:父范围ID:类型ID` 绑定状态方案，Ship 需求的类型位置用 `default`。
- 绑定把一个本地开发仓库和需要跟踪或同步的 PingCode 资源对应起来，配置保存在用户的本机状态目录，所有本机 Agent 共用。首次从 Git 子目录进入时，MCP 会提示绑定当前工作树根目录。已有绑定时，子目录继承最近的绑定，预览和写入使用同一个根目录。独立工作树可绑定同一组 PingCode 资源。成员在各自机器使用自身凭据与绑定，团队通过 PingCode 共享内容。
- 若 `bootstrap` 返回 `unbound`，可用 `discovery` 中的本地线索、任务资料和 PingCode 只读结果自主查证范围。先自行查证，再请用户补足具体的证据缺口。范围仍靠推断时，即使把握很高，也要简述候选范围和依据，取得确认后再据此推进。
- 临时读取沿用官方 CLI 保存的 API 地址和登录。需要持久跟踪、命名对象组或写入时，按回执中的示例和命令把已核实的资源保存为本地绑定，再调用 `bootstrap`。若读取或写入返回 HTTP 403，按 `authorization_guide` 核对令牌范围和目标资源角色。需要团队共享的 Wiki 应绑定团队成员有权限访问的空间。
- 开工前检查监视清单的变更。首次观察建立基线，会话间沿用项目快照。单轮最多跟踪 12 个对象或范围，每批并发读取 6 个。监视刷新每次 API 调用最多等待 12 秒，主动读取最多等待 30 秒，附件查询最多等待 60 秒。超时会回报具体范围。列表自动检测首屏，可用 `list --page N` 深入核查。
- 正文和评论可能出现在本地待确认计划中。状态目录应由当前账号独占，按团队的数据保留规则管理。例程不会把正文注入 Hook 上下文，Hook 仅返回资源标识、变更状态和批次标识。

## 在会话内使用

可在客户端为 MCP 工具预留至少 5 分钟，供多批查询或审批后的逐项写入与回读完成。若工具超时，先查询回执确认实际结果。

| 工具 | 用法 |
| --- | --- |
| `bootstrap` | 恢复监视变化和批次状态，可选加载命名对象组。服务首次遇到该会话时自动检查更新。复用同一项目 5 秒内成功刷新的结果 |
| `probe_approval` | 用当前 `session_id` 验证对话表单。用户在表单中粘贴检查行。检查行仅用于诊断，工具只访问 MCP 连接 |
| `read_context` | 并行读取命名对象组、明确 ID 和一层关联。摘要包含对象所属项目、产品、空间或测试库的已知 ID。可选 `relations: true` 查询官方跨资源关联首屏 |
| `read_resource` | 按 ID 或指定父范围读取完整内容、分页和评论。用 `kind: project` 和 `action: list` 分页查项目，可传 `keywords`，列表包含归档项目。用 `attachments` 分页列附件，用 `attachment` 加 `attachment_id` 读取详情。评论附件可提供 `comment_id` |
| `prepare_changes` | 生成按仓库共享的批次预览和可复制确认行 |
| `review_changes` | 在可信宿主的对话框中展示整批预览并取得用户确认，随后写入和回读 |
| `batch_status`、`reconcile_batch` | 查逐项回执，或通过远端读取确认结果未知的动作 |
| `check_for_updates` | 主动检查发布源并下载经校验的新版 |
| `authorization_guide` | 按读取范围和写入动作生成令牌勾选清单及可打开的授权入口 |

`bootstrap.approval_dialog` 中的 `trusted` 和 `form_advertised` 分别表示服务已开启审批及客户端声明支持表单。`status` 记录当前连接与会话的最近回包。`not_checked` 表示还未观察到回包，`verified` 表示已收到正确确认行。换连接后重新建立观察。日常写入直接审核整批，审批探测仅用于初次接入、审批设置变更和异常排查。

同一任务只准备一份预览。用 `review_changes` 展示整批变更。用户在表单中核对并输入确认行后，工具直接返回逐项回执。用户仅批准其中一部分时，生成只含该部分的新批次。已授权动作依次执行，故障时停止后续写入并列出未尝试目标。

审批失败时，查看工具返回的 `status` 或 `approval_dialog`。`disabled` 需核对服务的审批设置，`unsupported` 需使用能显示 MCP 表单的客户端。`decline` 或 `cancel` 可能来自用户，也可能来自客户端策略。若用户未看到表单，检查客户端是否允许在当前对话中弹出 MCP 表单，调整设置后再调用 `probe_approval`。`host_error` 表示客户端返回协议错误，`timed_out` 表示探测超时，`automatic_response` 表示客户端标记为自动审核，`invalid_response` 表示确认行缺失或不符。审批失败时批次保持待确认。已有批次先查 `batch_status`，用户拒绝或取消后停止弹窗。

写入返回 HTTP 400、401 或 403 时，回执标记为 `rejected`。回执包含 HTTP 状态，并在 PingCode 提供可用 JSON 错误信息时记录错误码、请求 ID 和经过筛选的错误消息。回读已发送的动作后，仍有未执行动作的批次标记为 `partial`。如果进程在发送请求前中断，`reconcile_batch` 会标记为 `interrupted`，并将该动作列回 `unattempted`。两种批次都显示在同一会话的 `bootstrap.pending` 中。核对 `receipts` 和 `unattempted`，普通批次需要为剩余动作重新预览和确认。

创建或更新测试用例时，按 PingCode 用例 API 将 `steps` 作为完整数组提交。省略整个字段会保留原步骤，显式提交空数组表示清空。预览前检查步骤字段名称及类型、重复 ID 和分组引用，省略空的 `group_id` 和 `expected_value`。写前比较和写后回读均将这两个字段的缺失与空值视为等价，同时校验实际分组和步骤顺序。写入成功后若回读返回 HTTP 错误，`sent` 回执也会保留可用诊断，可用 `reconcile_batch` 重新回读。

创建或评论请求可能送达但回执丢失。没有远端回执 ID 时，`reconcile_batch` 保留 `unknown` 并提示先核对远端记录，避免重复创建或发评论。

创建和清理测试工作项可放在同一批次。第一项为 `kind: workitem`、`action: create`，第二项为 `kind: workitem`、`action: delete_created`，其 `data` 为空对象。执行器回读确认创建结果后，才会按返回的 ID 删除，并回读验证删除结果。

个人私有 Wiki 空间演练使用 `kind: wiki-space`。`create` 需要 `name`、`identifier`、`scope_type: user` 和 `visibility: private`。`delete_created` 紧跟创建，`data` 为空对象，由执行器使用已回读验证的新 ID。可在同一批次先用 `delete` 清理一处旧空间，填写 `targets.wiki-space` 中的内部 ID，`data` 为空对象。空间必须仅属主可访问，页面为空或只有未编辑的默认首页。首页正文须与已核实的 PingCode 欢迎模板一致，未知模板或自定义正文会停止清理。确认前预览首页信息，删除前重新检查空间、页面和正文。任一步失败后暂停后续动作，回执标明已执行和未尝试的动作。HTTP 403 时先核对授权和目标角色，修复后为剩余动作准备新批次。

空间删除后，详情可能返回 `HTTP 400 / 100901` 或 `404`。此时查询包含已删除项的个人空间列表，只有同一 ID 的 `is_deleted` 为 `1` 才确认删除。演练批次中断后先用 `reconcile_batch` 核对。原批次仍有效、已执行动作均已验证且剩余动作尚未发送时，用 `review_changes` 在对话内确认剩余动作。每步都经过写前检查，清理使用同批次已回读的新对象 ID。

附件详情返回 PingCode 提供的文件信息及下载地址。需要查看或下载文件时，可打开该地址。

用户在审核入口输入 `确认 PingCode <批次ID> <摘要前12位>`。确认关联本地仓库、租户配置、目标、原值和新值，有效期 30 分钟。同一仓库的 Agent 都可按批次 ID 查看回执。前序动作失败或待核对时停止后续动作。计划过期、范围或内容变化时重新预览并获取确认。记录显示 `sending` 时优先核对远端，避免重复创建或发评论。

写前回读能发现预览后已发生的字段变化。回读与写入是两次 API 调用，两次调用之间的远端编辑仍可能发生。同一本机绑定的执行批次串行处理。

## 模拟联调

```bash
uv run --with 'mcp==1.26.0' --with 'pydantic-settings==2.13.1' python -B -m unittest discover -s tests -v
```

联调测试通过真正的 MCP stdio 客户端调用服务，用隔离的 `pc` 测试替身提供对象和 HTTP 故障。测试覆盖客户端声明支持但拒绝表单、协议错误、自动回包、会话隔离、多对象一次确认、跨会话读取回执、重复执行和写入后响应丢失。发布前先在验收对话运行 `probe_approval`，再用隔离对象实际核验确认、写入和回执。

## Skill 更新

发布者提供 GitHub Release，标签使用 `vX.Y.Z`，资产名为 `pingcode-workflow-mcp.zip`。ZIP 须包含顶层目录 `pingcode-workflow-mcp/`、同版 `VERSION`、MCP 文件、接入与权限文档，以及 `examples/binding.json`。GitHub 提供资产的 SHA-256。

```bash
python3 /absolute/path/pingcode-workflow-mcp/scripts/updates.py configure owner/repository
python3 /absolute/path/pingcode-workflow-mcp/scripts/updates.py check
```

会话首次调用 `bootstrap` 时自动检查并下载。所有宿主均可随时调用 `check_for_updates`，同一服务进程内下次 `bootstrap` 会显示手动检查的结果。GitHub 匿名请求达到上限时，更新器可用本机已登录的 `gh` 查询发布信息。仍受限时会报告 GitHub 提供的可重试时间。已校验的新版放在本机状态目录的 `downloads/`。安装新版时替换部署目录并重新连接 MCP。 [默认更新源](https://github.com/Keye3Tuido/pingcode-workflow-mcp)

从 v0.4.x 升级到 v0.5.0 时，从 Releases 下载安装包。停用客户端中此前登记的 PingCode Workflow Hook，重新连接 MCP，待确认的变更在新版里重新预览。 [GitHub Releases](https://github.com/Keye3Tuido/pingcode-workflow-mcp/releases)

[官方 PingCode skills](https://github.com/pingcode-org/pingcode-skills)
