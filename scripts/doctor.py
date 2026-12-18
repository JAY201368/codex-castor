#!/usr/bin/env python3
"""Check Codex Castor configuration and exercise its MCP stdio connection."""

import argparse
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "mcp"))

from castor_platform import WINDOWS, command_targets, configure_stdio, executable_path, find_codex, read_json_file

SERVER_NAME = "codex-castor"
TIMEOUT = 5
MONITOR_URI = "ui://codex-castor/monitor.html"
MONITOR_MIME = "text/html;profile=mcp-app"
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
REPORT_FIELDS = {"status", "summary", "files_changed", "commands_run", "tests_summary", "open_issues"}


def check(name, status, message):
    return {"name": name, "status": status, "message": message}


def reject_json_constant(value):
    raise ValueError(f"invalid JSON value {value}")


def probe_version(name, executable):
    try:
        result = subprocess.run(
            [executable, "--version"], capture_output=True, text=True, errors="replace", timeout=TIMEOUT,
            encoding="utf-8" if WINDOWS else None,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return check(name, "FAIL", str(exc))
    output = result.stdout.strip() or result.stderr.strip()
    if result.returncode:
        detail = f" ({output})" if output else ""
        return check(name, "FAIL", f"{executable} --version exited {result.returncode}{detail}")
    return check(name, "PASS", output or executable)


def read_config(path):
    try:
        text = path.read_text(encoding="utf-8-sig")
        data = {} if not text.strip() else json.loads(text, parse_constant=reject_json_constant)
        if not isinstance(data, dict) or not isinstance(data.get("mcpServers"), dict):
            raise ValueError("expected an object-valued mcpServers")
        entry = data["mcpServers"].get(SERVER_NAME)
        if not isinstance(entry, dict):
            raise ValueError(f"missing or invalid mcpServers.{SERVER_NAME}")
    except (OSError, ValueError) as exc:
        return {}, check("mcp_config", "FAIL", f"{path}: {exc}")
    if type(entry.get("timeoutSeconds")) is not int or entry["timeoutSeconds"] != -1:
        return entry, check("mcp_config", "FAIL", "timeoutSeconds must be -1")
    tools = entry.get("tools")
    if not isinstance(tools, dict):
        return entry, check("mcp_config", "FAIL", "tools must be an object")
    for name, background in TOOL_BACKGROUNDS.items():
        tool = tools.get(name)
        if not isinstance(tool, dict) or tool.get("background") != background:
            return entry, check("mcp_config", "FAIL", f"{name}.background must be {background!r}")
    return entry, check("mcp_config", "PASS", str(path))


def check_codex(args, entry):
    env = entry.get("env")
    configured = env.get("CODEX_BIN") if isinstance(env, dict) else None
    candidates = (args.codex_bin,) if args.codex_bin else (os.environ.get("CODEX_BIN"), configured)
    for candidate in candidates:
        if isinstance(candidate, str) and candidate:
            executable = executable_path(candidate)
            if executable:
                return probe_version("codex_cli", executable)
    if args.codex_bin:
        return check("codex_cli", "FAIL", f"Codex executable not found: {args.codex_bin}")
    executable = find_codex()
    if executable:
        return probe_version("codex_cli", executable)
    return check(
        "codex_cli", "WARN" if args.repo_only else "FAIL",
        f"Codex executable not found. Set CODEX_BIN or add {'codex.exe' if WINDOWS else 'codex'} to PATH.",
    )


def check_files(name, server, skill, analytics, hook_script):
    schema = server.with_name("report.schema.json")
    try:
        for path in (server, schema, server.with_name("telemetry.py"), server.with_name("castor_platform.py"),
                     server.with_name("windows_process.py"), server.with_name("composer_bridge.py"),
                     server.with_name("composer_widget.js"),
                     server.with_name("v2_store.py"), server.with_name("v2_projection.py"),
                     server.with_name("v2_routing.py"), analytics, analytics.with_name("watch.py"), analytics.with_name("watch_tui.py"),
                     hook_script, skill):
            if not path.is_file():
                raise ValueError(f"Missing file: {path}")
        data = json.loads(schema.read_text(encoding="utf-8"), parse_constant=reject_json_constant)
        required = data.get("required") if isinstance(data, dict) else None
        if (
            not isinstance(required, list)
            or not all(isinstance(field, str) for field in required)
            or not REPORT_FIELDS.issubset(required)
        ):
            raise ValueError(f"{schema} must be a JSON object listing the required report fields")
    except (OSError, ValueError) as exc:
        return check(name, "FAIL", str(exc))
    return check(name, "PASS", f"Server, composer widget, report schema, v2 core, telemetry, analytics, terminal monitor, hook, and skill found ({server.parent})")


def check_hooks(hooks_path, hook_script):
    name = "hooks_config"
    try:
        data = json.loads(hooks_path.read_text(encoding="utf-8-sig"), parse_constant=reject_json_constant)
    except (OSError, ValueError) as exc:
        return check(name, "FAIL", f"{hooks_path}: {exc}")
    entry = data.get(SERVER_NAME) if isinstance(data, dict) else None
    handlers = entry.get("PreInvocation") if isinstance(entry, dict) else None
    if isinstance(handlers, list):
        for handler in handlers:
            if not isinstance(handler, dict) or handler.get("type") not in (None, "command"):
                continue
            if command_targets(handler.get("command"), hook_script):
                return check(name, "PASS", str(hooks_path))
    return check(name, "FAIL", f"{hooks_path}: {SERVER_NAME}.PreInvocation must reference {hook_script}")


def check_rules(path):
    try:
        if SERVER_NAME in path.read_text(encoding="utf-8"):
            return check("gemini_rules", "PASS", str(path))
    except (OSError, ValueError) as exc:
        return check("gemini_rules", "WARN", f"{path}: {exc}")
    return check("gemini_rules", "WARN", f"{path} does not mention {SERVER_NAME}")


def check_cli_statusline(path, target):
    try:
        settings = json.loads(path.read_text(encoding="utf-8-sig"), parse_constant=reject_json_constant)
        statusline = settings.get("statusLine") if isinstance(settings, dict) else None
        command = statusline.get("command") if isinstance(statusline, dict) else None
    except FileNotFoundError:
        command = None
    except (OSError, ValueError) as exc:
        return check("cli_statusline", "INFO", f"Optional status line could not be checked in {path}: {exc}")
    if command_targets(command, target, allow_bare=True):
        return check("cli_statusline", "PASS", f"Codex Castor status line configured in {path}")
    return check("cli_statusline", "INFO", "Optional Codex Castor status line can be installed with --install-statusline")


def read_optional_object(path):
    try:
        data = read_json_file(path)
        if isinstance(data, dict):
            return data
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def check_composer_cdp(entry, install_dir, state_dir):
    name = "composer_cdp"
    env = os.environ.copy()
    if isinstance(entry.get("env"), dict):
        env.update(entry["env"])
    if env.get("CODEX_CASTOR_DISABLE_COMPOSER_UI") == "1":
        return check(name, "INFO", "Disabled by CODEX_CASTOR_DISABLE_COMPOSER_UI=1")

    from composer_bridge import devtools_port_file, read_devtools_port, discover_targets

    port = read_devtools_port(devtools_port_file())
    if port:
        try:
            targets = discover_targets(port)
        except (OSError, ValueError):
            targets = []
        if targets:
            return check(name, "PASS", f"Connected to Antigravity CDP on 127.0.0.1:{port} ({len(targets)} page(s))")

    status = read_optional_object(state_dir / "cdp-relaunch.json").get("status")
    failed = isinstance(status, str) and status in {
        "helper_failed", "host_unverified", "exit_request_failed", "taskkill_timeout",
        "taskkill_failed", "exit_timeout", "exit_unknown", "launch_failed", "cdp_timeout",
    }
    if WINDOWS:
        value = read_optional_object(install_dir / "windows-shortcut.json").get("shortcut_path")
        shortcut = Path(value) if isinstance(value, str) else None
        try:
            installed = shortcut is not None and shortcut.suffix.lower() == ".lnk" and shortcut.is_file()
        except (OSError, ValueError):
            installed = False
        if installed:
            message = f"CDP is not active. Fully quit Antigravity (Ctrl+Q and confirm), then launch via {shortcut}."
        else:
            message = (
                "CDP is not active. Windows auto-relaunch is disabled by default because Antigravity stays in "
                "the background on window close. Run py -3 scripts/install.py --install-cdp-shortcut or launch "
                "with --remote-debugging-port=0 after fully quitting Antigravity (Ctrl+Q and confirm). "
                'Alternatively, turn off "Run in background" and set CODEX_CASTOR_ENABLE_WINDOWS_AUTO_RELAUNCH=1 '
                "in the MCP server env."
            )
    else:
        message = "No active Antigravity CDP page detected. Start or restart Antigravity so Castor can attach the composer widget."
    if failed:
        message += f" Last relaunch status: {status}."
    return check(name, "WARN" if failed else "INFO", message)


def read_stdout(stream, output):
    try:
        with stream:
            for line in stream:
                output.put(line)
    finally:
        output.put(None)


def exchange(process, output, workdir):
    def send(method, params, request_id=None):
        message = {"jsonrpc": "2.0", "method": method, "params": params}
        if request_id is not None:
            message["id"] = request_id
        process.stdin.write(json.dumps(message).encode("utf-8") + b"\n")
        process.stdin.flush()

    def request(request_id, method, params):
        send(method, params, request_id)
        try:
            line = output.get(timeout=TIMEOUT)
        except queue.Empty as exc:
            raise ValueError(f"{method} timed out") from exc
        if line is None:
            raise ValueError(f"Server closed stdout before replying to {method}")
        try:
            reply = json.loads(line, parse_constant=reject_json_constant)
        except ValueError as exc:
            raise ValueError(f"{method} received invalid JSON: {exc}") from exc
        if (
            not isinstance(reply, dict)
            or reply.get("jsonrpc") != "2.0"
            or type(reply.get("id")) is not int
            or reply["id"] != request_id
            or "error" in reply
            or not isinstance(reply.get("result"), dict)
        ):
            raise ValueError(f"Unexpected {method} response: {reply!r}")
        return reply["result"]

    initialized = request(1, "initialize", {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "codex-castor-doctor", "version": "1.1"},
    })
    server_info = initialized.get("serverInfo")
    if not isinstance(server_info, dict) or server_info.get("name") != SERVER_NAME:
        raise ValueError(f"initialize did not identify {SERVER_NAME}")
    send("notifications/initialized", {})
    if request(2, "ping", {}) != {}:
        raise ValueError("ping did not return an empty result")
    tools = request(3, "tools/list", {}).get("tools")
    if (
        not isinstance(tools, list)
        or len(tools) != len(TOOL_BACKGROUNDS)
        or not all(isinstance(tool, dict) and isinstance(tool.get("name"), str) for tool in tools)
        or {tool["name"] for tool in tools} != set(TOOL_BACKGROUNDS)
    ):
        raise ValueError("tools/list did not return the expected Codex Castor tools")
    by_name = {tool["name"]: tool for tool in tools}
    for name, visibility in (("codex_feedback", ["app"]), ("codex_settings", ["app"]), ("codex_review", ["model"]),
                             ("codex_route", ["model", "app"])):
        if by_name[name].get("_meta", {}).get("ui", {}).get("visibility") != visibility:
            raise ValueError(f"{name} must have visibility {visibility}")
    if "lesson" not in by_name["codex_review"].get("inputSchema", {}).get("properties", {}):
        raise ValueError("codex_review must accept optional lessons")
    result = request(4, "tools/call", {"name": "codex_status", "arguments": {}})
    if result.get("isError") is not False:
        raise ValueError("codex_status returned an error")
    try:
        item = result["content"][0]
        status = json.loads(item["text"], parse_constant=reject_json_constant)
        expected = {"schema_version": 2, "goals": [], "total": 0}
        if item.get("type") != "text" or status != expected or result.get("structuredContent") != expected:
            raise ValueError("expected an empty v2 goal list")
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise ValueError(f"Invalid codex_status result: {exc}") from exc

    def monitor_resource(items):
        if isinstance(items, list):
            return next((
                item for item in items if isinstance(item, dict)
                and item.get("uri") == MONITOR_URI and item.get("mimeType") == MONITOR_MIME
            ), None)
        return None

    resources = request(5, "resources/list", {}).get("resources")
    if monitor_resource(resources) is None:
        raise ValueError("resources/list did not list the MCP Apps monitor")
    contents = request(6, "resources/read", {"uri": MONITOR_URI}).get("contents")
    resource = monitor_resource(contents)
    html = resource.get("text") if resource else None
    if not isinstance(html, str) or not html.strip():
        raise ValueError("resources/read did not return monitor HTML")
    monitor = request(7, "tools/call", {"name": "codex_monitor", "arguments": {}})
    if monitor.get("isError") is not False or not isinstance(monitor.get("structuredContent"), dict):
        raise ValueError("codex_monitor did not return a structured snapshot")
    analytics = monitor["structuredContent"].get("analytics")
    if (monitor["structuredContent"].get("schema_version") != 2 or not isinstance(analytics, dict)
            or analytics.get("overall", {}).get("goal_count") != 0):
        raise ValueError("codex_monitor did not return empty analytics for the temporary state")

    consultation = request(8, "tools/call", {"name": "codex_route", "arguments": {
        "workdir": str(workdir), "operation_key": "doctor", "kind": "dispatch", "intent": "new_goal",
        "work_kind": "test_chore", "complexity": "standard", "risk_level": "normal",
        "scope_summary": "Check the dispatch protocol",
    }})
    route = consultation.get("structuredContent")
    if (consultation.get("isError") is not False or not isinstance(route, dict)
            or route.get("history") != [] or not route.get("available_routes")
            or not route.get("baseline_route") or route["baseline_route"] != route.get("recommended_route")):
        raise ValueError("codex_route must return available routes, a baseline and empty history for fresh state")


