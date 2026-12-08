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
- 绑定把一个本地开发仓库和需要跟踪或同步的 PingCode 资源对应起来，配置保存在用户的本机状态目录，所有本机 Agent 共用。首次从 Git 子目录进入时，MCP 会提示绑定当前工作树根目录。已有绑定时，子目录继承最近的绑定，预览和写入 Hook 使用同一个根目录。独立工作树可绑定同一组 PingCode 资源。成员在各自机器使用自身凭据与绑定，团队通过 PingCode 共享内容。
- 若 `bootstrap` 返回 `unbound`，可用 `discovery` 中的本地线索、任务资料和 PingCode 只读结果自主查证范围。先自行查证，再请用户补足具体的证据缺口。范围仍靠推断时，即使把握很高，也要简述候选范围和依据，取得确认后再据此推进。
- 临时读取沿用官方 CLI 保存的 API 地址和登录。需要持久跟踪、命名对象组或写入时，按回执中的示例和命令把已核实的资源保存为本地绑定，再调用 `bootstrap`。若读取或写入返回 HTTP 403，按 `authorization_guide` 核对令牌范围和目标资源角色。需要团队共享的 Wiki 应绑定团队成员有权限访问的空间。
- 开工前检查监视清单的变更。首次观察建立基线，会话间沿用项目快照。单轮最多跟踪 12 个对象或范围，每批并发读取 6 个。监视刷新每次 API 调用最多等待 12 秒，主动读取最多等待 30 秒，附件查询最多等待 60 秒。超时会回报具体范围。列表自动检测首屏，可用 `list --page N` 深入核查。
- 正文和评论可能出现在本地待确认计划中。状态目录应由当前账号独占，按团队的数据保留规则管理。例程不会把正文注入 Hook 上下文，Hook 仅返回资源标识、变更状态和批次标识。

## 安装并核验 Hook

```bash
python3 /absolute/path/pingcode-workflow-mcp/scripts/install_hooks.py codex
python3 /absolute/path/pingcode-workflow-mcp/scripts/install_hooks.py claude-code
```

按所用宿主选一条。用 `--preview` 查看事件与目标文件，或用 `--hook-config` 指定配置。安装器备份变化前的配置并保留既有 Hook。运行代码固定在带摘要的版本目录。工作流自身升级后重新登记，官方 PingCode skill 文档独立更新。更换本机 CLI 后用帮助和测试验证命令兼容性。

加上 `--status` 可只读检查登记状态。事件显示 `current` 表示登记和固定副本均与当前源码一致，`stale` 表示已有登记需要刷新，`missing` 表示对应事件尚未登记。宿主信任状态通过下一步的探测确认。

按宿主要求启用并信任后，在新会话通过 `bootstrap` 和 `read_context` 验证只读刷新。用隔离测试批次在会话里核对审批、写入和回执。安装和信任属于不同步骤。

`approval="session"` 是既有集成的兼容入口。Codex 的 `UserPromptSubmit` 登记同会话批次的确认行，MCP 执行前核对宿主会话最新的用户消息。Codex 和 Claude Code 的 `PreToolUse` 校验此类写入工具事件。Codex 会核对会话记录的文件头及最新分段，支持跨日期目录。最新分段有其他用户消息、缺少确认或归属无法核实时，写入会被拦截。两种审批方式共用执行器的逐项写前检查。

发布前用真实测试对象验收读取、确认、写入和回执。Git 提交、推送和 GitHub Release 沿用项目自身的交付流程。

兼容入口依赖宿主提供会话记录。MCP 能读却提示兼容批次缺少确认时，检查写入相关 Hook 是否已登记并受信任。更新后使用重新加载服务的会话。

Hook 静态检查只覆盖宿主暴露的工具调用。动态脚本、浏览器、其他网络通道和同一账号手动运行的程序属于其覆盖范围之外。团队需要全局强制审批时，应将 PingCode 写凭据放在独立受控服务，由该服务处理审批与写入。

