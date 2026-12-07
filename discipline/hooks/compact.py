#!/usr/bin/env python3
"""Reload project startup files and check the Codex tool log for subsequent reads."""
import argparse
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path
import sys

STARTUP_FILE = ".discipline-start.json"
INLINE_LIMIT = 48_000
REMINDER_LIMIT = 2
READ_COMMAND = re.compile(r"\b(?:cat|sed|Get-Content|read_text|read_bytes|open)\b", re.I)


def startup_paths(root):
    manifest = root / STARTUP_FILE
    if manifest.exists():
        paths = json.loads(manifest.read_text(encoding="utf-8"))
    else:
        paths = [name for name in ("AGENTS.md", "CLAUDE.md") if (root / name).is_file()]
    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p for p in paths):
        raise ValueError("Задай непустой список стартовых файлов в " + STARTUP_FILE)

    paths = list(dict.fromkeys(paths))
    for name in paths:
        relative = Path(name)
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("Стартовый путь должен быть относительным и внутри проекта: " + name)
        (root / relative).resolve().relative_to(root)
    return paths


def startup_context(root):
    chunks = [
        "КОНТЕКСТ СЖАТ. Перед любым ответом и продолжением работы перечитай стартовый пакет целиком. "
        "Если стартовые правила ссылаются на другие обязательные файлы, прочитай и их. "
        "Сводка сжатия не заменяет файлы. Если клиент вынес длинный вывод крюка в файл, прочитай его целиком. "
        "Содержимое ниже загружено с диска после сжатия."
    ]
    left = INLINE_LIMIT
    for name in startup_paths(root):
        path = (root / name).resolve()
        try:
            with path.open("rb") as item:
                raw = item.read(left + 1)
            if len(raw) > left:
                chunks.append(f"ПРОЧИТАЙ ИНСТРУМЕНТОМ ЦЕЛИКОМ: {name!r}. Файл выше лимита вставки.")
                continue
            body = raw.decode("utf-8-sig")
        except (OSError, UnicodeError):
            chunks.append(f"СТАРТОВЫЙ ФАЙЛ НЕДОСТУПЕН: {name!r}. Установи причину до продолжения.")
            continue
        chunks.append(f"--- {name!r} ---\n{body}\n--- конец {name!r} ---")
        left -= len(raw)
    return "\n\n".join(chunks)


def files_without_read(transcript, paths):
    """Match successful read calls after the last compaction. No chat text leaves this function."""
    patterns = {
        name: re.compile(r"(?<![\w.-])" + re.escape(Path(name).name) + r"(?![\w./-])")
        for name in paths
    }
    # A basename alone is ambiguous when two startup files share it.
    counts = {name: sum(Path(name).name == Path(other).name for other in paths) for name in paths}
    pending = {}
    read = set()
    compacted = False
    with Path(transcript).open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            if row.get("type") == "compacted":
                compacted = True
                pending.clear()
                read.clear()
                continue
            call = row.get("payload")
            if not compacted or row.get("type") != "response_item" or not isinstance(call, dict):
                continue
            kind = call.get("type")
            call_id = call.get("call_id")
            if not isinstance(call_id, str):
                continue
            if kind in ("function_call", "custom_tool_call"):
                tool = str(call.get("name", "")).split("__")[-1].lower()
                arguments = str(call.get("arguments") or call.get("input") or "")
                if tool not in ("read", "read_file", "file_read") and (
                    tool not in ("exec_command", "shell_command", "exec", "bash", "terminal") or
                    not READ_COMMAND.search(arguments)
                ):
                    continue
                matched = {
                    name for name in paths
                    if ("/" in name and name in arguments) or (counts[name] == 1 and patterns[name].search(arguments))
                }
                if matched:
                    pending[call_id] = matched
            elif kind in ("function_call_output", "custom_tool_call_output"):
                matched = pending.pop(call_id, set())
                output = str(call.get("output", ""))
                if not call.get("is_error") and output and not re.search(
                    r"exit(?:ed with)? code[ :]+[1-9]|no such file|permission denied|file not found", output, re.I
                ):
                    read.update(matched)
    if not compacted:
        return None
    return [name for name in paths if name not in read]


def emit(event, message):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": message}},
                     ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--mode", choices=("check", "claude", "mark", "prompt"), required=True)
    args = parser.parse_args()
    root = args.root.resolve()
    if args.mode == "check":
        print(startup_context(root))
        return

    data = json.load(sys.stdin)
    if args.mode == "claude":
        if data.get("source") == "compact":
            emit("SessionStart", startup_context(root))
        return

    session = data.get("session_id")
    if not isinstance(session, str) or not session:
        return
    state = Path(os.environ.get("DISCIPLINE_HOOK_STATE", str(Path.home() / ".config/discipline-hooks/state")))
    key = hashlib.sha256((str(root) + "\0" + session).encode()).hexdigest()
    marker = state / "compact" / (key + ".pending")
    review = marker.with_suffix(".review")
    if args.mode == "mark":
        marker.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    elif not (marker.is_file() or review.is_file()):
        return
    # Serialize hook invocations for the same project/session. On failure,
    # leave the pending marker so the next prompt can retry.
    lock = marker.with_suffix(".lock")
    fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "r+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        if args.mode == "mark":
            marker.touch(mode=0o600)
            review.unlink(missing_ok=True)
        elif marker.is_file():
            emit("UserPromptSubmit", startup_context(root))
            sys.stdout.flush()
            review.write_text("0", encoding="ascii")
            review.chmod(0o600)
            marker.unlink()
        elif review.is_file() and data.get("transcript_path"):
            count = int(review.read_text(encoding="ascii"))
            if count >= REMINDER_LIMIT:
                return
            missing = files_without_read(data["transcript_path"], startup_paths(root))
            if missing is None:
                return
            if not missing:
                review.unlink()
                return
            emit("UserPromptSubmit", "ПОСЛЕ СЖАТИЯ НЕ ВИЖУ ЧТЕНИЯ СТАРТОВЫХ ФАЙЛОВ. "
                 "До ответа открой их инструментом и прочитай целиком:\n- " + "\n- ".join(missing))
            sys.stdout.flush()
            review.write_text(str(count + 1), encoding="ascii")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        main()
    except (OSError, ValueError, TypeError) as error:
        print(f"discipline compact: {error}", file=sys.stderr)
        sys.exit(1)
