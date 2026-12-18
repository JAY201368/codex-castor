#!/usr/bin/env python3
"""Install, update, or remove the Codex Castor Gemini integration."""

import argparse
import hashlib
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "mcp"))

from castor_platform import (
    WINDOWS, POWERSHELL, POWERSHELL_UTF8, command_targets, configure_stdio, executable_path,
    find_codex as discover_codex, powershell_literal, python_shell_command, read_json_file, replace_file,
)

SERVER_NAME = "codex-castor"
WINDOWS_CDP_SHORTCUT_NAME = "Antigravity (Codex Castor).lnk"
WINDOWS_CDP_ARGUMENTS = "--remote-debugging-port=0"
START_MARKER = "<!-- codex-castor:start -->"
END_MARKER = "<!-- codex-castor:end -->"
LEGACY_REPLY_RULE = (
    "- After you present the result of a `codex_dispatch` or `codex_resume` round, record the user's first reply "
    "verbatim with `codex_feedback` using the completed `task_id` and `round`. Include any rating, verdict, tags, "
    "or notes the user expresses. Record the reply even when the user asks a follow-up question or starts a new task."
)
# SHA-256 of each complete unmarked template after line ending normalization.
# A prefix match could erase user edits or mistake a partial copy for stock rules.
LEGACY_RULE_DIGESTS = {
    "fdd13ed1fcea977a79acc643d699f4513074c7b6a89b5f401805b51a6a12a2e8",  # v1
    "adb909938b9b935450a007b3f12c14389fcd81e0b443ca648d5cb44e3882a0ed",  # v1 wakeup hook
    "285bdb0568057d6fac47c40a0eff4c54d88fdf218dc150d6a128ca37542fe171",  # v2
    "ec3de1257f5084d0dcab17bff7c03e45af1709b77add8c8e64ff5fb15b29634f",  # v2 allowlist
    "3f2b4f82b1141115e8a088a5cf6e9083e5f8257570a8c221f6cd9cdfd0054aa1",  # v2 phase and retry
    "30b853e68a7f978d15f6a18ec370ef5dd39a86c07aabd6474858c60ee8827ba4",  # v2 stop rules
}
TOOL_BACKGROUNDS = {
    "codex_route": "off",
    "codex_dispatch": "always",
    "codex_resume": "always",
    "codex_review": "off",
    "codex_feedback": "off",
    "codex_settings": "off",
    "codex_status": "off",
    "codex_cancel": "off",
    "codex_cleanup_worktree": "off",
    "codex_monitor": "off",
}


def find_codex():
    return executable_path(os.environ.get("CODEX_BIN")) or discover_codex()


def server_entry(python, server, codex):
    env = {"PYTHONUNBUFFERED": "1"}
    if codex:
        env["CODEX_BIN"] = codex
    return {
        "command": python,
        "args": [str(server)],
        "env": env,
        "timeoutSeconds": -1,
        "tools": {
            name: {"eager": True, "background": background}
            for name, background in TOOL_BACKGROUNDS.items()
        },
    }


def hooks_entry(python, hook_path):
    return {
        "PreInvocation": [
            {"type": "command", "command": python_shell_command(python, hook_path), "timeout": 5},
        ],
    }


def reject_json_constant(value):
    raise ValueError(f"invalid JSON value {value}")