所有 Agent 共用用户审核入口。`approval="user"` 批次按仓库保存，可在提供 MCP 表单的可信宿主中使用 `review_changes`。仅对已核实把表单交给当前用户的本机宿主，在 MCP 服务配置中设置 `PINGCODE_WORKFLOW_TRUST_HOST_APPROVAL=1`。`bootstrap.approval_dialog` 显示服务配置和客户端表单能力是否齐备。用户在对话框核对完整批次并粘贴确认行，服务器处理同一次表单响应后直接执行。关闭、拒绝、自动审核响应或确认行不匹配时，批次保留待确认。宿主缺少表单时可用已登记的同会话 Hook 路径。两种能力都缺失时，MCP 仍可读取和预览。

## 在会话内使用

### MCP

安装 `uv` 后，将同一脚本登记到所用宿主的本地 MCP。使用服务名 `pingcode_workflow_mcp`，它参与宿主 Hook 对写入入口的识别。

```bash
codex mcp add pingcode_workflow_mcp -- uv run --script /absolute/path/pingcode-workflow-mcp/scripts/server.py
claude mcp add --scope user pingcode_workflow_mcp -- uv run --script /absolute/path/pingcode-workflow-mcp/scripts/server.py
```

若宿主的工具时限短于服务端时限，可为 MCP 查询预留最多 5 分钟，供多批并发查询完成。Codex 在该服务的配置段设置 `tool_timeout_sec = 300`。Claude Code 的宿主设置使用毫秒，可设置 `MCP_TOOL_TIMEOUT=300000`。大批次审批完成后还需给逐项写入与回读留出时间。若工具超时，先查询回执确认实际结果。

| 工具 | 用法 |
| --- | --- |
| `bootstrap` | 恢复监视变化和批次状态，可选加载命名对象组。服务首次遇到该会话时自动检查更新。复用同会话 5 秒内成功刷新的结果 |
| `read_context` | 并行读取命名对象组、明确 ID 和一层关联。摘要包含对象所属项目、产品、空间或测试库的已知 ID。可选 `relations: true` 查询官方跨资源关联首屏 |
| `read_resource` | 按 ID 或指定父范围读取完整内容、分页和评论。用 `kind: project` 和 `action: list` 分页查项目，可传 `keywords`，列表包含归档项目。用 `attachments` 分页列附件，用 `attachment` 加 `attachment_id` 读取详情。评论附件可提供 `comment_id` |
| `prepare_changes` | 用 `approval="user"` 生成跨会话批次预览和可复制确认行 |
| `review_changes` | 在可信宿主的对话框中展示整批预览并取得用户确认，随后写入和回读 |
| `apply_changes` | 为旧客户端执行 `approval="session"` 批次 |
| `batch_status`、`reconcile_batch` | 查逐项回执，或通过远端读取确认结果未知的动作 |
| `check_for_updates` | 主动检查发布源并下载经校验的新版 |
| `authorization_guide` | 按读取范围和写入动作生成令牌勾选清单及可打开的授权入口 |

同一任务只准备一份预览。用 `review_changes` 展示整批变更。用户在对话框中核对并输入确认行后，工具直接返回逐项回执。兼容模式下在聊天中逐项列清并附上 `confirmation_markdown`。用户仅批准其中一部分时，生成只含该部分的新批次。已授权动作依次执行，故障时停止后续写入并列出未尝试目标。

写入返回 HTTP 400、401 或 403 时，回执标记为 `rejected`。回执包含 HTTP 状态，并在 PingCode 提供可用 JSON 错误信息时记录错误码、请求 ID 和经过筛选的错误消息。回读已发送的动作后，仍有未执行动作的批次标记为 `partial`。如果进程在发送请求前中断，`reconcile_batch` 会标记为 `interrupted`，并将该动作列回 `unattempted`。两种批次都显示在同一会话的 `bootstrap.pending` 中。核对 `receipts` 和 `unattempted`，普通批次需要为剩余动作重新预览和确认。

创建或更新测试用例时，按 PingCode 用例 API 将 `steps` 作为完整数组提交。省略整个字段会保留原步骤，显式提交空数组表示清空。预览前检查步骤字段名称及类型、重复 ID 和分组引用，省略空的 `group_id` 和 `expected_value`。写前比较和写后回读均将这两个字段的缺失与空值视为等价，同时校验实际分组和步骤顺序。写入成功后若回读返回 HTTP 错误，`sent` 回执也会保留可用诊断，可用 `reconcile_batch` 重新回读。

