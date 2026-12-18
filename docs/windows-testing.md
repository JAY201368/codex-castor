# Windows 11 x64 verification

[中文](#中文)

## Automated checks

Run from the checkout in PowerShell with native x64 Python and Git for Windows. The Windows tests use the in-box .NET Framework C# compiler to build a small fixture executable that exercises the same process and pipe handling as `codex.exe`. Node.js enables the existing Monitor JavaScript tests.

```powershell
py -3 -X utf8 -m unittest discover -s tests -v
py -3 scripts/doctor.py --repo-only
```

GitHub Actions runs these checks on Windows Server 2025 x64 with Python 3.9 and 3.14, and on macOS and Linux. The Windows CI job exercises the native APIs. Run the following checks on Windows 11 x64 with the actual Antigravity clients before declaring that baseline verified.

## Composer widget

MCP dispatch can work while the widget is missing. The widget also needs an Antigravity page reachable over the local Chrome DevTools Protocol (CDP).

Windows has no safe app-level graceful quit signal for tray-resident Electron apps. Antigravity 2.41.1 enables **Run in background** by default. The graceful `taskkill /PID` request sends WM_CLOSE, hiding the window in the tray while the host stays alive, and **Ctrl+Q** requires confirmation. Castor disables automatic CDP relaunch by default on Windows to avoid closing the user's window or force-killing the host.

Install the optional CDP launcher from PowerShell.

```powershell
py -3 scripts/install.py --install-statusline --install-cdp-shortcut
```

The installer discovers Antigravity and creates **Antigravity (Codex Castor)** in the user's Start Menu. Use `--antigravity-exe 'C:\path\to\Antigravity.exe'` to specify the executable and `--shortcut-dir 'C:\path\to\shortcuts'` to choose another directory. The installer records the shortcut in `~/.gemini/config/codex-castor/windows-shortcut.json` and removes that shortcut on uninstall.

Save your work, press **Ctrl+Q** in Antigravity and confirm quit. Wait for the original PID to exit, then open the Castor launcher. For manual setup, copy the original Windows shortcut and append a space and `--remote-debugging-port=0` after the closing quote of the executable path in **Target**. This requests a dynamic local port. Launch the shortcut and check the chat bar. Run `py -3 scripts/doctor.py` and look for a passing `composer_cdp` check. Missing CDP is reported as INFO, or WARN if a previous relaunch failed.

For automatic relaunch, first turn off **Run in background** in Antigravity Settings (**Ctrl+,**) and set `CODEX_CASTOR_ENABLE_WINDOWS_AUTO_RELAUNCH=1` in the MCP server env. `CODEX_CASTOR_DISABLE_AUTO_RELAUNCH=1` overrides this opt-in. To inspect the last automatic relaunch attempt, run this in PowerShell.

```powershell
$state = if ($env:CODEX_CASTOR_STATE_DIR) { $env:CODEX_CASTOR_STATE_DIR } else { "$HOME\.gemini\codex-castor" }
Get-Content (Join-Path $state 'cdp-relaunch.json') -Raw
```

Check `pid` and `attempted_at` against the affected session. The file only tracks the latest attempt. Older versions recorded just those two fields.

| Last `status` | What happened |
| --- | --- |
| `helper_failed` or stuck at `helper_pending` | The helper failed to start or never reported back. |
| `checking_host`, `requesting_exit`, `waiting_for_exit` | The helper is verifying the host, requesting a graceful close, or waiting for process exit. |
| `host_unverified` | The helper could not confirm the same Antigravity host without a CDP flag. It left the process alone. |
| `exit_request_failed`, `taskkill_timeout`, `taskkill_failed` | The graceful close command could not run, exceeded 5 seconds, or returned a nonzero `taskkill_returncode` and the host stayed alive. |
| `exit_timeout` or `exit_unknown` | The original PID was still alive after 10 seconds or its exit could not be verified. Check the tray and any quit confirmation. Castor stops here without forcing exit or opening a second instance. |
| `launch_failed` or `cdp_timeout` | The replacement could not start, or no eligible CDP page appeared within 20 seconds of launch. Check `new_pid` if present. |
| `launched` | The replacement started and the helper is waiting for a CDP page. |
| `cdp_ready` | Castor found an eligible page. If the widget is still missing, check the MCP logs for attach errors. |

After a failed attempt, fully quit Antigravity and use the CDP launcher above.

## Windows 11 x64 end-to-end checks

1. Sign in to the native Codex CLI and to Antigravity App and CLI. Use a standard Windows account and a disposable Git repository. Include spaces and non-ASCII characters in the repository path. Verify `Get-Command git.exe, codex.exe` and `agy --version` in PowerShell.
2. Run `py -3 scripts/install.py --install-statusline --install-cdp-shortcut`. Fully quit Antigravity and launch from the Castor shortcut, then run `py -3 scripts/doctor.py`. Check the Git and Codex probes, the installed MCP and hook entries, the status line, `composer_cdp`, and the MCP handshake. Rerun the installer and check that it preserves existing unrelated settings.
3. In the App, request a small edit using `codex_dispatch` with `use_worktree: true`. Confirm that dispatch runs in the background and Antigravity wakes automatically on completion. Ask for a follow-up change, verify the first reply appears verbatim in the previous round, and run `codex_resume` using the original task ID. Inspect the report and the worktree diff.
4. Open Codex Monitor while a task is active. Check live activity, session details, and the quota indicator when the Codex account provides quota data. Add feedback and check it in both Monitor and `py -3 scripts/analytics.py summary`. Run `py -3 scripts/watch.py --follow TASK_ID` in PowerShell. In Antigravity CLI, verify the status line shows a live task below the built-in status and clears once the task ends.
5. Dispatch a slow task in the disposable repository and have it start a child process. Use **Cancel** in Monitor, then repeat on a separate task using MCP request cancellation. Check that each task changes to `cancelled` and its recorded workers and descendants exit. Repeat while closing the Antigravity client and confirm its active task leaves no worker behind. Use Task Manager or `Get-CimInstance Win32_Process` to check the recorded PIDs.
6. Review or discard the worktree edits, then use `codex_cleanup_worktree` and check `git worktree list`. Close Antigravity and run `py -3 scripts/install.py --uninstall`. Verify the managed settings and Castor CDP shortcut are removed, other entries remain, and the runtime state is preserved. In the disposable test installation, run the command again with `--purge-state` and check that the saved state is removed.

## 中文

### 自动化检查

在 Windows 11 x64 的 PowerShell 中，从仓库目录用原生 Python 和 Git for Windows 执行。测试用系统自带的 .NET Framework C# 编译器生成测试程序，走与 `codex.exe` 相同的进程和管道路径。安装 Node.js 后会额外执行现有 Monitor JavaScript 测试。

```powershell
py -3 -X utf8 -m unittest discover -s tests -v
py -3 scripts/doctor.py --repo-only
```

GitHub Actions 在 Windows Server 2025 x64 上用 Python 3.9、3.14 检查原生 API，并回归 macOS 和 Linux。Windows 11 x64 验收还需用真实的 Antigravity App 和 CLI 执行以下流程。

### 输入栏组件

MCP 派发正常时，输入栏组件仍可能缺失。组件还需要通过本机 Chrome DevTools Protocol（CDP）连接 Antigravity 页面。

Windows 缺少适用于驻留系统托盘的 Electron 应用的安全、优雅退出信号。Antigravity 2.41.1 默认启用 **Run in background**（后台运行）。`taskkill /PID` 发送 WM_CLOSE，窗口隐藏到托盘后主进程仍在运行，而 **Ctrl+Q** 需要用户确认。因此 Castor 在 Windows 上默认关闭 CDP 自动重启，避免主动关闭窗口或强制结束主进程。

在 PowerShell 中安装可选的 CDP 启动快捷方式。

```powershell
py -3 scripts/install.py --install-statusline --install-cdp-shortcut
```

安装器会查找 Antigravity，并在用户开始菜单中创建 **Antigravity (Codex Castor)**。可通过 `--antigravity-exe 'C:\path\to\Antigravity.exe'` 指定程序路径，通过 `--shortcut-dir 'C:\path\to\shortcuts'` 指定其他快捷方式目录。安装器在 `~/.gemini/config/codex-castor/windows-shortcut.json` 中记录快捷方式路径，卸载时会删除该快捷方式。

先保存工作，在 Antigravity 中按 **Ctrl+Q** 并确认退出。等原 PID 退出后，通过 Castor 快捷方式启动。手动设置时，可复制原 Windows 快捷方式，在“目标”中可执行文件路径的右引号后加一个空格和 `--remote-debugging-port=0`，该参数会请求动态分配本机端口。通过快捷方式启动后检查聊天输入栏。运行 `py -3 scripts/doctor.py`，确认 `composer_cdp` 检查通过。未检测到 CDP 时显示 INFO，若上次重启失败则显示 WARN。

如需自动重启，先在 Antigravity 设置（**Ctrl+,**）中关闭 **Run in background**，并在 MCP 服务的环境变量中设置 `CODEX_CASTOR_ENABLE_WINDOWS_AUTO_RELAUNCH=1`。`CODEX_CASTOR_DISABLE_AUTO_RELAUNCH=1` 优先于该设置。在 PowerShell 中查看最近一次自动重启记录。

```powershell
$state = if ($env:CODEX_CASTOR_STATE_DIR) { $env:CODEX_CASTOR_STATE_DIR } else { "$HOME\.gemini\codex-castor" }
Get-Content (Join-Path $state 'cdp-relaunch.json') -Raw
```

先核对 `pid` 和 `attempted_at` 是否对应本次启动。文件只保留最近一次尝试，旧版只记录这两个字段。

| 最后的 `status` | 含义 |
| --- | --- |
| `helper_failed` 或一直停在 `helper_pending` | 辅助进程启动失败或没有回报进度。 |
| `checking_host`、`requesting_exit`、`waiting_for_exit` | 正在验证主进程、请求优雅退出或等待进程退出。 |
| `host_unverified` | 无法确认目标仍是原来未带 CDP 参数的 Antigravity 主进程，已跳过关闭。 |
| `exit_request_failed`、`taskkill_timeout`、`taskkill_failed` | 关闭命令无法执行、执行超过 5 秒，或 `taskkill_returncode` 非零且原进程仍在运行。 |
| `exit_timeout` 或 `exit_unknown` | 等待 10 秒后原 PID 仍在运行，或无法确认它已退出。检查系统托盘和退出确认框。Castor 会停止尝试，不会强制结束进程或启动第二个实例。 |
| `launch_failed` 或 `cdp_timeout` | 新进程启动失败，或启动后 20 秒内没找到符合条件的 CDP 页面。若有 `new_pid`，可据此检查新进程。 |
| `launched` | 新进程已启动，正在等待 CDP 页面。 |
| `cdp_ready` | 已找到符合条件的页面。如果组件仍未出现，检查 MCP 日志中的连接错误。 |

自动重启失败后，请完全退出 Antigravity，再通过上述 CDP 快捷方式启动。

### Windows 11 x64 实机检查

1. 用普通 Windows 账户登录原生 Codex CLI、Antigravity App 和 CLI。准备一个可丢弃的 Git 仓库，路径包含空格和中文。在 PowerShell 中确认 `Get-Command git.exe, codex.exe` 和 `agy --version` 可用。
2. 运行 `py -3 scripts/install.py --install-statusline --install-cdp-shortcut`。完全退出 Antigravity 并通过 Castor 快捷方式启动后，运行 `py -3 scripts/doctor.py`，检查 Git、Codex、MCP 配置和握手、钩子、状态栏及 `composer_cdp`。再次运行安装器，确认其他已有配置保留。
3. 在 App 中用 `codex_dispatch` 派发一个小改动，并设置 `use_worktree: true`。确认任务在后台运行，结束后自动唤醒 Antigravity。提出一项追加修改，确认上一轮原样保存首条回复，再用原任务 ID 调用 `codex_resume`。检查交付报告和 worktree 改动。
4. 任务运行中打开 Codex Monitor，检查实时活动、会话详情，以及账户提供额度数据时的额度显示。提交反馈，确认 Monitor 和 `py -3 scripts/analytics.py summary` 都能看到结果。用 `py -3 scripts/watch.py --follow TASK_ID` 跟踪任务。在 Antigravity CLI 中确认任务显示在内置状态栏下方，结束后清空。
5. 在测试仓库派发一个会启动子进程的慢任务，从 Monitor 点击 **Cancel**，再对另一个任务测试 MCP 请求取消。确认任务进入 `cancelled`，记录的进程和后代都退出。另起任务后关闭 Antigravity，检查也能清理进程。可用任务管理器或 `Get-CimInstance Win32_Process` 核对 PID。
6. 审查或丢弃 worktree 的改动后，调用 `codex_cleanup_worktree`，并用 `git worktree list` 验证。关闭 Antigravity，运行 `py -3 scripts/install.py --uninstall`，确认安装器写入的配置和 Castor CDP 快捷方式已移除、其他配置与运行状态保留。在这套测试安装上再带 `--purge-state` 执行一次，确认历史状态已删除。
