#!/usr/bin/env python3
"""Offline checks. Only temporary workspaces are changed; no model or Telegram calls."""
import importlib.util
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

BASE = Path(__file__).resolve().parent


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    out = importlib.util.module_from_spec(spec); spec.loader.exec_module(out)
    return out


gate = module("pack_gate", BASE / "hooks/gate.py")
installer = module("pack_installer", BASE / "install.py")


class PackageChecks(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="astpress-hook-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "project space"
        self.root.mkdir()
        self.state = Path(self.temp.name) / "state"
        self.env = dict(os.environ, DISCIPLINE_HOOK_STATE=str(self.state))

    def run_hook(self, rule, payload):
        return subprocess.run([sys.executable, str(BASE / "hooks/gate.py"), "--rule", rule,
                               "--root", str(self.root)], input=json.dumps(payload),
                              capture_output=True, text=True, env=self.env, timeout=10)

    def install(self, *args, check=True):
        result = subprocess.run([sys.executable, str(BASE / "install.py"), str(self.root), *args],
                                capture_output=True, text=True, timeout=15)
        if check:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def transcript(self, prompt, name=None, path=None, error=False, meta=False):
        rows = [{"type": "user", "uuid": "fake-user-turn", "isMeta": meta,
                 "message": {"content": prompt}}]
        if name:
            inp = {"command": path} if name == "Bash" else {"file_path": path}
            rows += [{"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "write-1", "name": name, "input": inp}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result",
                 "tool_use_id": "write-1", "is_error": error, "content": "fixture"}]}}]
        p = self.root / "fixture.jsonl"
        p.write_text("\n".join(json.dumps(r) for r in rows))
        return {"session_id": "fixture-session", "transcript_path": str(p)}

    def pending(self):
        return list(self.state.rglob("*.json")) if self.state.exists() else []

    def test_rules_emit_valid_context(self):
        for name in gate.RULES:
            with self.subTest(rule=name):
                r = self.run_hook(name, {"prompt": "Сделай проверку", "session_id": "a"})
                self.assertEqual(r.returncode, 0, r.stderr)
                j = json.loads(r.stdout)
                self.assertNotIn("systemMessage", j)
                self.assertEqual(j["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
                self.assertTrue(j["hookSpecificOutput"]["additionalContext"])

    def test_diy_not_injected_for_greeting(self):
        self.assertEqual(self.run_hook("diy", {"prompt": "Привет"}).stdout, "")

    def test_diy_injected_for_prepare(self):
        self.assertIn("СДЕЛАЙ САМ", self.run_hook("diy", {"prompt": "Подготовь пакет"}).stdout)

    def test_memory_opt_out(self):
        self.assertEqual(self.run_hook("memory", {"prompt": "Не сохраняй это"}).stdout, "")

    def test_default_state_does_not_need_cache_permissions(self):
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(Path, "home", return_value=Path(self.temp.name)):
            p = gate.private_state(self.root, "x")
        self.assertEqual(p.parents[1], Path(self.temp.name) / ".config/discipline-hooks/state")

    def test_utf8_input_with_non_utf8_locale(self):
        env = dict(self.env, PYTHONIOENCODING="cp1251")
        for rule, prompt, should_emit in [("memory", "Не сохраняй это", False), ("diy", "Подготовь пакет", True)]:
            r = subprocess.run([sys.executable, str(BASE / "hooks/gate.py"), "--rule", rule, "--root", str(self.root)],
                               input=json.dumps({"prompt": prompt}, ensure_ascii=False).encode("utf-8"),
                               capture_output=True, env=env, timeout=10)
            self.assertEqual(bool(r.stdout), should_emit)
            if should_emit: json.loads(r.stdout.decode("utf-8"))

    def test_review_is_silent_and_nonblocking(self):
        r = self.run_hook("review", self.transcript("Запиши договорённость"))
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
        self.assertEqual(len(self.pending()), 1)

    def test_review_never_copies_prompt(self):
        self.run_hook("review", self.transcript("Запиши решение. Секрет fixture-password-Z9"))
        self.assertNotIn("fixture-password-Z9", self.pending()[0].read_text())

    def test_review_respects_opt_out(self):
        self.run_hook("review", self.transcript("Сделай, но не сохраняй"))
        self.assertEqual(self.pending(), [])

    def test_successful_memory_edit_suppresses_note(self):
        self.run_hook("review", self.transcript("Запиши решение", "Write", str(self.root / "Projects/Тест/project.md")))
        self.assertEqual(self.pending(), [])

    def test_failed_memory_edit_still_needs_review(self):
        self.run_hook("review", self.transcript("Запиши решение", "Write", str(self.root / "tasks.md"), error=True))
        self.assertEqual(len(self.pending()), 1)

    def test_other_root_memory_file_does_not_count(self):
        self.run_hook("review", self.transcript("Запиши решение", "Write", str(Path(self.temp.name) / "other/tasks.md")))
        self.assertEqual(len(self.pending()), 1)

    def test_code_edit_needs_memory_review(self):
        self.run_hook("review", self.transcript("Исправь программу", "Edit", str(self.root / "app.py")))
        self.assertEqual(len(self.pending()), 1)

    def test_shell_change_is_only_a_review_hint(self):
        self.run_hook("review", self.transcript("Исправь программу", "Bash", "python3 -c 'p.write_text(value)'"))
        self.assertEqual(len(self.pending()), 1)

    def test_shell_copy_needs_review(self):
        self.run_hook("review", self.transcript("Сделай копию", "Bash", "cp -- source.txt dest.txt"))
        self.assertEqual(len(self.pending()), 1)

    def test_shell_readonly_redirection_not_a_change(self):
        self.run_hook("review", self.transcript("Посмотри статус", "Bash", "git status >/dev/null 2>&1"))
        self.assertEqual(self.pending(), [])

    def test_readonly_turn_has_no_note(self):
        self.run_hook("review", self.transcript("Что лежит в папке?", "Read", str(self.root / "tasks.md")))
        self.assertEqual(self.pending(), [])

    def test_meta_message_not_owner_order(self):
        self.run_hook("review", self.transcript("Запомни всё", meta=True))
        self.assertEqual(self.pending(), [])

    def test_stop_loop_guard(self):
        data = self.transcript("Запиши решение"); data["stop_hook_active"] = True
        self.run_hook("review", data)
        self.assertEqual(self.pending(), [])

    def test_note_delivered_once_and_session_isolated(self):
        self.run_hook("review", self.transcript("Запиши решение"))
        other = self.run_hook("memory", {"prompt": "привет", "session_id": "other-session"})
        self.assertNotIn("Проверка прошлого хода", other.stdout)
        first = self.run_hook("memory", {"prompt": "привет", "session_id": "fixture-session"})
        second = self.run_hook("memory", {"prompt": "привет", "session_id": "fixture-session"})
        self.assertIn("Проверка прошлого хода", first.stdout)
        self.assertNotIn("Проверка прошлого хода", second.stdout)

    def test_opt_out_clears_stale_note(self):
        self.run_hook("review", self.transcript("Запиши решение"))
        self.run_hook("memory", {"prompt": "Не сохраняй этот ход", "session_id": "fixture-session"})
        self.assertEqual(self.pending(), [])
        r = self.run_hook("memory", {"prompt": "привет", "session_id": "fixture-session"})
        self.assertNotIn("Проверка прошлого хода", r.stdout)

    def test_corrupt_note_does_not_disable_memory_rule(self):
        self.run_hook("review", self.transcript("Запиши решение"))
        self.pending()[0].write_text("broken-json")
        r = self.run_hook("memory", {"prompt": "привет", "session_id": "fixture-session"})
        self.assertIn("ПАМЯТЬ.", json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"])
        self.assertIn("memory_queue", r.stderr)

    def test_preview_changes_nothing(self):
        before = list(self.root.iterdir())
        self.assertEqual(json.loads(self.install().stdout)["mode"], "preview_only")
        self.assertEqual(list(self.root.iterdir()), before)

    def test_apply_idempotent_and_remove_preserves_foreign(self):
        p = self.root / ".claude/settings.json"; p.parent.mkdir()
        original = {"model": "keep-model", "hooks": {"SessionStart": [{"matcher": "x", "hooks": [
            {"type": "command", "command": "echo FOREIGN"}]}], "UserPromptSubmit": [{"hooks": []}]}}
        p.write_text(json.dumps(original)); p.chmod(0o640)
        auth = self.root / ".codex/auth.json"; auth.parent.mkdir(); auth.write_text("not-real-credentials")
        self.install("--apply"); a = json.loads(p.read_text()); self.install("--apply"); b = json.loads(p.read_text())
        self.assertEqual(a, b)
        self.assertEqual(a["model"], "keep-model")
        self.assertEqual(p.stat().st_mode & 0o777, 0o640)
        for cfg in [p, self.root / ".codex/hooks.json"]:
            j = json.loads(cfg.read_text())
            for group in j["hooks"]["UserPromptSubmit"]:
                for h in group["hooks"]:
                    if h["command"] == "echo FOREIGN": continue
                    r = subprocess.run(shlex.split(h["command"]), input=json.dumps({"prompt": "Сделай", "session_id": "x"}),
                                       capture_output=True, text=True, env=self.env, timeout=10)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    if "--mode prompt" in h["command"]:
                        self.assertEqual(r.stdout, "")
                    else:
                        json.loads(r.stdout)
        self.install("--remove")
        self.assertEqual(json.loads(p.read_text()), original)
        self.assertEqual(auth.read_text(), "not-real-credentials")

    def compact_hook(self, event, config, **fields):
        path = self.root / config
        hooks = json.loads(path.read_text())["hooks"][event]
        commands = [h["command"] for g in hooks for h in g["hooks"] if "/compact.py" in h["command"]]
        self.assertEqual(len(commands), 1)
        return subprocess.run(shlex.split(commands[0]), input=json.dumps(fields), text=True,
                              capture_output=True, env=self.env, timeout=10)

    def test_claude_compact_loads_fresh_startup(self):
        (self.root / "AGENTS.md").write_text("Правило-1", encoding="utf-8")
        (self.root / "index.md").write_text("Правило-2", encoding="utf-8")
        (self.root / ".discipline-start.json").write_text('["AGENTS.md", "index.md"]')
        self.install("--apply")
        config = ".claude/settings.json"
        self.assertEqual(self.compact_hook("SessionStart", config, source="startup").stdout, "")
        for current in ("Свежая карта", "Вторая правка карты"):
            (self.root / "index.md").write_text(current, encoding="utf-8")
            result = self.compact_hook("SessionStart", config, source="compact")
            self.assertEqual(result.returncode, 0, result.stderr)
            output = json.loads(result.stdout)["hookSpecificOutput"]
            self.assertEqual(output["hookEventName"], "SessionStart")
            self.assertIn("Правило-1", output["additionalContext"])
            self.assertIn(current, output["additionalContext"])
            self.assertNotIn("Правило-2", output["additionalContext"])

    def test_codex_both_compaction_triggers_and_session_isolation(self):
        (self.root / "AGENTS.md").write_text("Свежие правила", encoding="utf-8")
        self.install("--apply")
        config = ".codex/hooks.json"
        for trigger in ("manual", "auto"):
            self.assertEqual(self.compact_hook("UserPromptSubmit", config, session_id="a").stdout, "")
            mark = self.compact_hook("PostCompact", config, session_id="a", trigger=trigger)
            self.assertEqual(mark.returncode, 0, mark.stderr)
            self.assertEqual(mark.stdout, "")
            self.assertEqual(self.compact_hook("UserPromptSubmit", config, session_id="b").stdout, "")
            injected = self.compact_hook("UserPromptSubmit", config, session_id="a")
            output = json.loads(injected.stdout)["hookSpecificOutput"]
            self.assertEqual(output["hookEventName"], "UserPromptSubmit")
            self.assertIn("Свежие правила", output["additionalContext"])
            self.assertEqual(self.compact_hook("UserPromptSubmit", config, session_id="a").stdout, "")

    def test_codex_reminds_only_for_missing_files_and_limits_repeats(self):
        for name in ("AGENTS.md", "index.md"):
            (self.root / name).write_text("Тест", encoding="utf-8")
        (self.root / ".discipline-start.json").write_text('["AGENTS.md", "index.md"]')
        self.install("--apply")
        config = ".codex/hooks.json"
        transcript = self.root / "rollout.jsonl"

        def record(kind, **fields):
            return {"type": "response_item", "payload": {"type": kind, **fields}}

        rows = [
            record("function_call", name="exec_command", arguments="cat index.md", call_id="old"),
            record("function_call_output", output="Process exited with code 0", call_id="old"),
            {"type": "compacted"},
            record("function_call", name="exec_command", arguments="cat AGENTS.md", call_id="ok"),
            record("function_call_output", output="Process exited with code 0", call_id="ok"),
            record("custom_tool_call", name="exec", input="cat index.md", call_id="failed"),
            record("custom_tool_call_output", output="Process exited with code 1", call_id="failed"),
        ]
        transcript.write_text("\n".join(map(json.dumps, rows)))
        fields = {"session_id": "a", "transcript_path": str(transcript)}
        self.compact_hook("PostCompact", config, trigger="auto", **fields)
        first = self.compact_hook("UserPromptSubmit", config, **fields)
        self.assertIn("КОНТЕКСТ СЖАТ", first.stdout)
        for _ in range(2):
            result = self.compact_hook("UserPromptSubmit", config, **fields)
            self.assertIn("index.md", result.stdout)
            self.assertNotIn("AGENTS.md", result.stdout)
        self.assertEqual(self.compact_hook("UserPromptSubmit", config, **fields).stdout, "")

        self.compact_hook("PostCompact", config, trigger="manual", **fields)
        self.compact_hook("UserPromptSubmit", config, **fields)
        rows.extend([
            record("function_call", name="read_file", arguments="index.md", call_id="second"),
            record("function_call_output", output="Тест", call_id="second"),
        ])
        transcript.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
        self.assertEqual(self.compact_hook("UserPromptSubmit", config, **fields).stdout, "")

    def test_codex_failed_reload_retries_after_manifest_fix(self):
        manifest = self.root / ".discipline-start.json"
        manifest.write_text('["../outside.md"]')
        self.install("--apply")
        config = ".codex/hooks.json"
        self.compact_hook("PostCompact", config, session_id="a", trigger="auto")
        invalid = self.compact_hook("UserPromptSubmit", config, session_id="a")
        self.assertNotEqual(invalid.returncode, 0)
        self.assertEqual(invalid.stdout, "")
        (self.root / "AGENTS.md").write_text("Данные проекта", encoding="utf-8")
        manifest.write_text('["AGENTS.md"]')
        fixed = self.compact_hook("UserPromptSubmit", config, session_id="a")
        self.assertIn("Данные проекта", fixed.stdout)

    def test_large_startup_file_requests_full_read_without_excerpt(self):
        (self.root / "AGENTS.md").write_text("EXCESS" * 9000)
        self.install("--apply")
        result = self.compact_hook("SessionStart", ".claude/settings.json", source="compact")
        output = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("ПРОЧИТАЙ ИНСТРУМЕНТОМ ЦЕЛИКОМ", output)
        self.assertNotIn("EXCESS", output)

    def test_invalid_settings_refused_without_changes(self):
        p = self.root / ".claude/settings.json"; p.parent.mkdir(); p.write_text("bad-json")
        self.assertNotEqual(self.install("--apply", check=False).returncode, 0)
        self.assertEqual(p.read_text(), "bad-json")
        self.assertFalse((self.root / ".claude/discipline-hooks").exists())

    def test_malformed_hook_record_refused_before_backup(self):
        p = self.root / ".claude/settings.json"; p.parent.mkdir()
        p.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [42]}]}}))
        before = p.read_bytes()
        self.assertNotEqual(self.install("--apply", check=False).returncode, 0)
        self.assertEqual(p.read_bytes(), before)
        self.assertFalse((self.root / ".claude/discipline-hook-backups").exists())

    def test_empty_foreign_events_survive(self):
        p = self.root / ".claude/settings.json"; p.parent.mkdir()
        original = {"hooks": {"SessionStart": [], "UserPromptSubmit": []}}
        p.write_text(json.dumps(original)); self.install("--apply"); self.install("--apply"); self.install("--remove")
        self.assertEqual(json.loads(p.read_text()), original)

    def test_foreign_command_merely_mentioning_pack_survives(self):
        p = self.root / ".claude/settings.json"; p.parent.mkdir()
        fake = "echo " + str(self.root / ".claude/discipline-hooks/gate.py") + " --hook-pack discipline-v1"
        original = {"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": fake}]}]}}
        p.write_text(json.dumps(original)); self.install("--apply"); self.install("--remove")
        self.assertEqual(json.loads(p.read_text()), original)

    def test_unowned_directory_refused(self):
        dest = self.root / ".claude/discipline-hooks"; dest.mkdir(parents=True); note = dest / "keep.txt"; note.write_text("foreign")
        for mode in [(), ("--apply",), ("--remove",)]:
            self.assertNotEqual(self.install(*mode, check=False).returncode, 0)
            self.assertEqual(note.read_text(), "foreign")

    def test_extra_file_inside_owned_directory_refused(self):
        self.install("--apply")
        dest = self.root / ".claude/discipline-hooks"; note = dest / "personal.txt"; note.write_text("foreign")
        before = (self.root / ".claude/settings.json").read_bytes()
        for mode in ["--apply", "--remove"]:
            self.assertNotEqual(self.install(mode, check=False).returncode, 0)
            self.assertEqual(note.read_text(), "foreign")
            self.assertEqual((self.root / ".claude/settings.json").read_bytes(), before)

    def test_nested_symlink_refused_without_following(self):
        self.install("--apply")
        out = Path(self.temp.name) / "outside.txt"; out.write_text("not-package-data")
        p = self.root / ".claude/discipline-hooks/rules/extra.md"; p.symlink_to(out)
        self.assertNotEqual(self.install("--apply", check=False).returncode, 0)
        self.assertEqual(out.read_text(), "not-package-data")

    def test_partial_write_failure_rolls_back(self):
        self.install("--apply")
        paths = [self.root / ".claude/settings.json", self.root / ".codex/hooks.json"]
        before = {p: p.read_bytes() for p in paths}
        write = installer.write_atomic
        calls = []
        def fail_second(*args, **kwargs):
            calls.append(1)
            if len(calls) == 2: raise OSError("injected second-config failure")
            return write(*args, **kwargs)
        with mock.patch.object(sys, "argv", ["install.py", str(self.root), "--apply"]), mock.patch.object(installer, "write_atomic", fail_second):
            with self.assertRaises(OSError): installer.main()
        for p in paths: self.assertEqual(p.read_bytes(), before[p])
        self.assertTrue((self.root / ".claude/discipline-hooks/.discipline-pack.json").exists())

    def test_config_symlink_refused(self):
        p = self.root / ".claude"; p.mkdir(); out = Path(self.temp.name) / "outside.json"; out.write_text("{}")
        (p / "settings.json").symlink_to(out)
        self.assertNotEqual(self.install("--apply", check=False).returncode, 0)
        self.assertEqual(out.read_text(), "{}")

    def test_safety_uses_fake_commands_only(self):
        for command, expected in [("git reset --hard", 2), ("rm -rf /", 2), ("ls -la", 0), ("python3 --version", 0)]:
            r = subprocess.run([sys.executable, str(BASE / "hooks/safety.py")],
                               input=json.dumps({"tool_input": {"command": command}}), capture_output=True, text=True)
            self.assertEqual(r.returncode, expected, r.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
