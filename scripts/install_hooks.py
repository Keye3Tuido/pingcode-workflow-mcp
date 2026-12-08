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


def register(host, path, home):
    source = Path(__file__).resolve().parent
    bundle = {name: (source / name).read_bytes() for name in ("hooks.py", "workflow.py")}
    hashes = {name: hashlib.sha256(data).hexdigest() for name, data in bundle.items()}
    signature = hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()
    runtime = home / "hooks" / signature
    runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name, data in bundle.items():
        target = runtime / name
        if name.endswith(".py"):
            compile(data, name, "exec")
        if target.exists():
            if target.read_bytes() != data:
                raise ValueError("已安装版本内容不匹配。")
        else:
            with target.open("xb") as output:
                output.write(data)
            target.chmod(0o400)

    interpreter = str(Path(sys.executable).resolve())
    loader = (
        "import hashlib,pathlib,runpy,sys;"
        f"p=pathlib.Path({str(runtime)!r});"
        f"expected={hashes!r};"
        "valid=all(hashlib.sha256((p/n).read_bytes()).hexdigest()==h for n,h in expected.items());"
        "sys.exit(2) if not valid else None;"
        "sys.path.insert(0,str(p));"
        f"sys.argv=[str(p/'hooks.py'),'--host',{host!r}];"
        "runpy.run_path(str(p/'hooks.py'),run_name='__main__')"
    )
    command = shlex.join([interpreter, "-I", "-B", "-c", loader])
    original = json.loads(path.read_text()) if path.exists() else {}
    config = json.loads(json.dumps(original))
    hooks = config.setdefault("hooks", {})
    for event in ("SessionStart", "UserPromptSubmit", "PreToolUse"):
        groups = hooks.get(event, [])
        retained = []
        for group in groups:
            handlers = [handler for handler in group["hooks"]
                        if not is_ours(handler, home)]
            if handlers:
                retained.append({**group, "hooks": handlers})
        if event in EVENTS[host]:
            handler = {"type": "command", "command": command, "timeout": 5}
            if host == "codex":
                handler["statusMessage"] = HOOK_ID
            group = {"hooks": [handler]}
            if event == "PreToolUse":
                group["matcher"] = r"^(Bash|Shell|shell|exec_command|mcp__pingcode[-_]workflow[-_]mcp__apply_changes)$"
            retained.append(group)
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


def is_ours(handler, home):
    command = handler.get("command", "")
    return (handler.get("statusMessage") in {HOOK_ID, "pingcode-workflow"}
            or (str(home / "hooks") in command and "runpy.run_path" in command))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("host", choices=["codex", "claude-code"])
    parser.add_argument("--hook-config", type=Path)
    parser.add_argument("--preview", action="store_true")
    args = parser.parse_args()
    base = Path.home()
    config = args.hook_config or (base / ".codex/hooks.json" if args.host == "codex"
                                  else base / ".claude/settings.json")
    config = config.expanduser().resolve()
    if args.preview:
        print(json.dumps({"host": args.host, "hook_config": str(config), "events": EVENTS[args.host]}))
    else:
        print(json.dumps(register(args.host, config, default_home()), ensure_ascii=False))


if __name__ == "__main__":
    main()