def check_handshake(server, entry=None):
    name = "mcp_stdio_handshake"
    try:
        with tempfile.TemporaryDirectory(prefix="codex-castor-doctor-") as state, tempfile.TemporaryFile() as stderr:
            command = [sys.executable, str(server)]
            env = os.environ.copy()
            if entry:
                executable, args, overrides = entry.get("command"), entry.get("args"), entry.get("env", {})
                if not isinstance(executable, str) or not executable_path(executable):
                    raise ValueError(f"MCP command executable not found: {executable}")
                if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
                    raise ValueError("MCP command args must be a list of strings")
                if not isinstance(overrides, dict) or not all(isinstance(value, str) for value in overrides.values()):
                    raise ValueError("MCP command env must map names to strings")
                command = [executable_path(executable), *args]
                env.update(overrides)
            env.update(CODEX_CASTOR_STATE_DIR=state, CODEX_CASTOR_DISABLE_COMPOSER_UI="1",
                       CODEX_HOME=str(Path(state) / "codex-home"),
                       CODEX_CASTOR_DISABLE_QUOTA_BOOTSTRAP="1", PYTHONUNBUFFERED="1")
            # Exercise a cold start without using the real model catalog or starting Codex.
            home = Path(env["CODEX_HOME"])
            home.mkdir()
            (home / "config.toml").write_text('model = "doctor"\nmodel_reasoning_effort = "medium"\n',
                                               encoding="utf-8")
            process = subprocess.Popen(
                command,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr,
            )
            with process.stdin, process.stdout:
                output = queue.Queue()
                reader = threading.Thread(target=read_stdout, args=(process.stdout, output), daemon=True)
                reader.start()
                error = None
                try:
                    exchange(process, output, state)
                    process.stdin.close()
                    try:
                        code = process.wait(timeout=TIMEOUT)
                    except subprocess.TimeoutExpired as exc:
                        raise ValueError("Server did not exit after stdin closed") from exc
                    if code:
                        raise ValueError(f"Server exited with code {code}")
                    try:
                        if output.get(timeout=TIMEOUT) is not None:
                            raise ValueError("Server sent unexpected stdout after the last reply")
                    except queue.Empty as exc:
                        raise ValueError("Server stdout did not close") from exc
                except (OSError, ValueError) as exc:
                    error = str(exc)
                finally:
                    if process.poll() is None:
                        process.terminate()
                        try:
                            process.wait(timeout=TIMEOUT)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait()
                if error:
                    stderr.seek(max(0, stderr.tell() - 1500))
                    detail = stderr.read().decode("utf-8", errors="replace").strip()
                    return check(name, "FAIL", f"{error}\n{detail}" if detail else error)
    except (OSError, ValueError) as exc:
        return check(name, "FAIL", str(exc))
    return check(
        name, "PASS",
        "initialize, ping, tools/list, codex_status, resources/list, resources/read, codex_monitor, codex_route, and clean exit",
    )


