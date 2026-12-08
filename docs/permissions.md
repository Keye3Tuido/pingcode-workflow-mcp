# API 权限与操作范围

按实际启用的模块在个人访问令牌中分别勾选读、写和配置读取。账号角色和项目、产品、空间或测试库的访问权仍会限制生效范围。先用小范围只读令牌验证，再增加所需写权限。[个人访问令牌](https://developer.pingcode.com/restapi/pingcode/usePersonalUserToken)

初次使用和遇到 HTTP 401 或 403 时，可调用 MCP `authorization_guide`。填入当前 PingCode 工作区网址以获取「帐号设置 → 访问令牌」入口。提供 `read_kinds`、`changes` 和已有 `granted_scopes` 可按本次操作列出缺少的权限，只提交 scope 名称。用户要求打开授权时传入 `open_page: true`。支持 MCP URL 弹窗的宿主会显示权限清单并请求打开页面，其余宿主直接显示链接及清单。用户在 PingCode 页面创建或补充权限，再在自己的终端用 `pc login` 保存令牌。

创建 Wiki 页面前先核对空间归属、可见性和成员。团队同步应绑定团队成员可访问的空间。创建组织空间返回 HTTP 403 时，由空间管理员核对创建权限并提供空间 ID。保留该错误并暂停写入，避免把团队内容写入个人空间。

| 模块 | 读取 scope | 有确认时申请的写入 scope | 本执行器的写入 |
| --- | --- | --- | --- |
| PJM 项目 | `pcp:read:pjm:project` | — | 项目概况、成员可作为上下文 |
| PJM 工作项 | `pcp:read:pjm:workitem` | `pcp:write:pjm:workitem` | 新建、更新常用字段和发布关联、增加评论 |
| PJM 迭代 | `pcp:read:pjm:sprint` | `pcp:write:pjm:sprint` | 更新名称、说明和状态 |
| PJM 发布 | `pcp:read:pjm:release` | `pcp:write:pjm:release` | 更新发布名称和实际阶段，阶段变更附实际发生时间 |
| Ship 产品 | `pcp:read:ship:product` | — | 产品概况可作为上下文 |
| Ship 需求 | `pcp:read:ship:idea` | `pcp:write:ship:idea` | 新建需求、改标题、描述、状态或追加评论 |
| Ship 客户工单 | `pcp:read:ship:ticket` | `pcp:write:ship:ticket` | 新建工单、改标题、描述、状态或追加评论 |
| Wiki 空间 | `pcp:read:wiki:space` | `pcp:write:wiki:space` | 创建个人私有空间及清理临时个人空间 |
| Wiki 页面及正文 | `pcp:read:wiki:page` | `pcp:write:wiki:page` | 创建页面、改标题、更新正文或追加评论 |
| TestHub 测试库 | `pcp:read:testhub:library` | — | 测试库概况可作为上下文 |
| TestHub 用例 | `pcp:read:testhub:testcase` | `pcp:write:testhub:testcase` | 创建或更新用例，追加评论 |
| TestHub 计划与执行 | `pcp:read:testhub:testplan` | `pcp:write:testhub:testplan` | 更新测试执行结果和备注，追加执行评论 |

PJM 工作项状态流转和发布阶段更新另需 `pcp:read:pjm:configuration`。Ship 需求和工单的流转方案另需 `pcp:read:ship:configuration`，工单类型使用 `pcp:read:ship:ticket`。更新 TestHub 执行结果另需 `pcp:read:testhub:configuration` 核对结果状态定义。评论按主体的读写 scope 授权，附件列表和详情按主体的读取权限授权。查阅范围外的资源时，通过官方 skill 核对对应接口与权限，再按任务读取。

项目绑定限定可写资源 ID 和可创建的父范围。测试工作项只接受清理同批创建并回读验证的对象。个人私有 Wiki 空间使用个人访问令牌，清理前另需 `pcp:read:wiki:page` 核对默认首页。其他删除、移动、权限变更、项目配置修改、附件上传和主动通知由独立管理流程处理。

[项目管理权限](https://developer.pingcode.com/reference/resource/scopes/pjm) · [产品管理权限](https://developer.pingcode.com/reference/resource/scopes/ship) · [Wiki 权限](https://developer.pingcode.com/reference/resource/scopes/wiki) · [测试管理权限](https://developer.pingcode.com/reference/resource/scopes/testhub) · [评论主体](https://developer.pingcode.com/restapi/pingcode/postV2Comments)
