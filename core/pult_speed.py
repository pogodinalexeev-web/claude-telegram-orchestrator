"""Per-bot Codex speed settings keyed by Telegram conversation."""
import fcntl
import json
import re
from pathlib import Path

KEY = re.compile(r"-?[1-9][0-9]*(?::t[1-9][0-9]*)?")
PROFILES = {"claude-tg-owner", "claude-tg-beta"}


def read(path):
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write(path, data):
    tmp = path.with_name(path.name + ".speed-tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    tmp.chmod(0o600)
    tmp.replace(path)


def enabled(cache, conversation):
    return read(cache / "codex-speed.json").get(conversation) is True


def set_speed(cache, conversation, fast, legacy_map=None):
    if not KEY.fullmatch(conversation):
        raise ValueError("invalid conversation")
    with (cache / "codex-speed.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = cache / "codex-speed.json"
        choices = read(path)
        if fast:
            choices[conversation] = True
        else:
            choices.pop(conversation, None)
        write(path, choices)
        if legacy_map is not None:
            entry = read(cache / "sessions.codex.json").get(conversation) or {}
            sid = entry.get("session_id")
            if isinstance(sid, str) and sid.startswith("codex:"):
                legacy = read(legacy_map)
                legacy[sid] = "priority" if fast else "default"
                write(legacy_map, legacy)


def chat_key(s):
    chat, _, thread = s.partition(":t")
    return (int(chat), int(thread)) if thread else int(chat)


def conversation_for_session(cache, session_id):
    if session_id:
        for key, entry in read(cache / "sessions.codex.json").items():
            if isinstance(entry, dict) and entry.get("session_id") == session_id and KEY.fullmatch(key):
                return key
    return None
