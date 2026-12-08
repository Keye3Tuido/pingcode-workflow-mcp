"""Compute and explain the permissions for the requested PingCode operations."""
from urllib.parse import urlsplit

from workflow import RESOURCES, WorkflowError


GUIDE = "https://developer.pingcode.com/restapi/pingcode/usePersonalUserToken"
SCOPES = {
    "project": "pjm:project", "workitem": "pjm:workitem", "sprint": "pjm:sprint", "release": "pjm:release",
    "product": "ship:product", "idea": "ship:idea", "ticket": "ship:ticket",
    "wiki-space": "wiki:space", "wiki-page": "wiki:page", "wiki-content": "wiki:page",
    "test-library": "testhub:library", "testcase": "testhub:testcase",
    "testplan": "testhub:testplan", "testrun": "testhub:testplan",
}
MODULES = {"pjm": "项目管理", "ship": "产品管理", "wiki": "知识管理", "testhub": "测试管理"}
LABELS = {
    "project": "项目", "workitem": "工作项", "sprint": "迭代", "release": "发布",
    "product": "产品", "idea": "需求", "ticket": "客户工单", "space": "空间", "page": "页面",
    "library": "测试库", "testcase": "测试用例", "testplan": "测试计划与执行", "configuration": "配置",
}
CREATE_READ = {
    "workitem": "pjm:project", "idea": "ship:product", "ticket": "ship:product",
    "wiki-page": "wiki:space", "testcase": "testhub:library",
}


def token_settings(site):
    if not site:
        return None
    try:
        url = urlsplit(site)
        if (url.scheme == "https" and url.hostname and not url.username and not url.password
                and not url.query and not url.fragment
                and not any(char.isspace() or char in "\\<>[]()" for char in url.netloc)
                and (url.port is None or 1 <= url.port <= 65535)):
            return f"https://{url.netloc}/account/access-token"
    except ValueError:
        pass
    raise WorkflowError("请输入不含凭据和参数的 HTTPS PingCode 工作区网址。")


def authorization(required_reads=None, changes=None, granted=None, site=None):
    explicit = required_reads is not None or changes is not None
    reads = required_reads or []
    changes = changes or []
    scope_sets = {"read": set(), "write": set()}
    if not explicit:
        scope_sets["read"].update(SCOPES.values())
        scope_sets["write"].update(SCOPES[kind] for kind, resource in RESOURCES.items()
                                   if resource.update or resource.create or resource.comment)
        scope_sets["read"].update(f"{module}:configuration" for module in ("pjm", "ship", "testhub"))

    for kind in reads:
        if kind not in SCOPES:
            raise WorkflowError("请使用受支持的授权资源类型。")
        scope_sets["read"].add(SCOPES[kind])
    for change in changes:
        kind, action = change["kind"], change["action"]
        resource = RESOURCES.get(kind)
        if action == "delete_created":
            supported = kind in {"workitem", "wiki-space"}
        elif action == "delete":
            supported = kind == "wiki-space"
        else:
            supported = bool(getattr(resource, action, ""))
        if not supported:
            raise WorkflowError("该资源不支持所选写入动作。")
        scope = SCOPES[kind]
        scope_sets["read"].add(scope)
        scope_sets["write"].add(scope)
        if action == "create" and kind in CREATE_READ:
            scope_sets["read"].add(CREATE_READ[kind])
        if kind == "wiki-space" and action in {"delete", "delete_created"}:
            scope_sets["read"].add("wiki:page")
        data = change.get("data", {})
        if kind == "workitem" and "release_ids" in data:
            scope_sets["read"].add("pjm:release")
        if ((kind == "workitem" and "state_id" in data) or (kind == "release" and "stage_id" in data)):
            scope_sets["read"].add("pjm:configuration")
        if kind in {"idea", "ticket"} and "state_id" in data:
            scope_sets["read"].add("ship:configuration")
        if kind == "testrun" and "status_id" in data:
            scope_sets["read"].add("testhub:configuration")

    groups = []
    for module, label in MODULES.items():
        entries = []
        for mode, scopes in scope_sets.items():
            for scope in sorted(value for value in scopes if value.startswith(module + ":")):
                code = f"pcp:{mode}:{scope}"
                entries.append({"scope": code, "resource": LABELS[scope.split(":")[1]],
                                "access": "读取" if mode == "read" else "写入",
                                "selected": code in granted if granted is not None else None})
        if entries:
            groups.append({"module": label, "scopes": entries})
    settings = token_settings(site)
    lines = ([f"[打开 PingCode 授权页面]({settings})，选择「新建」，填写名称和有效期。"] if settings
             else ["在 PingCode 帐号设置中打开「访问令牌 → 新建」，填写名称和有效期。"])
    for group in groups:
        lines.append(f"**{group['module']}**")
        lines.extend(f"- {'[x]' if row['selected'] else '[ ]'} {row['resource']} · {row['access']} · `{row['scope']}`"
                     for row in group["scopes"])
    lines.append("生成后，在自己的终端运行 `pc login`，在提示中输入令牌。")
    return {"permission_groups": groups, "mode": "required" if explicit else "catalog",
            "missing": [row["scope"] for group in groups for row in group["scopes"] if row["selected"] is False]
            if granted is not None else None,
            "settings_url": settings, "guide_url": GUIDE, "login_command": "pc login",
            "markdown": "\n\n".join(lines)}
