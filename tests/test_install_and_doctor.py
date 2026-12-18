"""Installer and diagnostic CLI tests with a temporary Gemini home."""

import importlib.util
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from argparse import Namespace
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

from platform_fixture import WINDOWS, environment, platform_shell, script_executable
from test_v2_core import MODELS, routing, store

ROOT = Path(__file__).resolve().parent.parent
INSTALL = ROOT / "scripts" / "install.py"
WRAPPER = ROOT / "scripts" / "install.sh"
DOCTOR = ROOT / "scripts" / "doctor.py"
EXAMPLE = ROOT / "config" / "mcp_config.example.json"
RULES_SOURCE = ROOT / "config" / "GEMINI.md"
START = "<!-- codex-castor:start -->"
END = "<!-- codex-castor:end -->"
OTHER_CONFIG = {
    "preferences": {"unicode": "用户"},
    "mcpServers": {"other-mcp": {"command": "other", "args": ["--hello"]}},
}
OTHER_HOOKS = {
    "impeccable": {"PreInvocation": [{"type": "command", "command": "other-hook", "timeout": 15}]},
}


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def load_module(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ScriptTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="codex-castor-install-tests-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.gemini = self.home / ("Gemini 的配置 & logs" if WINDOWS else "Gemini's config")
        self.config = self.gemini / "config" / "mcp_config.json"
        self.backup = self.config.with_suffix(".json.bak")
        self.hooks = self.config.with_name("hooks.json")
        self.hooks_backup = self.hooks.with_suffix(".json.bak")
        self.rules = self.gemini / "GEMINI.md"
        self.cli_settings = self.gemini / "antigravity-cli" / "settings.json"
        self.state = self.gemini / "codex-castor"
        self.install_dir = self.gemini / "config" / "codex-castor"
        self.skill = self.gemini / "config" / "skills" / "codex-orchestrator"
        self.artifacts = {
            self.install_dir / "server.py": ROOT / "mcp" / "server.py",
            self.install_dir / "composer_bridge.py": ROOT / "mcp" / "composer_bridge.py",
            self.install_dir / "composer_widget.js": ROOT / "mcp" / "composer_widget.js",
            **{self.install_dir / name: ROOT / "mcp" / name
               for name in ("v2_store.py", "v2_projection.py", "v2_routing.py")},
            self.install_dir / "telemetry.py": ROOT / "mcp" / "telemetry.py",
            self.install_dir / "castor_platform.py": ROOT / "mcp" / "castor_platform.py",
            self.install_dir / "windows_process.py": ROOT / "mcp" / "windows_process.py",
            self.install_dir / "analytics.py": ROOT / "scripts" / "analytics.py",
            self.install_dir / "watch.py": ROOT / "scripts" / "watch.py",
            self.install_dir / "watch_tui.py": ROOT / "scripts" / "watch_tui.py",
            self.install_dir / "hook.py": ROOT / "scripts" / "hook.py",
            self.install_dir / "report.schema.json": ROOT / "mcp" / "report.schema.json",
            self.skill / "SKILL.md": ROOT / "skills" / "codex-orchestrator" / "SKILL.md",
        }
        self.codex = self.version_script(self.root / "bin" / "codex", "codex mock 1.2.3")
        self.env = {
            **environment(),
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "CODEX_BIN": str(self.codex),
            "CODEX_HOME": str(self.root / "codex-home"),
            "CODEX_CASTOR_STATE_DIR": str(self.root / "unused-runtime-state"),
            "PATH": os.pathsep.join((str(self.codex.parent), os.environ.get("PATH") or os.defpath)),
        }
        self.env.pop("CODEX_CASTOR_MONITOR_HTML", None)
        self.env.pop("CODEX_CASTOR_DISABLE_COMPOSER_UI", None)
        self.env["ANTIGRAVITY_CDP_PORT_FILE"] = str(self.root / "DevToolsActivePort")

    def version_script(self, path, message, code=0):
        if WINDOWS:
            return script_executable(path, f"import sys\nassert sys.argv[1:] == ['--version']\nprint({message!r})\nsys.exit({code})\n")
        return script_executable(path,
            f'#!/bin/sh\n[ "$#" -eq 1 ] && [ "$1" = "--version" ] || exit 99\n'
            f"printf '%s\\n' '{message}'\nexit {code}\n",
        )

    def run_script(self, script, *args, expected=0, env=None, python=sys.executable):
        command = [str(script)] if script == WRAPPER else [python, str(script)]
        result = subprocess.run(
            [*command, "--gemini-dir", str(self.gemini), *map(str, args)],
            env=self.env if env is None else env,
            cwd=self.root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=25,
        )
        self.assertEqual(result.returncode, expected, f"{result.stdout}\n{result.stderr}")
        return result

    def doctor(self, *args, expected=0, env=None):
        result = self.run_script(DOCTOR, "--json", *args, expected=expected, env=env)
        report = json.loads(result.stdout)
        self.assertIs(report["ok"], expected == 0)
        return {item["name"]: item for item in report["checks"]}

    def seed_user_config(self):
        self.config.parent.mkdir(parents=True, exist_ok=True)
        original = json.dumps(OTHER_CONFIG, ensure_ascii=False).encode("utf-8")
        self.config.write_bytes(original)
        return original

    def seed_user_hooks(self):
        self.hooks.parent.mkdir(parents=True, exist_ok=True)
        original = json.dumps(OTHER_HOOKS).encode("utf-8")
        self.hooks.write_bytes(original)
        return original

    def run_installed_hook(self, python):
        target = self.install_dir / "hook.py"
        hook = shlex.quote(str(target))
        from castor_platform import python_shell_command

        command = (python_shell_command(python, target) if WINDOWS else
                   f"[ ! -f {hook} ] || {shlex.quote(str(python))} {hook}")
        expected = {"PreInvocation": [{
            "type": "command", "command": command, "timeout": 5,
        }]}
        actual = read_json(self.hooks)["codex-castor"]
        self.assertEqual(actual, expected)
        transcript = self.root / "transcript.jsonl"
        transcript.touch()
        payload = {"conversationId": "install-test", "transcriptPath": str(transcript), "hookEventName": "PreInvocation"}
        result = subprocess.run(
            platform_shell(actual["PreInvocation"][0]["command"]),
            env=self.env, cwd=self.root, input=json.dumps(payload), text=True, capture_output=True, timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "{}\n")
        self.assertEqual(result.stderr, "")
        state = Path(self.env["CODEX_CASTOR_STATE_DIR"]) / "v2" / "hook_state" / "install-test.json"
        self.assertEqual(read_json(state)["transcript_path"], str(transcript))

    def installer_with_ui_assets(self):
        repo = self.root / "fixture-sources"
        for source in (INSTALL, RULES_SOURCE, *self.artifacts.values()):
            target = repo / source.relative_to(ROOT)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        (repo / "mcp" / "monitor.html").write_text(
            "<!doctype html><title>Fixture monitor</title><p>Codex Castor Monitor</p>", encoding="utf-8",
        )
        (repo / "scripts" / "statusline.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
        return repo / "scripts" / "install.py"

    def snapshot(self):
        entries = {}
        for path in self.gemini.rglob("*"):
            contents = path.readlink() if path.is_symlink() else path.read_bytes() if path.is_file() else None
            info = path.lstat()
            entries[path.relative_to(self.gemini)] = (contents, info.st_mtime_ns, info.st_mode)
        return entries

    def test_fresh_install_matches_example_and_preserves_python_executable(self):
        python = Path(sys.executable)
        if not WINDOWS:
            python = self.root / "venv" / "bin" / "python3"
            python.parent.mkdir(parents=True)
            python.symlink_to(sys.executable)
        result = self.run_script(INSTALL, "--python", python, "--codex-bin", self.codex)
        self.assertIn("scripts/doctor.py", result.stdout)
        for target, source in self.artifacts.items():
            self.assertFalse(target.is_symlink())
            self.assertEqual(target.read_bytes(), source.read_bytes())
        analytics = self.install_dir / "analytics.py"
        if not WINDOWS:
            self.assertEqual((self.install_dir / "server.py").stat().st_mode & 0o777, 0o755)
            self.assertEqual((self.install_dir / "telemetry.py").stat().st_mode & 0o777, 0o644)
            for filename in ("composer_bridge.py", "composer_widget.js"):
                self.assertEqual((self.install_dir / filename).stat().st_mode & 0o777, 0o644)
            self.assertEqual(analytics.stat().st_mode & 0o777, 0o755)
            self.assertEqual((self.install_dir / "hook.py").stat().st_mode & 0o777, 0o755)
        self.run_installed_hook(python)
        command = [str(python), str(analytics)] if WINDOWS else [str(analytics)]
        result = subprocess.run([*command, "--help"], cwd=self.root, env=self.env, capture_output=True,
                                text=True, timeout=5, check=True)
        self.assertIn("{summary,feedback,export}", result.stdout)
        expected = read_json(EXAMPLE)
        entry = expected["mcpServers"]["codex-castor"]
        backgrounds = {name: tool["background"] for name, tool in entry["tools"].items()}
        self.assertEqual(len(backgrounds), 10)
        self.assertEqual(backgrounds, load_module(DOCTOR).TOOL_BACKGROUNDS)
        self.assertEqual(backgrounds["codex_settings"], "off")
        self.assertEqual({name for name, mode in backgrounds.items() if mode == "always"},
                         {"codex_dispatch", "codex_resume"})
        entry["command"] = str(python)
        entry["args"] = [str(self.install_dir / "server.py")]
        entry["env"]["CODEX_BIN"] = str(self.codex)
        actual = read_json(self.config)
        self.assertEqual(actual, expected)
        self.assertEqual(self.config.read_text(encoding="utf-8"), json.dumps(actual, ensure_ascii=False, indent=2) + "\n")
        expected_rules = f"{START}\n{RULES_SOURCE.read_text().rstrip()}\n{END}\n"
        self.assertEqual(self.rules.read_text(), expected_rules)
        self.assertFalse(self.backup.exists())
        self.assertFalse(self.hooks_backup.exists())

    def test_default_python_keeps_virtual_environment_and_path_finds_codex(self):
        env = {key: value for key, value in self.env.items() if key != "CODEX_BIN"}
        venv = self.root / "test-venv"
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], env=env, check=True, timeout=25)
        python = venv / ("Scripts/python.exe" if WINDOWS else "bin/python3")
        self.run_script(INSTALL, env=env, python=str(python))
        entry = read_json(self.config)["mcpServers"]["codex-castor"]
        self.assertEqual(entry["command"], str(python))
        self.assertEqual(entry["env"]["CODEX_BIN"], str(self.codex))

    def test_merge_backup_and_second_install_are_idempotent(self):
        previous_config = self.seed_user_config()
        previous_hooks = self.seed_user_hooks()
        user_rules = b"# My rules\r\nKeep existing whitespace.  \r\n"
        self.rules.write_bytes(user_rules)
        self.run_script(INSTALL)
        installed = read_json(self.config)
        self.assertEqual(installed["preferences"], OTHER_CONFIG["preferences"])
        self.assertEqual(installed["mcpServers"]["other-mcp"], OTHER_CONFIG["mcpServers"]["other-mcp"])
        self.assertEqual(self.backup.read_bytes(), previous_config)
        installed_hooks = read_json(self.hooks)
        self.assertIn("codex-castor", installed_hooks)
        self.assertEqual({name: entry for name, entry in installed_hooks.items() if name != "codex-castor"}, OTHER_HOOKS)
        self.assertEqual(self.hooks_backup.read_bytes(), previous_hooks)
        self.assertTrue(self.rules.read_bytes().startswith(user_rules + b"\n\n"))
        snapshot = self.snapshot()
        self.run_script(INSTALL)
        self.assertEqual(self.snapshot(), snapshot)
        self.assertEqual(self.rules.read_text().count(START), 1)
        self.assertEqual(self.rules.read_text().count(END), 1)

    def test_blank_mcp_config_is_treated_as_empty(self):
        self.config.parent.mkdir(parents=True, exist_ok=True)
        self.config.write_bytes(b"")
        missing = self.doctor(expected=1)["mcp_config"]
        self.assertEqual(missing["status"], "FAIL")
        self.assertNotIn("Expecting value", missing["message"])

        for blank in (b"", b" \r\n\t", b"\xef\xbb\xbf"):
            with self.subTest(blank=blank):
                self.config.write_bytes(blank)
                self.run_script(INSTALL, "--codex-bin", self.codex)
                entry = read_json(self.config)["mcpServers"]["codex-castor"]
                self.assertEqual(entry["timeoutSeconds"], -1)
                self.assertEqual(self.doctor()["mcp_config"]["status"], "PASS")

    def test_existing_markers_are_updated_without_changing_surrounding_bytes(self):
        self.gemini.mkdir()
        before = b"  My rules  \r\n\r\n"
        after = b"\r\n\r\nAdditional rules  \r\n"
        self.rules.write_bytes(before + f"{START}\r\nold\r\n{END}".encode() + after)
        self.run_script(INSTALL)
        content = self.rules.read_bytes()
        self.assertEqual(content, before + START.encode() + b"\n" + RULES_SOURCE.read_bytes() + END.encode() + after)
        self.run_script(INSTALL, "--uninstall")
        self.assertEqual(self.rules.read_bytes(), before + b"Additional rules  \r\n")

    def test_legacy_rules_are_upgraded_without_duplication(self):
        self.gemini.mkdir()
        self.rules.write_text("\n" + RULES_SOURCE.read_text() + "\n", encoding="utf-8")
        self.run_script(INSTALL)
        self.assertEqual(self.rules.read_text(), f"{START}\n{RULES_SOURCE.read_text()}{END}\n")
        self.run_script(INSTALL, "--uninstall")
        self.assertFalse(self.rules.exists())

    def test_previous_unmarked_rules_are_upgraded_without_stale_reply_instructions(self):
        installer = load_module(INSTALL)
        self.gemini.mkdir()
        source = RULES_SOURCE.read_text(encoding="utf-8")
        previous = """# Gemini and Codex Castor v2

Use the `codex-orchestrator` skill and `codex-castor` MCP server for implementation, refactoring, substantial fixes and tests. Handle design, specifications, small edits, independent acceptance and user communication directly. Respect requests to implement personally.

1. Before **every** `codex_dispatch` or `codex_resume`, call `codex_route` with `workdir`, `kind`, `intent`, `work_kind`, `complexity`, `risk_level` and a fresh `operation_key`. Pass the returned `decision_id` and `operation_key` to execution. Omitted model and effort use `recommended_route`. Every deviation requires `override_reason`, including `selection_origin="user_specified"`. Hard constraints always apply.
2. Start the tool summary with `[model·effort]`. Use separate managed worktrees for parallel workers in one repository. Announce the scope and route, then yield or do unrelated work. Wait for automatic wakeup without polling, sleeping or scheduling timers. Use `codex_status` or `codex_monitor` on request.
3. Inspect the diff and verify the result independently. For each deliverable call `codex_review` with its `round_id` and exactly one action from `accept_final`, `accept_phase`, `reject` or `block`. Use `stop_goal` with a reason to close unfinished work. Record the verification result, objective `root_cause` where applicable and any reviewer rework with `minor_fix_applied`. Never self-rate `routing_fit`.
4. To repair delivered work, first revise its review with `codex_review(action="reject")`, then `codex_route(kind="resume", intent="repair", goal_id=..., task_id=...)` and `codex_resume`. For new scope in the same session use `codex_route(kind="resume", intent="new_goal", task_id=...)` for a fresh recommendation and a separate Goal.
5. Only humans provide feedback in Codex Monitor or the CLI. Never call `codex_feedback` as the orchestrator. The hook links conversations and displays wakeups. It captures no first reply (`user_first_prompt`). Star ratings and free tags are unsupported.
6. Routing and `auto_override` follow the user's `routing_policy` allowlist in `~/.gemini/codex-castor/settings.json`. Only an explicit user request recorded as `selection_origin="user_specified"` with an `override_reason` can bypass the allowlist for one round. Never call `codex_settings` as the orchestrator.
7. Use `continue` only after `accept_phase` on the latest round. Retry the latest failed attempt with `retry_of_round_id`. Relay any `codex_route` warnings to the user in their language when announcing the route. These are advisory. Proceed without waiting for confirmation or changing settings.
8. When the user discards unfinished work, cancel any active execution and wait for settlement. Call `codex_review(action="stop_goal", round_id=..., stop_kind="abandoned", stop_reason=...)` on the latest attempt. Use `abandoned` for withdrawn or changed scope, external obstacles or uncertainty. Use `failed` only when execution failed to meet still-valid requirements. Stopping waives outstanding reviews. Start replacement work with `new_goal`. Git rollback alone does not stop a Goal.
"""
        versions = [source, previous] + [previous.partition(f"\n{n}. ")[0] + "\n" for n in (6, 7, 8)]
        for template in versions:
            for newline in ("\n", "\r\n"):
                with self.subTest(previous=template == previous, newline=repr(newline)):
                    legacy = f"{template}{installer.LEGACY_REPLY_RULE}\n"
                    self.rules.write_bytes(legacy.replace("\n", newline).encode("utf-8"))
                    self.run_script(INSTALL)
                    self.assertEqual(self.rules.read_text(encoding="utf-8"), f"{START}\n{source}{END}\n")

        custom = previous.replace("Respect requests", "Custom rule. Respect requests")
        self.rules.write_text(custom, encoding="utf-8")
        self.run_script(INSTALL)
        self.assertTrue(self.rules.read_text(encoding="utf-8").startswith(custom))

    def test_wrapper_and_symlink_mode_can_switch_back_to_copies(self):
        if WINDOWS:
            probe = self.root / "symlink-probe"
            try:
                probe.symlink_to(INSTALL)
            except OSError as exc:
                if getattr(exc, "winerror", None) != 1314:
                    raise
                result = self.run_script(INSTALL, "--symlink", expected=1)
                self.assertIn("Windows Developer Mode", result.stderr)
                self.assertFalse(self.config.exists())
                return
        self.run_script(INSTALL if WINDOWS else WRAPPER, "--symlink", "--skip-gemini-md", "--python", sys.executable)
        for target, source in self.artifacts.items():
            self.assertTrue(target.is_symlink())
            self.assertEqual(target.resolve(), source)
        self.run_installed_hook(sys.executable)
        snapshot = self.snapshot()
        self.run_script(INSTALL, "--symlink", "--skip-gemini-md", "--python", sys.executable)
        self.assertEqual(self.snapshot(), snapshot)
        self.assertFalse(self.rules.exists())
        self.run_script(INSTALL, "--skip-gemini-md")
        for target, source in self.artifacts.items():
            self.assertFalse(target.is_symlink())
            self.assertEqual(target.read_bytes(), source.read_bytes())
        self.run_script(INSTALL, "--symlink", "--skip-gemini-md")
        self.assertTrue(all(target.is_symlink() for target in self.artifacts))

    def test_dry_run_leaves_fresh_and_existing_homes_untouched(self):
        fresh = self.run_script(INSTALL, "--dry-run")
        self.assertIn("Dry run", fresh.stdout)
        self.assertIn(str(self.config), fresh.stdout)
        self.assertIn(str(self.hooks), fresh.stdout)
        self.assertFalse(self.gemini.exists())

        self.seed_user_config()
        self.seed_user_hooks()
        self.rules.write_text("Personal rules\n", encoding="utf-8")
        original = self.snapshot()
        plan = self.run_script(INSTALL, "--dry-run", "--symlink")
        self.assertIn(str(self.backup), plan.stdout)
        self.assertIn(str(self.hooks_backup), plan.stdout)
        self.assertEqual(self.snapshot(), original)
        self.run_script(INSTALL)
        self.state.mkdir()
        installed = self.snapshot()
        plan = self.run_script(INSTALL, "--dry-run", "--uninstall", "--purge-state")
        self.assertIn(str(self.state), plan.stdout)
        self.assertEqual(self.snapshot(), installed)

    def test_uninstall_keeps_other_entries_and_state_then_purges_explicitly(self):
        self.seed_user_config()
        self.seed_user_hooks()
        user_rules = "Personal rules  \n"
        self.rules.write_text(user_rules, encoding="utf-8")
        self.install_state()
        self.run_script(INSTALL, *(() if WINDOWS else ("--symlink",)))
        previous_config = self.config.read_bytes()
        previous_hooks = self.hooks.read_bytes()
        result = self.run_script(INSTALL, "--uninstall")
        self.assertIn("Runtime state preserved", result.stdout)
        self.assertFalse(self.install_dir.exists())
        self.assertFalse(self.skill.exists())
        self.assertEqual(read_json(self.config), OTHER_CONFIG)
        self.assertEqual(self.backup.read_bytes(), previous_config)
        self.assertEqual(read_json(self.hooks), OTHER_HOOKS)
        self.assertEqual(self.hooks_backup.read_bytes(), previous_hooks)
        self.assertEqual(self.rules.read_text(), user_rules)
        self.assertTrue((self.state / "tasks" / "task.json").is_file())

        preserved = self.snapshot()
        self.run_script(INSTALL, "--uninstall")
        self.assertEqual(self.snapshot(), preserved)
        self.run_script(INSTALL, "--uninstall", "--purge-state")
        self.assertFalse(self.state.exists())
        self.assertEqual(read_json(self.config), OTHER_CONFIG)
        self.assertEqual(self.rules.read_text(), user_rules)

    def test_install_monitor_and_optional_statusline_with_fresh_settings(self):
        installer = self.installer_with_ui_assets()
        self.run_script(installer, "--install-statusline", "--dry-run")
        self.assertFalse(self.gemini.exists())
        self.run_script(installer, "--install-statusline")
        source_monitor = installer.parent.parent / "mcp" / "monitor.html"
        self.assertEqual((self.install_dir / "monitor.html").read_bytes(), source_monitor.read_bytes())
        statusline = self.install_dir / "statusline.py"
        self.assertEqual(statusline.read_bytes(), installer.with_name("statusline.py").read_bytes())
        if not WINDOWS:
            self.assertEqual(statusline.stat().st_mode & 0o777, 0o755)
        from castor_platform import python_shell_command

        expected = python_shell_command(sys.executable, statusline) if WINDOWS else shlex.quote(str(statusline))
        self.assertEqual(read_json(self.cli_settings)["statusLine"], {
            "type": "command", "command": expected, "enabled": True, "stack_with_default": True,
        })
        self.assertFalse(self.cli_settings.with_suffix(".json.bak").exists())
        self.assertEqual(self.doctor()["cli_statusline"]["status"], "PASS")
        snapshot = self.snapshot()
        self.run_script(installer, "--install-statusline")
        self.assertEqual(self.snapshot(), snapshot)

    def test_statusline_force_backup_uninstall_and_third_party_preservation(self):
        installer = self.installer_with_ui_assets()
        self.cli_settings.parent.mkdir(parents=True)
        third_party = {
            "other": {"theme": "dark"},
            "statusLine": {"type": "command", "command": "/custom/statusline.py", "enabled": False},
        }
        self.cli_settings.write_text(json.dumps(third_party), encoding="utf-8")
        original = self.cli_settings.read_bytes()
        snapshot = self.snapshot()
        refused = self.run_script(installer, "--install-statusline", expected=1)
        self.assertIn("custom statusLine.command", refused.stderr)
        self.assertIn("--force-statusline", refused.stderr)
        self.assertEqual(self.snapshot(), snapshot)

        self.run_script(installer, "--uninstall")
        self.assertEqual(self.cli_settings.read_bytes(), original)
        backup = self.cli_settings.with_suffix(".json.bak")
        self.assertFalse(backup.exists())
        self.run_script(installer, "--install-statusline", "--force-statusline")
        self.assertEqual(backup.read_bytes(), original)
        installed = read_json(self.cli_settings)
        self.assertEqual(installed["other"], third_party["other"])
        self.assertTrue(installed["statusLine"]["stack_with_default"])
        installed["statusLine"].update(enabled=False, additional="keep")
        self.cli_settings.write_text(json.dumps(installed), encoding="utf-8")
        before_removal = self.cli_settings.read_bytes()
        self.run_script(installer, "--uninstall")
        self.assertEqual(read_json(self.cli_settings), {
            "other": third_party["other"],
            "statusLine": {"type": "", "command": "", "enabled": False, "additional": "keep"},
        })
        self.assertEqual(backup.read_bytes(), before_removal)
        self.assertFalse((self.install_dir / "statusline.py").exists())

    def test_hook_and_statusline_keep_literal_shell_paths(self):
        self.gemini = self.home / "Gemini %CASTOR_TEST_MARKER%! '审阅"
        self.env["CASTOR_TEST_MARKER"] = "must not expand"
        self.run_script(INSTALL, "--install-statusline")
        install_dir = self.gemini / "config" / "codex-castor"
        hooks = read_json(install_dir.parent / "hooks.json")
        hook_command = hooks["codex-castor"]["PreInvocation"][0]["command"]
        settings = self.gemini / "antigravity-cli" / "settings.json"
        status_command = read_json(settings)["statusLine"]["command"]
        transcript = self.root / "转录.jsonl"
        transcript.touch()
        state = Path(self.env["CODEX_CASTOR_STATE_DIR"])
        payload = {"conversationId": "windows-shell", "transcriptPath": str(transcript)}
        hook = subprocess.run(platform_shell(hook_command), input=json.dumps(payload), cwd=self.root,
                              env=self.env, capture_output=True, encoding="utf-8", timeout=10, check=True)
        self.assertEqual(hook.stdout, "{}\n")
        saved = read_json(state / "v2" / "hook_state" / "windows-shell.json")
        self.assertEqual(saved["transcript_path"], str(transcript))
        (self.home / "models_cache.json").write_text(json.dumps({"models": MODELS}), encoding="utf-8")
        with closing(store.open_db(state)) as db:
            decision = routing.route_decision(db, workdir=self.root, kind="dispatch", intent="new_goal",
                                              work_kind="analysis_review", complexity="standard", codex_home=self.home)
            row, _ = store.admit_round(
                db, decision_id=decision["decision_id"], operation_key=decision["operation_key"],
                task_id="live", requested_workdir=self.root, selection_origin="recommended",
                selected_model=decision["recommended_model"], selected_effort=decision["recommended_effort"])
            store.mark_round_running(db, row["round_id"], pid=os.getpid())
            store.update_round_progress(db, row["round_id"], current_activity="审阅")
        line = subprocess.run(platform_shell(status_command), input='{"terminal_width":120}', cwd=self.root,
                              env=self.env, capture_output=True, encoding="utf-8", timeout=10, check=True)
        self.assertIn("审阅", line.stdout)
        checks = self.doctor()
        self.assertEqual(checks["hooks_config"]["status"], "PASS")
        self.assertEqual(checks["cli_statusline"]["status"], "PASS")
        self.run_script(INSTALL, "--uninstall")
        self.assertEqual(read_json(settings)["statusLine"]["command"], "")

    def install_state(self):
        (self.state / "tasks").mkdir(parents=True)
        (self.state / "worktrees").mkdir()
        (self.state / "tasks" / "task.json").write_text("{}", encoding="utf-8")

    def test_skip_rules_applies_to_install_and_uninstall(self):
        self.gemini.mkdir()
        original = f"# User\n\n{START}\nold rules\n{END}\n"
        self.rules.write_text(original, encoding="utf-8")
        self.run_script(INSTALL, "--skip-gemini-md")
        self.assertEqual(self.rules.read_text(), original)
        self.run_script(INSTALL, "--uninstall", "--skip-gemini-md")
        self.assertEqual(self.rules.read_text(), original)

    def test_purge_state_requires_uninstall(self):
        self.install_state()
        original = self.snapshot()
        result = self.run_script(INSTALL, "--purge-state", expected=2)
        self.assertIn("--purge-state requires --uninstall", result.stderr)
        self.assertEqual(self.snapshot(), original)

    def test_cdp_shortcut_flag_validation(self):
        for flags, message in (
            (("--install-cdp-shortcut", "--uninstall"), "cannot be used with --uninstall"),
            (("--antigravity-exe", "dummy.exe"), "--antigravity-exe requires --install-cdp-shortcut"),
            (("--shortcut-dir", "shortcuts"), "--shortcut-dir requires --install-cdp-shortcut"),
        ):
            with self.subTest(flags=flags):
                result = self.run_script(INSTALL, *flags, expected=2)
                self.assertIn(message, result.stderr)
        if not WINDOWS:
            result = self.run_script(INSTALL, "--install-cdp-shortcut", expected=1)
            self.assertIn("only supported on Windows", result.stderr)
        self.assertFalse(self.gemini.exists())

    def test_find_antigravity_executable(self):
        installer = load_module(INSTALL)
        local = self.root / "Local"
        programs = self.root / "Program Files"
        user_exe = local / "Programs" / "Antigravity" / "Antigravity.exe"
        system_exe = programs / "Antigravity" / "Antigravity.exe"
        for path in (user_exe, system_exe):
            path.parent.mkdir(parents=True)
            path.touch()
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home),
                                          "LOCALAPPDATA": str(local), "ProgramFiles": str(programs),
                                          "ProgramFiles(x86)": str(self.root / "x86")}, clear=True):
            self.assertEqual(installer.find_antigravity_exe(), user_exe)
            self.assertEqual(installer.find_antigravity_exe(system_exe), system_exe)
            user_exe.unlink()
            self.assertEqual(installer.find_antigravity_exe(), system_exe)
            fallback = self.root / "Other '安装" / "Antigravity.exe"
            fallback.parent.mkdir()
            fallback.touch()
            system_exe.unlink()
            shortcuts = [self.root / name / "入口" / "Antigravity.lnk"
                         for name in ("broken", "missing", "other", "valid")]
            for shortcut in shortcuts:
                shortcut.parent.mkdir(parents=True)
                shortcut.touch()
            with mock.patch.object(installer.windows_process, "shortcut_search_dirs",
                                   return_value=[shortcut.parent.parent for shortcut in shortcuts]) as search, \
                 mock.patch.object(installer.windows_process, "read_shortcut", side_effect=[
                     OSError("invalid shortcut"),
                     {"target_path": str(self.root / "missing" / "Antigravity.exe")},
                     {"target_path": str(self.codex)},
                     {"target_path": str(fallback)},
                 ]) as read:
                self.assertIsNone(installer.find_antigravity_exe(probe_shortcuts=False))
                search.assert_not_called()
                read.assert_not_called()
                self.assertEqual(installer.find_antigravity_exe(), fallback)
                search.assert_called_once_with()
                self.assertEqual(read.call_args_list, [mock.call(shortcut) for shortcut in shortcuts])
            with mock.patch.object(installer.windows_process, "shortcut_search_dirs", return_value=[]):
                with self.assertRaisesRegex(ValueError, "--antigravity-exe"):
                    installer.find_antigravity_exe()
        for invalid in (self.root, self.root / "missing.exe", __file__):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "existing Antigravity .exe"):
                installer.find_antigravity_exe(invalid)

    def test_cdp_shortcut_install_dry_run_move_and_uninstall(self):
        installer = load_module(INSTALL)
        exe = self.root / "An app '安装 %!"
        exe.mkdir()
        exe = exe / "Antigravity.EXE"
        exe.touch()
        first = self.root / "first shortcuts"
        second = self.root / "second shortcuts"
        name = installer.WINDOWS_CDP_SHORTCUT_NAME
        metadata = self.install_dir / "windows-shortcut.json"

        def create(path, target):
            self.assertEqual(target, exe)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()

        def invoke(*flags):
            with mock.patch.object(sys, "argv", [
                str(INSTALL), "--gemini-dir", str(self.gemini), "--codex-bin", str(self.codex), *map(str, flags),
            ]), mock.patch("sys.stdout"):
                self.assertEqual(installer.main(), 0)

        with mock.patch.object(installer, "WINDOWS", True), mock.patch.dict(os.environ, self.env, clear=True), \
             mock.patch.object(installer, "create_windows_cdp_shortcut", side_effect=create) as creator, \
             mock.patch.object(installer.windows_process, "shortcut_search_dirs") as search:
            flags = ("--install-cdp-shortcut", "--antigravity-exe", exe, "--shortcut-dir")
            invoke(*flags, first, "--dry-run")
            creator.assert_not_called()
            search.assert_not_called()
            self.assertFalse(self.gemini.exists())
            self.assertFalse(first.exists())
            invoke(*flags, first)
            creator.assert_called_once_with(first / name, exe)
            self.assertEqual(read_json(metadata), {
                "shortcut_path": str(first / name), "target_path": str(exe),
                "arguments": "--remote-debugging-port=0",
            })
            unrelated = first / "Antigravity.lnk"
            unrelated.touch()
            snapshot = self.snapshot()
            invoke(*flags, second, "--dry-run")
            self.assertEqual(self.snapshot(), snapshot)
            self.assertTrue((first / name).is_file())
            self.assertFalse(second.exists())
            invoke(*flags, second)
            self.assertFalse((first / name).exists())
            self.assertTrue(unrelated.is_file())
            self.assertEqual(read_json(metadata)["shortcut_path"], str(second / name))
            invoke("--uninstall", "--dry-run")
            self.assertTrue((second / name).is_file())
            self.assertTrue(metadata.is_file())
            invoke("--uninstall")
            self.assertFalse((second / name).exists())
            self.assertFalse(metadata.exists())
            self.assertTrue(unrelated.is_file())
            # A same-named shortcut elsewhere is left alone without a recorded path.
            (first / name).touch()
            with mock.patch.object(installer, "windows_start_menu", return_value=first):
                invoke("--uninstall")
            self.assertTrue((first / name).is_file())

    def test_cdp_shortcut_uses_native_unicode_paths(self):
        installer = load_module(INSTALL)
        target = self.root / "App %CASTOR_TEST_MARKER%! '安装" / "Antigravity.exe"
        shortcut = self.root / "Start Menu %! '入口" / installer.WINDOWS_CDP_SHORTCUT_NAME
        with mock.patch.object(installer.windows_process, "create_shortcut") as create:
            installer.create_windows_cdp_shortcut(shortcut, target)
        self.assertTrue(shortcut.parent.is_dir())
        create.assert_called_once_with(
            shortcut, target, arguments="--remote-debugging-port=0",
            working_directory=target.parent, icon_path=target, icon_index=0,
            description=installer.WINDOWS_CDP_SHORTCUT_DESCRIPTION,
        )
        error = OSError("Save failed with HRESULT 0x80070005")
        with mock.patch.object(installer.windows_process, "create_shortcut", side_effect=error), \
             self.assertRaisesRegex(ValueError, "Could not create Windows CDP shortcut") as raised:
            installer.create_windows_cdp_shortcut(shortcut, target)
        self.assertIs(raised.exception.__cause__, error)
        self.assertIn(str(shortcut), str(raised.exception))

    def test_uninstall_ignores_invalid_shortcut_metadata(self):
        installer = load_module(INSTALL)
        name = installer.WINDOWS_CDP_SHORTCUT_NAME
        unrelated = self.root / "Antigravity.lnk"
        unrelated.touch()
        directory = self.root / name
        directory.mkdir()
        paths = [unrelated, directory]
        if not WINDOWS:
            link = self.root / "link" / name
            link.parent.mkdir()
            link.symlink_to(unrelated)
            paths.append(link)
        for path in paths:
            with self.subTest(path=path):
                self.install_dir.mkdir(parents=True, exist_ok=True)
                (self.install_dir / "windows-shortcut.json").write_text(
                    json.dumps({"shortcut_path": str(path)}), encoding="utf-8")
                self.assertIsNone(installer.recorded_windows_shortcut(self.install_dir))
                self.run_script(INSTALL, "--uninstall")
                self.assertTrue(path.exists())

    @unittest.skipUnless(WINDOWS, "requires Windows ShellLink COM")
    def test_native_windows_cdp_shortcut(self):
        installer = load_module(INSTALL)
        target = self.root / "App %CASTOR_TEST_MARKER%! '安装" / "Antigravity.exe"
        target.parent.mkdir()
        shutil.copyfile(sys.executable, target)
        shortcuts = self.root / "Start Menu %! '入口"
        shortcut = shortcuts / installer.WINDOWS_CDP_SHORTCUT_NAME
        self.env.pop("CASTOR_TEST_MARKER", None)
        self.run_script(INSTALL, "--install-cdp-shortcut", "--antigravity-exe", target,
                        "--shortcut-dir", shortcuts)
        self.assertTrue(shortcut.is_file())
        discovery_link = shortcuts / "Antigravity.lnk"
        with mock.patch.dict(os.environ, self.env, clear=True):
            properties = installer.windows_process.read_shortcut(shortcut)
            self.assertEqual(properties, {
                "target_path": str(target),
                "arguments": "--remote-debugging-port=0",
                "working_directory": str(target.parent),
                "icon_path": str(target),
                "icon_index": 0,
                "description": installer.WINDOWS_CDP_SHORTCUT_DESCRIPTION,
            })
            installer.windows_process.create_shortcut(discovery_link, target)
            with mock.patch.dict(os.environ, {
                variable: str(self.root / "nonexistent")
                for variable in ("LOCALAPPDATA", "ProgramFiles", "ProgramFiles(x86)")
            }), mock.patch.object(installer.windows_process, "shortcut_search_dirs",
                                  return_value=[shortcuts]):
                self.assertEqual(installer.find_antigravity_exe(), target)
        checks = self.doctor()
        self.assertEqual(checks["composer_cdp"]["status"], "INFO")
        self.assertIn(str(shortcut), checks["composer_cdp"]["message"])
        self.run_script(INSTALL, "--uninstall")
        self.assertFalse(shortcut.exists())
        self.assertTrue(discovery_link.is_file())
        self.assertTrue(target.is_file())

    def test_invalid_json_or_mcp_servers_aborts_install_and_uninstall(self):
        self.run_script(INSTALL)
        for invalid in (b"{broken", b'{"mcpServers": null}', b'{"other": NaN}', b"[]"):
            for flags in ((), ("--uninstall", "--purge-state")):
                with self.subTest(invalid=invalid, flags=flags):
                    self.config.write_bytes(invalid)
                    snapshot = self.snapshot()
                    result = self.run_script(INSTALL, *flags, expected=1)
                    self.assertIn(str(self.config), result.stderr)
                    self.assertEqual(self.snapshot(), snapshot)

    def test_invalid_hooks_json_aborts_install_and_uninstall_before_any_changes(self):
        self.run_script(INSTALL)
        for invalid in (b"{broken", b'{"other": NaN}', b"[]"):
            for flags in (("--symlink",), ("--uninstall", "--purge-state")):
                with self.subTest(invalid=invalid, flags=flags):
                    self.hooks.write_bytes(invalid)
                    snapshot = self.snapshot()
                    result = self.run_script(INSTALL, *flags, expected=1)
                    self.assertIn(str(self.hooks), result.stderr)
                    self.assertEqual(self.snapshot(), snapshot)

    def test_missing_codex_warns_and_leaves_environment_key_unset(self):
        installer = load_module(INSTALL)
        with mock.patch.object(installer, "find_codex", return_value=None), \
                mock.patch.object(sys, "argv", [str(INSTALL), "--gemini-dir", str(self.gemini)]), \
                mock.patch("sys.stdout") as stdout, mock.patch("sys.stderr") as stderr:
            self.assertEqual(installer.main(), 0)
            self.assertTrue(stdout.write.called)
            self.assertIn("Codex executable not found", stderr.write.call_args_list[0].args[0])
        env = read_json(self.config)["mcpServers"]["codex-castor"]["env"]
        self.assertEqual(env, {"PYTHONUNBUFFERED": "1"})

    def test_repo_only_doctor_uses_real_mcp_without_installing(self):
        checks = self.doctor("--repo-only")
        self.assertEqual(set(checks), {
            "python_version", "git_cli", "codex_cli", "repo_files", "mcp_stdio_handshake",
        })
        self.assertTrue(all(item["status"] == "PASS" for item in checks.values()), checks)
        self.assertIn("hook", checks["repo_files"]["message"])
        for endpoint in ("codex_status", "resources/list", "resources/read", "codex_monitor", "codex_route"):
            self.assertIn(endpoint, checks["mcp_stdio_handshake"]["message"])
        self.assertFalse(self.gemini.exists())
        self.assertFalse(Path(self.env["CODEX_CASTOR_STATE_DIR"]).exists())
        self.assertFalse((self.home / ".gemini").exists())

    def test_installed_doctor_passes_after_install_and_fails_cleanly_before(self):
        checks = self.doctor("--codex-bin", self.codex, expected=1)
        for name in ("installed_files", "mcp_config", "hooks_config", "mcp_stdio_handshake"):
            self.assertEqual(checks[name]["status"], "FAIL")
        self.assertEqual(checks["gemini_rules"]["status"], "WARN")
        self.assertEqual(checks["codex_cli"]["status"], "PASS")
        self.assertFalse(self.gemini.exists())

        self.run_script(INSTALL)
        checks = self.doctor("--codex-bin", self.codex)
        self.assertEqual(set(checks), {
            "python_version", "git_cli", "codex_cli", "installed_files", "mcp_config",
            "hooks_config", "gemini_rules", "mcp_stdio_handshake", "cli_statusline", "composer_cdp",
        })
        self.assertEqual(checks.pop("cli_statusline")["status"], "INFO")
        self.assertEqual(checks.pop("composer_cdp")["status"], "INFO")
        self.assertTrue(all(item["status"] == "PASS" for item in checks.values()), checks)
        self.assertFalse(self.state.exists())
        self.assertFalse(Path(self.env["CODEX_CASTOR_STATE_DIR"]).exists())

    def test_doctor_composer_cdp_connected(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path != "/json/list":
                    self.send_error(404)
                    return
                data = json.dumps([{
                    "type": "page", "title": "Antigravity", "url": "http://127.0.0.1:8000/c/test",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:8000/devtools/page/test",
                }, {"type": "worker"}]).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.run_script(INSTALL)
        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                port = server.server_port
                Path(self.env["ANTIGRAVITY_CDP_PORT_FILE"]).write_text(f"{port}\n", encoding="utf-8")
                item = self.doctor()["composer_cdp"]
                self.assertEqual(item["status"], "PASS")
                self.assertIn(f"127.0.0.1:{port} (1 page(s))", item["message"])
            finally:
                server.shutdown()
                thread.join()

    def test_doctor_composer_cdp_disabled(self):
        self.run_script(INSTALL)
        env = {**self.env, "CODEX_CASTOR_DISABLE_COMPOSER_UI": "1"}
        self.assertIn("Disabled by CODEX_CASTOR_DISABLE_COMPOSER_UI=1", self.doctor(env=env)["composer_cdp"]["message"])
        config = read_json(self.config)
        config["mcpServers"]["codex-castor"]["env"]["CODEX_CASTOR_DISABLE_COMPOSER_UI"] = "1"
        self.config.write_text(json.dumps(config), encoding="utf-8")
        item = self.doctor(env=self.env)["composer_cdp"]
        self.assertEqual(item["status"], "INFO")
        self.assertIn("Disabled by CODEX_CASTOR_DISABLE_COMPOSER_UI=1", item["message"])

    def test_doctor_composer_cdp_failed_relaunch(self):
        self.run_script(INSTALL)
        state = Path(self.env["CODEX_CASTOR_STATE_DIR"])
        state.mkdir()
        (state / "cdp-relaunch.json").write_text('{"status": "exit_timeout"}', encoding="utf-8")
        item = self.doctor()["composer_cdp"]
        self.assertEqual(item["status"], "WARN")
        self.assertIn("Last relaunch status: exit_timeout.", item["message"])
        self.state.mkdir()
        (self.state / "cdp-relaunch.json").write_text('{"status": "helper_failed"}', encoding="utf-8")
        env = {**self.env, "CODEX_CASTOR_STATE_DIR": ""}
        self.assertIn("Last relaunch status: helper_failed.", self.doctor(env=env)["composer_cdp"]["message"])

    def test_doctor_composer_cdp_windows_guidance(self):
        doctor = load_module(DOCTOR)
        with mock.patch.object(doctor, "WINDOWS", True), mock.patch.dict(os.environ, self.env, clear=True):
            item = doctor.check_composer_cdp({}, self.install_dir, self.state)
            self.assertEqual(item["status"], "INFO")
            for guidance in ("disabled by default", "--install-cdp-shortcut", "--remote-debugging-port=0",
                             "Run in background", "CODEX_CASTOR_ENABLE_WINDOWS_AUTO_RELAUNCH=1"):
                self.assertIn(guidance, item["message"])
            shortcut = self.root / "Antigravity (Codex Castor).lnk"
            shortcut.touch()
            self.install_dir.mkdir(parents=True)
            (self.install_dir / "windows-shortcut.json").write_text(
                json.dumps({"shortcut_path": str(shortcut)}), encoding="utf-8")
            item = doctor.check_composer_cdp({}, self.install_dir, self.state)
            self.assertEqual(item["status"], "INFO")
            self.assertIn("Ctrl+Q", item["message"])
            self.assertIn(str(shortcut), item["message"])
            shortcut.unlink()
            self.assertIn("--install-cdp-shortcut", doctor.check_composer_cdp({}, self.install_dir, self.state)["message"])

    def test_upgrade_retires_old_conversation_resolver(self):
        self.install_dir.mkdir(parents=True)
        obsolete = self.install_dir / "agy_conversations.py"
        obsolete.write_text("# previous install", encoding="utf-8")
        self.run_script(INSTALL, "--dry-run")
        self.assertTrue(obsolete.exists())
        self.run_script(INSTALL)
        self.assertFalse(obsolete.exists())
        self.assertEqual(self.doctor()["installed_files"]["status"], "PASS")

    def test_doctor_requires_composer_and_v2_runtime_files(self):
        self.run_script(INSTALL)
        for filename in ("composer_bridge.py", "composer_widget.js",
                         "v2_store.py", "v2_projection.py", "v2_routing.py"):
            with self.subTest(filename=filename):
                target = self.install_dir / filename
                data = target.read_bytes()
                target.unlink()
                try:
                    checks = self.doctor(expected=1)
                    self.assertEqual(checks["installed_files"]["status"], "FAIL")
                    self.assertIn(str(target), checks["installed_files"]["message"])
                finally:
                    target.write_bytes(data)

    def test_doctor_requires_hook_file_and_matching_preinvocation_handler(self):
        self.run_script(INSTALL)
        target = self.install_dir / "hook.py"
        doctor = load_module(DOCTOR)
        command = read_json(self.hooks)["codex-castor"]["PreInvocation"][0]["command"]
        for invalid in (
            [], OTHER_HOOKS, {"codex-castor": {"PreInvocation": []}},
            {"codex-castor": {"PreInvocation": [{"command": command, "type": "prompt"}]}},
            {"codex-castor": {"PreInvocation": [{"type": "command", "command": command + ".bak"}]}},
        ):
            with self.subTest(invalid=invalid):
                self.hooks.write_text(json.dumps(invalid), encoding="utf-8")
                self.assertEqual(doctor.check_hooks(self.hooks, target)["status"], "FAIL")
        handlers = [None, {"command": "'bad quoting"}, {"command": command}]
        self.hooks.write_text(json.dumps({"codex-castor": {"PreInvocation": handlers}}), encoding="utf-8")
        self.assertEqual(doctor.check_hooks(self.hooks, target)["status"], "PASS")

        target.unlink()
        checks = self.doctor(expected=1)
        self.assertEqual(checks["hooks_config"]["status"], "PASS")
        self.assertEqual(checks["installed_files"]["status"], "FAIL")
        self.assertIn(str(target), checks["installed_files"]["message"])

    def test_doctor_resolves_codex_from_config_and_path_and_reports_bad_versions(self):
        configured = self.version_script(self.root / "configured" / "codex", "configured codex")
        self.run_script(INSTALL, "--codex-bin", configured, "--skip-gemini-md")
        self.assertEqual(self.doctor()["codex_cli"]["message"], "codex mock 1.2.3")
        env = {key: value for key, value in self.env.items() if key != "CODEX_BIN"}
        checks = self.doctor(env=env)
        self.assertEqual(checks["codex_cli"]["message"], "configured codex")
        self.assertEqual(checks["gemini_rules"]["status"], "WARN")

        broken = self.version_script(self.root / "broken" / "codex", "bad codex", code=3)
        checks = self.doctor("--codex-bin", broken, env=env, expected=1)
        self.assertEqual(checks["codex_cli"]["status"], "FAIL")
        self.assertIn("exited 3", checks["codex_cli"]["message"])

        configured.unlink()
        self.assertEqual(self.doctor(env=env)["codex_cli"]["message"], "codex mock 1.2.3")

    def test_doctor_reports_missing_codex_by_mode(self):
        doctor = load_module(DOCTOR)
        with mock.patch.object(doctor, "find_codex", return_value=None), \
                mock.patch.object(doctor, "executable_path", return_value=None):
            for repo_only, expected in ((True, "WARN"), (False, "FAIL")):
                with self.subTest(repo_only=repo_only):
                    item = doctor.check_codex(Namespace(codex_bin=None, repo_only=repo_only), {})
                    self.assertEqual(item["status"], expected)

    def test_doctor_reports_invalid_schema_and_background_settings(self):
        self.run_script(INSTALL)
        (self.install_dir / "report.schema.json").write_text('{"required": ["status"]}', encoding="utf-8")
        config = read_json(self.config)
        config["mcpServers"]["codex-castor"]["tools"]["codex_resume"]["background"] = "off"
        self.config.write_text(json.dumps(config), encoding="utf-8")
        checks = self.doctor(expected=1)
        self.assertEqual(checks["installed_files"]["status"], "FAIL")
        self.assertEqual(checks["mcp_config"]["status"], "FAIL")
        self.assertIn("codex_resume.background", checks["mcp_config"]["message"])
        self.assertEqual(checks["mcp_stdio_handshake"]["status"], "PASS")

        config["mcpServers"]["codex-castor"]["timeoutSeconds"] = 10
        self.config.write_text(json.dumps(config), encoding="utf-8")
        self.assertIn("timeoutSeconds", self.doctor(expected=1)["mcp_config"]["message"])

    def test_doctor_rejects_incorrect_tool_visibility(self):
        doctor = load_module(DOCTOR)
        server = self.root / "bad-visibility.py"
        for name in ("codex_feedback", "codex_settings", "codex_review"):
            with self.subTest(name=name):
                server.write_text(
                    f"import sys\nsys.path.insert(0, {str(ROOT / 'mcp')!r})\nimport server\n"
                    f"tool = next(t for t in server.TOOL_DEFINITIONS if t['name'] == {name!r})\n"
                    "tool['_meta']['ui']['visibility'] = ['model', 'app']\nserver.main()\n",
                    encoding="utf-8")
                with mock.patch.dict(os.environ, self.env):
                    result = doctor.check_handshake(server)
                self.assertEqual(result["status"], "FAIL")
                self.assertIn(name, result["message"])

    def test_doctor_times_out_and_stops_unresponsive_server(self):
        doctor = load_module(DOCTOR)
        hanging = self.root / "hanging.py"
        hanging.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
        with mock.patch.object(doctor, "TIMEOUT", 0.3), mock.patch.dict(os.environ, self.env):
            check = doctor.check_handshake(hanging)
        self.assertEqual(check["status"], "FAIL")
        self.assertIn("initialize timed out", check["message"])

    def test_doctor_rejects_nonzero_server_exit_after_exchange(self):
        server = self.root / "bad-exit.py"
        server.write_text(
            f"import runpy\ntry:\n    runpy.run_path({str(ROOT / 'mcp' / 'server.py')!r}, run_name='__main__')\n"
            f"except SystemExit:\n    raise SystemExit(7)\n",
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, self.env):
            check = load_module(DOCTOR).check_handshake(server)
        self.assertEqual(check["status"], "FAIL")
        self.assertIn("exited with code 7", check["message"])


if __name__ == "__main__":
    unittest.main()