def read_json_object(path):
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None, {}
    try:
        text = raw.decode("utf-8-sig")
        if not text.strip():
            return raw, {}
        data = json.loads(text, parse_constant=reject_json_constant)
    except ValueError as exc:
        raise ValueError(f"Invalid JSON in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return raw, data


def read_config(path):
    raw, data = read_json_object(path)
    if not isinstance(data.get("mcpServers", {}), dict):
        raise ValueError(f"{path} must have an object-valued mcpServers")
    return raw, data


def json_bytes(data):
    return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def config_update(data, entry):
    if entry is None:
        servers = data.get("mcpServers", {})
        if SERVER_NAME not in servers:
            return None
        del servers[SERVER_NAME]
    else:
        servers = data.setdefault("mcpServers", {})
        if json.dumps(servers.get(SERVER_NAME), sort_keys=True) == json.dumps(entry, sort_keys=True):
            return None
        servers[SERVER_NAME] = entry
    return json_bytes(data)


def hooks_update(path, entry):
    raw, data = read_json_object(path)
    if entry is None:
        if SERVER_NAME not in data:
            return raw, None
        del data[SERVER_NAME]
    else:
        if json.dumps(data.get(SERVER_NAME), sort_keys=True) == json.dumps(entry, sort_keys=True):
            return raw, None
        data[SERVER_NAME] = entry
    return raw, json_bytes(data)


def statusline_update(path, target, *, uninstall, force, python=None):
    raw, settings = read_json_object(path)
    statusline = settings.get("statusLine", {})
    if not isinstance(statusline, dict):
        if uninstall:
            return raw, None
        raise ValueError(f"{path} must have an object-valued statusLine")
    command = statusline.get("command")
    castor_owned = command_targets(command, target, allow_bare=True)
    if uninstall:
        if not castor_owned:
            return raw, None
        statusline.update(type="", command="")
        statusline.pop("stack_with_default", None)
    else:
        if command and not castor_owned and not force:
            raise ValueError(
                f"{path} already has a custom statusLine.command. "
                "Use --force-statusline to replace it."
            )
        command = python_shell_command(python, target) if WINDOWS else shlex.quote(str(target))
        updated = {"type": "command", "command": command, "enabled": True, "stack_with_default": True}
        if statusline == updated:
            return raw, None
        settings["statusLine"] = updated
    return raw, json_bytes(settings)


def rule_span(text, path):
    start = text.find(START_MARKER)
    end = text.find(END_MARKER)
    if start == end == -1:
        return None
    if start == -1 or end < start or text.count(START_MARKER) != 1 or text.count(END_MARKER) != 1:
        raise ValueError(f"Expected one complete Codex Castor marker block in {path}")
    return start, end + len(END_MARKER)


def remove_rule_block(before, after):
    before_lines = before.splitlines(keepends=True)
    after_lines = after.splitlines(keepends=True)
    # The first line in after is the remainder of the end marker's line.
    if after_lines and not after_lines[0].strip():
        after_lines.pop(0)
    separated = (before_lines and not before_lines[-1].strip()) or (
        after_lines and not after_lines[0].strip()
    )
    while before_lines and not before_lines[-1].strip():
        before_lines.pop()
    while after_lines and not after_lines[0].strip():
        after_lines.pop(0)
    if separated and before_lines and after_lines and before_lines[-1].endswith(("\n", "\r")):
        separator = "\r\n" if before_lines[-1].endswith("\r\n") else "\n"
        before_lines.append(separator)
    return "".join(before_lines + after_lines)


def rules_update(path, uninstall):
    try:
        original = path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        original = None
    span = rule_span(original, path) if original is not None else None
    if uninstall:
        if span is None:
            return original, original
        start, end = span
        remaining = remove_rule_block(original[:start], original[end:])
        return original, remaining if remaining.strip() else None

    source = (REPO_ROOT / "config" / "GEMINI.md").read_bytes().decode("utf-8")
    body = source if source.endswith("\n") else source + "\n"
    block = f"{START_MARKER}\n{body}{END_MARKER}"
    if span is not None:
        start, end = span
        return original, original[:start] + block + original[end:]
    source_text = source.replace("\r\n", "\n").strip()
    unmarked = (original or "").replace("\r\n", "\n").strip().removesuffix(f"\n{LEGACY_REPLY_RULE}")
    if not unmarked or unmarked == source_text or hashlib.sha256(unmarked.encode()).hexdigest() in LEGACY_RULE_DIGESTS:
        return original, block + "\n"
    return original, original + "\n\n" + block + "\n"


def atomic_write(path, data, mode=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(data)
            handle.close()
            if mode is not None:
                temporary.chmod(mode)
            replace_file(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def write_config_update(path, original, updated, dry_run):
    if updated is None:
        return
    if original is not None:
        backup = path.with_name(path.name + ".bak")
        print(f"Back up {path} -> {backup}")
        if not dry_run:
            atomic_write(backup, original)
    print(f"Update {path}")
    if not dry_run:
        mode = stat.S_IMODE(path.stat().st_mode) if original is not None else None
        atomic_write(path, updated, mode)


def install_artifact(source, target, data, mode, dry_run):
    if data is None:
        if target.is_symlink() and target.resolve() == source.resolve():
            return
        print(f"Link {target} -> {source}")
        if not dry_run:
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=target.parent) as directory:
                temporary = Path(directory) / target.name
                try:
                    temporary.symlink_to(source)
                except OSError as exc:
                    if WINDOWS and getattr(exc, "winerror", None) == 1314:
                        raise ValueError("--symlink requires Windows Developer Mode or permission to create symlinks. "
                                         "Run without --symlink to install copies.") from exc
                    raise
                replace_file(temporary, target)
    elif (
        target.is_symlink()
        or not target.is_file()
        or target.read_bytes() != data
        or (not WINDOWS and stat.S_IMODE(target.stat().st_mode) != mode)
    ):
        print(f"Copy {source} -> {target}")
        if not dry_run:
            atomic_write(target, data, mode)


def remove_directory(path, dry_run):
    if path.is_symlink():
        print(f"Remove link {path}")
        if not dry_run:
            path.unlink()
    elif path.is_dir():
        print(f"Remove directory {path}")
        if not dry_run:
            shutil.rmtree(path)


def windows_start_menu():
    appdata = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    return appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs"


def run_windows_powershell(script):
    powershell = os.path.expandvars(POWERSHELL)
    if not os.path.isfile(powershell):
        powershell = "powershell.exe"
    result = subprocess.run(
        [powershell, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command",
         POWERSHELL_UTF8 + "$ErrorActionPreference = 'Stop'; " + script],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace",
        timeout=15, check=True,
    )
    return result.stdout


def find_antigravity_exe(explicit=None, *, probe_shortcuts=True):
    if explicit is not None:
        try:
            path = Path(explicit).expanduser().resolve()
            if path.name.lower().endswith(".exe") and path.is_file():
                return path
        except (OSError, RuntimeError, ValueError):
            pass
        raise ValueError(f"Expected an existing Antigravity .exe file: {explicit}")

    for variable, relative in (
        ("LOCALAPPDATA", "Programs/Antigravity/Antigravity.exe"),
        ("LOCALAPPDATA", "Antigravity/Antigravity.exe"),
        ("ProgramFiles", "Antigravity/Antigravity.exe"),
        ("ProgramFiles(x86)", "Antigravity/Antigravity.exe"),
    ):
        if os.environ.get(variable):
            path = Path(os.environ[variable]) / relative
            if path.is_file():
                return path.resolve()

    if not probe_shortcuts:
        # A dry run may defer shortcut-based discovery until the actual install.
        return None
    # Resolve shell folders through Windows so redirected desktops are included.
    script = (
        "$shell = New-Object -ComObject WScript.Shell; "
        "foreach ($folder in @('Programs', 'AllUsersPrograms', 'Desktop', 'AllUsersDesktop')) { "
        "$directory = $shell.SpecialFolders.Item($folder); "
        "if ($directory) { "
        "Get-ChildItem -LiteralPath $directory -Filter 'Antigravity.lnk' -File -Recurse "
        "-ErrorAction SilentlyContinue | ForEach-Object { "
        "try { $shell.CreateShortcut($_.FullName).TargetPath } catch {} } } }"
    )
    try:
        targets = run_windows_powershell(script).splitlines()
    except (OSError, subprocess.SubprocessError):
        targets = []
    for target in targets:
        path = Path(target)
        if path.name.lower() == "antigravity.exe" and path.is_file():
            return path.resolve()
    raise ValueError(r"Antigravity.exe not found. Specify --antigravity-exe 'C:\path\to\Antigravity.exe'.")


def create_windows_cdp_shortcut(shortcut_path, target_exe):
    shortcut_path.parent.mkdir(parents=True, exist_ok=True)
    script = (
        "$shell = New-Object -ComObject WScript.Shell; "
        f"$shortcut = $shell.CreateShortcut({powershell_literal(shortcut_path)}); "
        f"$shortcut.TargetPath = {powershell_literal(target_exe)}; "
        f"$shortcut.Arguments = {powershell_literal(WINDOWS_CDP_ARGUMENTS)}; "
        f"$shortcut.WorkingDirectory = {powershell_literal(target_exe.parent)}; "
        f"$shortcut.IconLocation = {powershell_literal(f'{target_exe},0')}; "
        "$shortcut.Description = 'Launch Antigravity with local CDP enabled for Codex Castor'; "
        "$shortcut.Save()"
    )
    try:
        run_windows_powershell(script)
    except subprocess.SubprocessError as exc:
        raise ValueError(f"Could not create Windows CDP shortcut {shortcut_path}: {exc}") from exc


def recorded_windows_shortcut(install_dir):
    try:
        metadata = read_json_file(install_dir / "windows-shortcut.json")
        value = metadata.get("shortcut_path") if isinstance(metadata, dict) else None
        if not isinstance(value, str):
            return None
        path = Path(value)
        if (path.is_absolute() and path.name == WINDOWS_CDP_SHORTCUT_NAME
                and not path.is_symlink() and path.is_file()):
            return path
    except (OSError, ValueError, RecursionError):
        pass
    return None


def remove_windows_shortcut(path, dry_run):
    if path is not None:
        print(f"Remove {path}")
        if not dry_run:
            path.unlink()


def run(args):
    gemini = args.gemini_dir.expanduser().absolute()
    config_dir = gemini / "config"
    config_path = config_dir / "mcp_config.json"
    hooks_path = config_dir / "hooks.json"
    install_dir = config_dir / SERVER_NAME
    hook_target = install_dir / "hook.py"
    skill_dir = config_dir / "skills" / "codex-orchestrator"
    rules_path = gemini / "GEMINI.md"
    state_dir = gemini / SERVER_NAME
    cli_settings = gemini / "antigravity-cli" / "settings.json"
    statusline_target = install_dir / "statusline.py"
    shortcut_path = None
    target_exe = None
    previous_shortcut = None
    if args.install_cdp_shortcut or args.uninstall:
        previous_shortcut = recorded_windows_shortcut(install_dir)
    if args.install_cdp_shortcut:
        target_exe = find_antigravity_exe(args.antigravity_exe, probe_shortcuts=not args.dry_run)
        shortcut_dir = args.shortcut_dir or windows_start_menu()
        shortcut_path = shortcut_dir.expanduser().resolve() / WINDOWS_CDP_SHORTCUT_NAME

    # Read and validate configuration, rules, and sources before making changes.
    raw_config, config = read_config(config_path)
    original_rules, updated_rules = (
        (None, None) if args.skip_gemini_md else rules_update(rules_path, args.uninstall)
    )
    entry = None
    hook = None
    artifacts = []
    raw_settings, updated_settings = None, None
    if args.uninstall:
        raw_settings, updated_settings = statusline_update(
            cli_settings, statusline_target, uninstall=True, force=False,
        )
    if not args.uninstall:
        default_python = sys.executable or ("python.exe" if WINDOWS else "python3")
        python = executable_path(args.python or default_python)
        if not python:
            raise ValueError(f"Python executable not found: {args.python or default_python}")
        codex = executable_path(args.codex_bin) if args.codex_bin else find_codex()
        if args.codex_bin and not codex:
            native = " (provide the native codex.exe)" if WINDOWS else ""
            raise ValueError(f"Codex executable not found: {args.codex_bin}{native}")
        if not codex:
            print("Warning: Codex executable not found. The server will search at runtime.", file=sys.stderr)
        entry = server_entry(python, install_dir / "server.py", os.path.abspath(codex) if codex else None)
        hook = hooks_entry(python, hook_target)
        for name, target, mode in (
            ("mcp/server.py", install_dir / "server.py", 0o755),
            ("mcp/composer_bridge.py", install_dir / "composer_bridge.py", 0o644),
            ("mcp/composer_widget.js", install_dir / "composer_widget.js", 0o644),
            ("mcp/v2_store.py", install_dir / "v2_store.py", 0o644),
            ("mcp/v2_projection.py", install_dir / "v2_projection.py", 0o644),
            ("mcp/v2_routing.py", install_dir / "v2_routing.py", 0o644),
            ("mcp/telemetry.py", install_dir / "telemetry.py", 0o644),
            ("mcp/castor_platform.py", install_dir / "castor_platform.py", 0o644),
            ("mcp/windows_process.py", install_dir / "windows_process.py", 0o644),
            ("scripts/analytics.py", install_dir / "analytics.py", 0o755),
            ("scripts/watch.py", install_dir / "watch.py", 0o755),
            ("scripts/watch_tui.py", install_dir / "watch_tui.py", 0o644),
            ("scripts/hook.py", hook_target, 0o755),
            ("mcp/report.schema.json", install_dir / "report.schema.json", 0o644),
            ("skills/codex-orchestrator/SKILL.md", skill_dir / "SKILL.md", 0o644),
        ):
            source = REPO_ROOT / name
            if not source.is_file():
                raise ValueError(f"Missing installation source: {source}")
            artifacts.append((source, target, None if args.symlink else source.read_bytes(), mode))
        monitor = REPO_ROOT / "mcp" / "monitor.html"
        if monitor.is_file():
            artifacts.append((monitor, install_dir / "monitor.html", None if args.symlink else monitor.read_bytes(), 0o644))
        if args.install_statusline:
            statusline = REPO_ROOT / "scripts" / "statusline.py"
            if statusline.is_file():
                raw_settings, updated_settings = statusline_update(
                    cli_settings, statusline_target, uninstall=False, force=args.force_statusline, python=python,
                )
                artifacts.append((statusline, statusline_target, statusline.read_bytes(), 0o755))
            else:
                print(f"Warning: Status line source is unavailable at {statusline}.", file=sys.stderr)

    updated_config = config_update(config, entry)
    raw_hooks, updated_hooks = hooks_update(hooks_path, hook)
    if args.dry_run:
        print("Dry run. No files will be changed.")
    if not args.uninstall:
        for artifact in artifacts:
            install_artifact(*artifact, args.dry_run)
        # The old conversation archive resolver was installed alongside the server.
        obsolete = install_dir / "agy_conversations.py"
        if obsolete.is_file() or obsolete.is_symlink():
            print(f"Remove {obsolete}")
            if not args.dry_run:
                obsolete.unlink()
        if shortcut_path is not None:
            target = target_exe if target_exe is not None else "Antigravity.exe (discover at install time)"
            print(f"Create or update {shortcut_path} -> {target} {WINDOWS_CDP_ARGUMENTS}")
            if not args.dry_run:
                create_windows_cdp_shortcut(shortcut_path, target_exe)
            if previous_shortcut != shortcut_path:
                remove_windows_shortcut(previous_shortcut, args.dry_run)
            if not args.dry_run:
                atomic_write(install_dir / "windows-shortcut.json", json_bytes({
                    "shortcut_path": str(shortcut_path), "target_path": str(target_exe),
                    "arguments": WINDOWS_CDP_ARGUMENTS,
                }))

    write_config_update(config_path, raw_config, updated_config, args.dry_run)
    write_config_update(hooks_path, raw_hooks, updated_hooks, args.dry_run)
    write_config_update(cli_settings, raw_settings, updated_settings, args.dry_run)
    if updated_rules != original_rules:
        if updated_rules is None:
            print(f"Remove {rules_path}")
            if not args.dry_run:
                rules_path.unlink()
        else:
            print(f"Update {rules_path}")
            if not args.dry_run:
                mode = stat.S_IMODE(rules_path.stat().st_mode) if original_rules is not None else 0o644
                atomic_write(rules_path, updated_rules.encode("utf-8"), mode)
    if args.uninstall:
        remove_windows_shortcut(previous_shortcut, args.dry_run)
        remove_directory(install_dir, args.dry_run)
        remove_directory(skill_dir, args.dry_run)
        if args.purge_state:
            remove_directory(state_dir, args.dry_run)
        else:
            print(f"Preserve runtime state at {state_dir}" if args.dry_run else f"Runtime state preserved at {state_dir}")
        if not args.dry_run:
            print(f"Codex Castor uninstalled from {gemini}")
    elif not args.dry_run:
        print(f"Codex Castor configured in {config_path}")
        print(f"PreInvocation hook configured in {hooks_path}")
        print(f"Server, schema, and hook in {install_dir}")
        print(f"Skill in {skill_dir}")
        if WINDOWS:
            if shortcut_path is not None:
                print(f"CDP launcher: {shortcut_path}")
                print("Fully quit Antigravity (Ctrl+Q and confirm), then launch Antigravity (Codex Castor).")
            else:
                print("Windows auto-relaunch is disabled by default because Antigravity stays in the background "
                      "on window close. Run py -3 scripts/install.py --install-cdp-shortcut "
                      "or launch Antigravity with --remote-debugging-port=0 after fully quitting it.")
            escaped = str(gemini).replace("'", "''")
            print(f"Run py -3 scripts/doctor.py --gemini-dir '{escaped}'")
        else:
            print(f"Run python3 scripts/doctor.py --gemini-dir {shlex.quote(str(gemini))}")


def main():
    configure_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gemini-dir", type=Path, default=Path.home() / ".gemini")
    parser.add_argument("--python", metavar="PATH", help="Python executable for the MCP server and hook")
    parser.add_argument("--codex-bin", metavar="PATH", help="Codex CLI executable for the MCP server")
    parser.add_argument("--symlink", action="store_true", help="Link the integration files to the repo")
    parser.add_argument("--skip-gemini-md", action="store_true", help="Leave GEMINI.md untouched")
    parser.add_argument("--dry-run", action="store_true", help="Print planned changes without applying them")
    parser.add_argument("--uninstall", action="store_true", help="Remove the installed integration")
    parser.add_argument("--purge-state", action="store_true", help="Also remove runtime state when uninstalling")
    parser.add_argument("--install-statusline", action="store_true", help="Install and configure the Antigravity CLI status line")
    parser.add_argument("--force-statusline", action="store_true", help="Allow replacing a custom status line during installation")
    parser.add_argument("--install-cdp-shortcut", action="store_true", help="Install a Windows launcher with local CDP enabled")
    parser.add_argument("--antigravity-exe", type=Path, metavar="PATH", help="Antigravity executable for the CDP shortcut")
    parser.add_argument("--shortcut-dir", type=Path, metavar="PATH", help="CDP shortcut directory (defaults to the Windows Start Menu)")
    args = parser.parse_args()
    if args.purge_state and not args.uninstall:
        parser.error("--purge-state requires --uninstall")
    if args.install_statusline and args.uninstall:
        parser.error("--install-statusline cannot be used with --uninstall")
    if args.force_statusline and not args.install_statusline:
        parser.error("--force-statusline requires --install-statusline")
    if args.install_cdp_shortcut and args.uninstall:
        parser.error("--install-cdp-shortcut cannot be used with --uninstall")
    if args.antigravity_exe is not None and not args.install_cdp_shortcut:
        parser.error("--antigravity-exe requires --install-cdp-shortcut")
    if args.shortcut_dir is not None and not args.install_cdp_shortcut:
        parser.error("--shortcut-dir requires --install-cdp-shortcut")
    try:
        if args.install_cdp_shortcut and not WINDOWS:
            raise ValueError("--install-cdp-shortcut is only supported on Windows.")
        run(args)
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
