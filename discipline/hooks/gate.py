#!/usr/bin/env python3
"""Project-scoped reminders and a nonblocking memory review. Standard library only."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sys
from datetime import datetime, timedelta, timezone

PACK = "discipline-v1"
RULES = ("time", "verify", "honesty", "simple", "terse", "action", "diy", "spine", "memory", "style")
ANTI = re.compile(r"не\s+сохраняй|без\s+сохранения|не\s+записывай", re.I)
SAVE = re.compile(r"\b(?:запиши(?:те)?|запомни(?:те)?|сохрани(?:те)?|зафиксируй(?:те)?)\b", re.I)
ACTION = re.compile(r"\b(?:сделай(?:те)?|делай(?:те)?|сделать|поставь(?:те)?|установи(?:те)?|настрой(?:те)?|подключи(?:те)?|почини(?:те)?|отправь(?:те)?|подготовь(?:те)?|готовь(?:те)?|собери(?:те)?|добавь(?:те)?)\b", re.I)
OPS = re.compile(r"(?:^|/)(?:project|status|manual|tasks|ideas|log|index|AGENTS|SOUL|CLAUDE)\.md$|(?:^|/)People/|(?:^|/)chats\.md$")
MUTATION = re.compile(r"write_text\s*\(|write_bytes\s*\(|\bsed\s+-i\b|\btee\s|(?<![<>=])>{1,2}(?![=>])|\bsystemctl\s+(?:--user\s+)?(?:restart|enable|disable)\b")


def private_state(root, session):
    if not session:
        return None
    base = Path(os.environ.get("DISCIPLINE_HOOK_STATE", str(Path.home() / ".config" / "discipline-hooks" / "state")))
    project = hashlib.sha256(str(root).encode()).hexdigest()[:20]
    key = hashlib.sha256(str(session).encode()).hexdigest()[:32]
    return base / project / (key + ".json")


def context(text):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": text}}, ensure_ascii=False))


def user_text(row):
    if row.get("type") != "user" or row.get("isMeta") or row.get("sourceToolUseID"):
        return ""
    value = row.get("message", {}).get("content", "")
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        if any(isinstance(c, dict) and c.get("type") == "tool_result" for c in value):
            return ""
        return "\n".join(c.get("text", "") for c in value if isinstance(c, dict) and c.get("type") == "text")
    return ""


def operational_path(value, root):
    path = Path(str(value))
    if not path.is_absolute():
        path = root / path
    try:
        rel = path.resolve().relative_to(root).as_posix()
    except (OSError, ValueError):
        return False
    return bool(OPS.search(rel))


def shell_change(command):
    clean = re.sub(r"\d?>{1,2}\s*/dev/null\b|\d>&\d", "", command)
    if MUTATION.search(clean):
        return True
    try:
        lex = shlex.shlex(command, posix=True, punctuation_chars=";&|")
        lex.whitespace_split = True
        first = True
        for token in lex:
            if token and set(token) <= set(";&|"):
                first = True
            elif first:
                if token == "sudo" or token.startswith("-"):
                    continue
                if Path(token).name in ("cp", "mv", "rm", "mkdir", "touch", "install"):
                    return True
                first = False
    except ValueError:
        pass
    return False


def tail_rows(path):
    """Bound the diagnostic read; never ingest another session or run a model."""
    with Path(path).open("rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - 8 * 1024 * 1024))
        raw = f.read()
    rows = []
    for line in raw.splitlines():
        try:
            row = json.loads(line)
            if isinstance(row, dict):
                rows.append(row)
        except (ValueError, UnicodeError):
            continue
    return rows


def review(data, root):
    if data.get("stop_hook_active") or not data.get("transcript_path"):
        return
    path = private_state(root, data.get("session_id"))
    if path is None:
        return
    rows = tail_rows(data["transcript_path"])
    start = next((i for i in range(len(rows) - 1, -1, -1) if user_text(rows[i])), None)
    if start is None:
        return
    text = user_text(rows[start])
    if ANTI.search(text):
        return
    uses, succeeded = {}, set()
    for row in rows[start + 1:]:
        contents = row.get("message", {}).get("content", [])
        if not isinstance(contents, list):
            continue
        for c in contents:
            if not isinstance(c, dict):
                continue
            if c.get("type") == "tool_use":
                uses[c.get("id")] = c
            elif c.get("type") == "tool_result" and not c.get("is_error"):
                succeeded.add(c.get("tool_use_id"))
    changed = saved = False
    for key in succeeded:
        t = uses.get(key, {})
        name, arg = t.get("name"), t.get("input", {})
        if name in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
            changed = True
            saved |= operational_path(arg.get("file_path", ""), root)
        if name == "Bash":
            command = str(arg.get("command", ""))
            changed |= shell_change(command)
            # A shell command naming a memory file is not proof that it saved it.
    if saved or not (SAVE.search(text) or changed):
        return
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.chmod(path.parent, 0o700)
    record = {"note": "Проверка прошлого хода: была просьба сохранить сведения или успешное действие с признаками изменения. Проверь, осталась ли разрешённая запись в нужном файле. Если пропустил, исправь по разделам «Полномочия» и «Память» SOUL.md. Если запись уже сделана либо не требуется, пропусти молча. Это напоминание, не подтверждение ошибки и не разрешение сохранять чужие переписки."}
    tmp = path.with_name(path.name + "." + str(os.getpid()) + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(record, f, ensure_ascii=False)
    os.replace(tmp, path)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--rule", choices=RULES + ("review",), required=True)
    p.add_argument("--root", default=os.environ.get("CLAUDE_PROJECT_DIR", os.getcwd()))
    p.add_argument("--hook-pack", default=PACK)
    args = p.parse_args()
    try:
        data = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("hook input must be an object")
        root = Path(args.root).resolve()
        if args.rule == "review":
            review(data, root)
            return
        prompt = str(data.get("prompt") or "")
        if args.rule == "diy" and not ACTION.search(prompt):
            return
        if args.rule == "memory" and ANTI.search(prompt):
            pending = private_state(root, data.get("session_id"))
            if pending:
                pending.unlink(missing_ok=True)
            return
        text = (Path(__file__).parent / "rules" / (args.rule + ".md")).read_text(encoding="utf-8").strip()
        if args.rule == "time":
            now = datetime.now(timezone(timedelta(hours=3)))
            text = "СЕЙЧАС: " + now.strftime("%Y-%m-%d %H:%M") + " МСК (UTC+3).\n" + text
        if args.rule == "memory":
            pending = private_state(root, data.get("session_id"))
            if pending and pending.exists():
                try:
                    note = json.loads(pending.read_text(encoding="utf-8")).get("note", "")
                    if note:
                        text += "\n\n" + str(note)[:1800]
                    pending.unlink()
                except (OSError, ValueError, AttributeError) as e:
                    print("discipline memory_queue: " + type(e).__name__, file=sys.stderr)
        context(text)
    except Exception as e:
        # No raw prompt, transcript, session or secret values in diagnostics.
        print("discipline hook " + args.rule + ": " + type(e).__name__, file=sys.stderr)


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    main()
