#!/usr/bin/env python3
"""Install versioned native hook handlers and preserve existing registrations."""
import argparse
import hashlib
import json
from pathlib import Path
import shlex
import sys
import time

from workflow import atomic_json, default_home


EVENTS = {"codex": ("UserPromptSubmit", "PreToolUse"), "claude-code": ("PreToolUse",)}
HOOK_ID = "pingcode-workflow-mcp"
LOADER_START = "import hashlib,pathlib,runpy,sys;p=pathlib.Path("
LOADER_END = "runpy.run_path(str(p/'hooks.py'),run_name='__main__')"
PRE_TOOL_MATCHER = r"^(Bash|Shell|shell|exec_command|mcp__pingcode[-_]workflow[-_]mcp__apply_changes)$"


def hook_bundle(home):
    source = Path(__file__).resolve().parent
    bundle = {name: (source / name).read_bytes() for name in ("hooks.py", "workflow.py")}
    hashes = {name: hashlib.sha256(data).hexdigest() for name, data in bundle.items()}
    signature = hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()
    return home / "hooks" / signature, bundle, hashes


def hook_groups(host, runtime, hashes):
    interpreter = str(Path(sys.executable).resolve())
    loader = (
        f"{LOADER_START}{str(runtime)!r});"
        f"expected={hashes!r};"
        "valid=all(hashlib.sha256((p/n).read_bytes()).hexdigest()==h for n,h in expected.items());"
        "sys.exit(2) if not valid else None;"
        "sys.path.insert(0,str(p));"
        f"sys.argv=[str(p/'hooks.py'),'--host',{host!r}];"
        f"{LOADER_END}"
    )
    command = shlex.join([interpreter, "-I", "-B", "-c", loader])
    handler = {"type": "command", "command": command, "timeout": 5}
    if host == "codex":
        handler["statusMessage"] = HOOK_ID
    groups = {event: {"hooks": [handler]} for event in EVENTS[host]}
    groups["PreToolUse"]["matcher"] = PRE_TOOL_MATCHER
    return groups


def register(host, path, home):
    runtime, bundle, hashes = hook_bundle(home)
    runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name, data in bundle.items():
        target = runtime / name
        compile(data, name, "exec")
        if target.exists():
            if target.read_bytes() != data:
                raise ValueError("已安装版本内容不匹配。")
        else:
            with target.open("xb") as output:
                output.write(data)
            target.chmod(0o400)

    expected = hook_groups(host, runtime, hashes)
    original = json.loads(path.read_text()) if path.exists() else {}
    config = json.loads(json.dumps(original))
    hooks = config.setdefault("hooks", {})
    for event in ("SessionStart", "UserPromptSubmit", "PreToolUse"):
        groups = hooks.get(event, [])
        retained = []
        for group in groups:
            handlers = [handler for handler in group["hooks"] if not is_ours(handler)]
            if handlers:
                retained.append({**group, "hooks": handlers})
        if event in expected:
            retained.append(expected[event])
        if retained:
            hooks[event] = retained
        else:
            hooks.pop(event, None)
    if config != original:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            atomic_json(runtime / (host + "-backup-" + str(time.time_ns()) + ".json"), original)
        atomic_json(path, config)
    return {"host": host, "hook_config": str(path), "entrypoint": str(runtime / "workflow.py"),
            "changed": config != original}


def is_ours(handler):
    if handler.get("statusMessage") in (HOOK_ID, "pingcode-workflow"):
        return True
    command = handler.get("command")
    if handler.get("type") != "command" or not isinstance(command, str):
        return False
    try:
        args = shlex.split(command)
    except ValueError:
        return False
    return (len(args) == 5 and args[1:4] == ["-I", "-B", "-c"]
            and args[4].startswith(LOADER_START) and args[4].endswith(LOADER_END)
            and "sys.argv=[str(p/'hooks.py'),'--host'," in args[4])


def registration_status(host, path, home):
    runtime, bundle, hashes = hook_bundle(home)
    expected = hook_groups(host, runtime, hashes)
    config = json.loads(path.read_text()) if path.exists() else {}
    hooks = config.get("hooks", {})
    try:
        runtime_matches = all((runtime / name).read_bytes() == data for name, data in bundle.items())
    except FileNotFoundError:
        runtime_matches = False
    events = {}
    for event, desired in expected.items():
        registered = [
            {"matcher": group.get("matcher"), "handler": handler}
            for group in hooks.get(event, [])
            for handler in group["hooks"]
            if is_ours(handler)
        ]
        desired_registration = {"matcher": desired.get("matcher"), "handler": desired["hooks"][0]}
        if runtime_matches and registered == [desired_registration]:
            events[event] = "current"
        else:
            events[event] = "stale" if registered else "missing"
    return {"host": host, "hook_config": str(path), "entrypoint": str(runtime / "workflow.py"), "events": events}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("host", choices=["codex", "claude-code"])
    parser.add_argument("--hook-config", type=Path)
    inspection = parser.add_mutually_exclusive_group()
    inspection.add_argument("--preview", action="store_true")
    inspection.add_argument("--status", action="store_true")
    args = parser.parse_args()
    base = Path.home()
    config = args.hook_config or (base / ".codex/hooks.json" if args.host == "codex"
                                  else base / ".claude/settings.json")
    config = config.expanduser().resolve()
    if args.preview:
        print(json.dumps({"host": args.host, "hook_config": str(config), "events": EVENTS[args.host]}))
    elif args.status:
        print(json.dumps(registration_status(args.host, config, default_home()), ensure_ascii=False))
    else:
        print(json.dumps(register(args.host, config, default_home()), ensure_ascii=False))


if __name__ == "__main__":
    main()