创建或评论请求可能送达但回执丢失。没有远端回执 ID 时，`reconcile_batch` 保留 `unknown` 并提示先核对远端记录，避免重复创建或发评论。

创建和清理测试工作项可放在同一批次。第一项为 `kind: workitem`、`action: create`，第二项为 `kind: workitem`、`action: delete_created`，其 `data` 为空对象。执行器回读确认创建结果后，才会按返回的 ID 删除，并回读验证删除结果。

个人私有 Wiki 空间演练使用 `kind: wiki-space`。`create` 需要 `name`、`identifier`、`scope_type: user` 和 `visibility: private`。`delete_created` 紧跟创建，`data` 为空对象，由执行器使用已回读验证的新 ID。可在同一批次先用 `delete` 清理一处旧空间，填写 `targets.wiki-space` 中的内部 ID，`data` 为空对象。空间必须仅属主可访问，页面为空或只有未编辑的默认首页。首页正文须与已核实的 PingCode 欢迎模板一致，未知模板或自定义正文会停止清理。确认前预览首页信息，删除前重新检查空间、页面和正文。任一步失败后暂停后续动作，回执标明已执行和未尝试的动作。HTTP 403 时先核对授权和目标角色，修复后为剩余动作准备新批次。

空间删除后，详情可能返回 `HTTP 400 / 100901` 或 `404`。此时查询包含已删除项的个人空间列表，只有同一 ID 的 `is_deleted` 为 `1` 才确认删除。演练批次中断后先用 `reconcile_batch` 核对。原批次仍有效、已执行动作均已验证且剩余动作尚未发送时，用 `review_changes` 在对话内确认剩余动作。兼容批次仍可在原会话用 `apply_changes` 执行剩余动作。每步都经过写前检查，清理使用同批次已回读的新对象 ID。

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

用户在审核入口输入 `确认 PingCode <批次ID> <摘要前12位>`。确认关联本地仓库、租户配置、目标、原值和新值，有效期 30 分钟。同一仓库的 Agent 都可按批次 ID 查看回执。前序动作失败或待核对时停止后续动作。计划过期、范围或内容变化时重新预览并获取确认。记录显示 `sending` 时优先核对远端，避免重复创建或发评论。旧客户端省略 `approval` 时沿用会话审批。

写前回读能发现预览后已发生的字段变化。回读与写入是两次 API 调用，两次调用之间的远端编辑仍可能发生。同一本机绑定的执行批次串行处理。

## 模拟联调

```bash
uv run --with 'mcp==1.26.0' --with 'pydantic-settings==2.13.1' python -B -m unittest discover -s tests -v
```

联调测试通过真正的 MCP stdio 客户端调用服务，用隔离的 `pc` 测试替身提供对象和 HTTP 故障。测试检查四种业务对象的一次确认、缺失 Hook、跨会话、重复执行与写入后响应丢失。配置注册后另用宿主自带的 Hook 状态或探针核验实际托管运行。

## Skill 更新

发布者提供 GitHub Release，标签使用 `vX.Y.Z`，资产名为 `pingcode-workflow-mcp.zip`。ZIP 须包含顶层目录 `pingcode-workflow-mcp/`、同版 `VERSION`、MCP 文件、接入与权限文档，以及 `examples/binding.json`。GitHub 提供资产的 SHA-256。

```bash
python3 /absolute/path/pingcode-workflow-mcp/scripts/updates.py configure owner/repository
python3 /absolute/path/pingcode-workflow-mcp/scripts/updates.py check
```

会话首次调用 `bootstrap` 时自动检查并下载。所有宿主均可随时调用 `check_for_updates`，同一服务进程内下次 `bootstrap` 会显示手动检查的结果。GitHub 匿名请求达到上限时，更新器可用本机已登录的 `gh` 查询发布信息。仍受限时会报告 GitHub 提供的可重试时间。已校验的新版放在本机状态目录的 `downloads/`。安装新版时替换部署目录并重新登记 Hook。[默认更新源](https://github.com/Keye3Tuido/pingcode-workflow-mcp)

[Codex Hooks](https://developers.openai.com/codex/hooks) · [Claude Code Hooks](https://code.claude.com/docs/en/hooks) · [官方 PingCode skills](https://github.com/pingcode-org/pingcode-skills)
