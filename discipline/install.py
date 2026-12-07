#!/usr/bin/env python3
"""Preview by default. --apply installs project hooks; --remove removes only this pack."""
import argparse
import copy
import json
import os
from pathlib import Path
import shlex
import shutil
import sys
import tempfile
import re
from datetime import datetime

PACK = "discipline-v1"
RULES = ["time", "verify", "honesty", "simple", "terse", "action", "diy", "spine", "memory", "style"]


def load(path):
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("hooks", {}), dict):
        raise ValueError("settings/hooks must be objects: " + str(path))
    for groups in data.get("hooks", {}).values():
        if not isinstance(groups, list) or any(not isinstance(g, dict) or not isinstance(g.get("hooks", []), list) for g in groups):
            raise ValueError("invalid existing hook groups: " + str(path))
        for group in groups:
            if any(not isinstance(h, dict) or ("command" in h and not isinstance(h["command"], str)) for h in group.get("hooks", [])):
                raise ValueError("invalid existing hook record: " + str(path))
    return data


def owned(command, dest):
    try:
        parts = shlex.split(command)
    except (TypeError, ValueError):
        return False
    if not parts or not re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", Path(parts[0]).name):
        return False
    root = str(dest.parent.parent)
    if len(parts) == 8 and parts[1] == str(dest / "gate.py"):
        return (parts[2:4] == ["--root", root] and parts[4] == "--rule"
                and parts[5] in RULES + ["review"] and parts[6:] == ["--hook-pack", PACK])
    if len(parts) == 6 and parts[1:5] == [str(dest / "compact.py"), "--root", root, "--mode"]:
        return parts[5] in ("claude", "mark", "prompt")
    return len(parts) == 4 and parts[1:] == [str(dest / "safety.py"), "--hook-pack", PACK]


def merge(data, dest, additions, remove=False):
    data = copy.deepcopy(data)
    hooks = data.setdefault("hooks", {})
    for event, groups in list(hooks.items()):
        if not any(owned(h.get("command", ""), dest) for g in groups for h in g.get("hooks", [])):
            continue
        keep = []
        for group in groups:
            old_hooks = group.get("hooks", [])
            group["hooks"] = [h for h in old_hooks if not owned(h.get("command", ""), dest)]
            if group["hooks"] or not old_hooks:
                keep.append(group)
        if keep:
            hooks[event] = keep
        else:
            del hooks[event]
    if not remove:
        for event, groups in additions.items():
            hooks.setdefault(event, []).extend(groups)
    if not hooks:
        data.pop("hooks", None)
    return data


def command(dest, root, rule):
    return shlex.join([sys.executable, str(dest / "gate.py"), "--root", str(root), "--rule", rule, "--hook-pack", PACK])


def configs(root, dest):
    prompt = [{"type": "command", "command": command(dest, root, name), "timeout": 10} for name in RULES]
    both = {"UserPromptSubmit": [{"hooks": prompt}]}
    claude = copy.deepcopy(both)
    claude["Stop"] = [{"hooks": [{"type": "command", "command": command(dest, root, "review"), "timeout": 5}]}]
    safety = shlex.join([sys.executable, str(dest / "safety.py"), "--hook-pack", PACK])
    tool_guard = {"matcher": "Bash", "hooks": [{"type": "command", "command": safety, "timeout": 5}]}
    both["PreToolUse"] = [tool_guard]
    claude["PreToolUse"] = [copy.deepcopy(tool_guard)]
    def compact(mode):
        args = [sys.executable, str(dest / "compact.py"), "--root", str(root), "--mode", mode]
        return {"type": "command", "command": shlex.join(args), "timeout": 10}

    claude["SessionStart"] = [{"matcher": "compact", "hooks": [compact("claude")]}]
    both["PostCompact"] = [{"hooks": [compact("mark")]}]
    both["UserPromptSubmit"][0]["hooks"].append(compact("prompt"))
    return [(root / ".claude/settings.json", claude), (root / ".codex/hooks.json", both)]