def main():
    configure_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gemini-dir", type=Path, default=Path.home() / ".gemini")
    parser.add_argument("--repo-only", action="store_true", help="Check the repository without using an installation")
    parser.add_argument("--codex-bin", metavar="PATH", help="Codex executable to probe")
    parser.add_argument("--json", action="store_true", help="Print the report as JSON")
    args = parser.parse_args()

    gemini = args.gemini_dir.expanduser().absolute()
    if args.repo_only:
        server = REPO_ROOT / "mcp" / "server.py"
        skill = REPO_ROOT / "skills" / "codex-orchestrator" / "SKILL.md"
        analytics = REPO_ROOT / "scripts" / "analytics.py"
        hook_script = REPO_ROOT / "scripts" / "hook.py"
        entry = {}
    else:
        config_dir = gemini / "config"
        server = config_dir / SERVER_NAME / "server.py"
        skill = config_dir / "skills" / "codex-orchestrator" / "SKILL.md"
        analytics = server.with_name("analytics.py")
        hook_script = server.with_name("hook.py")
        entry, config_check = read_config(config_dir / "mcp_config.json")

    checks = [
        check("python_version", "PASS" if sys.version_info >= (3, 9) else "FAIL", sys.version.split()[0]),
        probe_version("git_cli", executable_path("git") or "git"),
        check_codex(args, entry),
        check_files("repo_files" if args.repo_only else "installed_files", server, skill, analytics, hook_script),
    ]
    if not args.repo_only:
        state_override = os.environ.get("CODEX_CASTOR_STATE_DIR")
        state_dir = Path(state_override).expanduser().absolute() if state_override else gemini / SERVER_NAME
        checks.extend([
            config_check, check_hooks(config_dir / "hooks.json", hook_script), check_rules(gemini / "GEMINI.md"),
            check_cli_statusline(gemini / "antigravity-cli" / "settings.json", server.with_name("statusline.py")),
            check_composer_cdp(entry, server.parent, state_dir),
        ])
    checks.append(check_handshake(server, entry))
    ok = all(item["status"] != "FAIL" for item in checks)
    if args.json:
        print(json.dumps({"ok": ok, "checks": checks}, indent=2))
    else:
        print(f"{'Check':<21} {'Status':<6} Details")
        for item in checks:
            print(f"{item['name']:<21} {item['status']:<6} {item['message']}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
