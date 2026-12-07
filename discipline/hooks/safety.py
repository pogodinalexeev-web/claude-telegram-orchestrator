#!/usr/bin/env python3
"""Сторож перед командой в терминале (событие PreToolUse, инструмент Bash).

Режет команды, после которых не восстановишься: снос корня, дома или всей папки,
форматирование диска, принудительная перезапись истории git, перезагрузка.
Код выхода 2 = Claude Code не выполняет команду и показывает причину модели.
"""
import json
import re
import sys

try:
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

RM = r"\brm\s+(?:-[a-zA-Z-]+\s+)*(?:-[a-zA-Z]*[rR][a-zA-Z]*|--recursive)(?:\s+-[a-zA-Z-]+)*\s+"
END = r"(?:\s|$|[;&|\"'])"
PATTERNS = [
    (RM + r"/\*?" + END, "удаление всего диска"),
    (RM + r"/(?:bin|boot|dev|etc|home|lib\d*|opt|proc|root|sbin|srv|sys|usr|var)/?\*?" + END, "удаление системной папки"),
    (RM + r"(?:~|\$HOME|\$\{HOME\})/?\*?" + END, "удаление домашней папки целиком"),
    (RM + r"(?:\*|\.|\.\.|\./|\.\./)\*?" + END, "удаление всей текущей папки"),
    (RM + r"[A-Za-z]:[\\/]?\*?" + END, "удаление целого диска Windows"),
    (r"\bgit\s+push\b.*(?:--force\b|\s-f\b)", "принудительная перезапись истории на сервере"),
    (r"\bgit\s+reset\s+--hard\b", "потеря несохранённых правок"),
    (r"\bgit\s+clean\s+-[a-zA-Z]*f", "удаление всех неучтённых файлов"),
    (r"\bmkfs\b", "форматирование диска"),
    (r"\bdd\s+if=.*\bof=/dev/", "перезапись диска"),
    (r"(?:^|[;&|]\s*)(?:sudo\s+)?(?:shutdown|reboot|poweroff|halt)\b", "выключение или перезагрузка машины"),
    (r"\bchmod\s+-R\s+777\s+/" + END, "открытие всего диска всем"),
    (r":\(\)\s*\{\s*:\|:&", "бомба из процессов"),
    (r"\b(?:curl|wget)\b[^|;&]*\|\s*(?:sudo\s+)?(?:ba|z|da|k)?sh\b", "запуск скрипта из интернета без просмотра"),
    (r"\bformat\s+[A-Za-z]:", "форматирование диска Windows"),
    (r"\bRemove-Item\b.*-Recurse\b.*\s[A-Za-z]:[\\/]?\s*$", "удаление целого диска Windows"),
]


def main():
    try:
        data = json.loads(sys.stdin.buffer.read().decode("utf-8", "replace"))
    except Exception:
        return 0
    cmd = (data.get("tool_input") or {}).get("command", "") or ""
    for pat, why in PATTERNS:
        if re.search(pat, cmd):
            sys.stderr.write(
                f"Заблокировано сторожем: {why}. Команда не выполнена. "
                "Если это действительно нужно, объясни хозяину, что и зачем удаляется, "
                "подготовь точный безопасный способ и возможность возврата.\n"
            )
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