def write_atomic(path, data, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.chmod(temp, mode)
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def check_destination(dest, root):
    if not dest.exists():
        return None
    for base, dirs, files in os.walk(dest, followlinks=False, onerror=lambda error: (_ for _ in ()).throw(error)):
        for name in dirs + files:
            if (Path(base) / name).is_symlink():
                raise ValueError("symlink inside managed directory: " + str(Path(base) / name))
    marker = dest / ".discipline-pack.json"
    try:
        owner = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ValueError("destination exists without a valid pack owner marker: " + str(dest))
    if not isinstance(owner, dict) or owner.get("pack") != PACK or owner.get("root") != str(root):
        raise ValueError("destination belongs to a different package/root: " + str(dest))
    payload = Path(__file__).parent / "hooks"
    allowed = {p.relative_to(payload).as_posix() for p in payload.rglob("*") if p.is_file() and "__pycache__" not in p.parts}
    allowed.add(".discipline-pack.json")
    for p in dest.rglob("*"):
        if p.is_file() and p.relative_to(dest).as_posix() not in allowed:
            raise ValueError("unmanaged file in package directory: " + str(p))
    return owner


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--remove", action="store_true")
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("root must be an existing directory")
    dest = root / ".claude/discipline-hooks"
    for p in [root / ".claude", root / ".codex", dest, root / ".claude/discipline-hook-backups", root / ".claude/settings.json", root / ".codex/hooks.json"]:
        if p.is_symlink():
            raise ValueError("refusing a symlink: " + str(p))
    plans = [(p, load(p), changes) for p, changes in configs(root, dest)]
    owner = check_destination(dest, root)
    if not (args.apply or args.remove):
        print(json.dumps({"mode": "preview_only", "root": str(root), "files": [str(p) for p, _, _ in plans],
                          "per_message_rules": RULES, "claude_only": ["Stop: deferred memory review"],
                          "models_routes_auth_changed": False}, ensure_ascii=False, indent=2))
        return
    shape = owner.get("config_shape", {}) if owner else {
        p.relative_to(root).as_posix(): {"had_hooks": "hooks" in data,
            "empty_events": [event for event, groups in data.get("hooks", {}).items() if groups == []]}
        for p, data, _ in plans}
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup = root / ".claude/discipline-hook-backups" / stamp
    backup.mkdir(parents=True, mode=0o700)
    originals = {p: (p.read_bytes(), p.stat().st_mode & 0o777) if p.exists() else None for p, _, _ in plans}
    for i, (p, _, _) in enumerate(plans):
        if originals[p] is not None:
            b = backup / (str(i) + "-" + p.name)
            b.write_bytes(originals[p][0]); b.chmod(0o600)
    if dest.exists():
        shutil.copytree(dest, backup / "hooks-before")
    try:
        if args.apply:
            if dest.exists():
                shutil.rmtree(dest)
            shutil.copytree(Path(__file__).parent / "hooks", dest, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            (dest / ".discipline-pack.json").write_text(json.dumps({"pack": PACK, "root": str(root), "config_shape": shape}), encoding="utf-8")
        for p, data, additions in plans:
            result = merge(data, dest, additions, remove=args.remove)
            if args.remove:
                previous = shape.get(p.relative_to(root).as_posix(), {})
                for event in previous.get("empty_events", []):
                    result.setdefault("hooks", {}).setdefault(event, [])
                if previous.get("had_hooks"):
                    result.setdefault("hooks", {})
            if args.remove and originals[p] is None:
                continue
            write_atomic(p, result, originals[p][1] if originals[p] else 0o600)
        if args.remove and dest.exists():
            shutil.rmtree(dest)
    except Exception:
        for p, original in originals.items():
            if original is None:
                p.unlink(missing_ok=True)
            else:
                p.write_bytes(original[0]); p.chmod(original[1])
        if dest.exists():
            shutil.rmtree(dest)
        if (backup / "hooks-before").exists():
            shutil.copytree(backup / "hooks-before", dest)
        raise
    print(json.dumps({"mode": "removed" if args.remove else "installed", "root": str(root), "backup": str(backup)}, ensure_ascii=False))


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    main()
