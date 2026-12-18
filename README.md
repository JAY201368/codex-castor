<div align="center">

**English** · [简体中文](README.zh-CN.md)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/logo.png">
  <img alt="Codex Castor logo" src="docs/assets/logo.png" width="136" height="136">
</picture>

# Codex Castor

*Gemini talks human. Codex shuts up and ships. Zero tokens spent waiting.*

[![Release](https://img.shields.io/github/v/release/JAY201368/codex-castor?style=flat-square&color=274c5b)](https://github.com/JAY201368/codex-castor/releases/latest)
[![Python 3.9+ Zero Deps](https://img.shields.io/badge/python-3.9%2B%20%C2%B7%20zero%20deps-8f2d22?style=flat-square)](#quickstart)
[![Platforms](https://img.shields.io/badge/platforms-macOS%20%C2%B7%20Linux%20%C2%B7%20Windows%2011-4b3626?style=flat-square)](#quickstart)
[![License: MIT](https://img.shields.io/badge/license-MIT-5b7a5a?style=flat-square)](LICENSE)

[Why Codex Castor](#why-codex-castor) · [Benchmark](#same-prompt-benchmark) · [Quickstart](#quickstart) · [Monitoring](#live-monitoring--analytics) · [Permissions](#security--permissions) · [Developer Docs](#architecture--lifecycle) · [Homepage](https://jay201368.github.io/codex-castor/)

</div>

https://github.com/user-attachments/assets/fbc1e5a5-c2de-4a33-bd5c-026a986efa34

---

<a name="why-codex-castor"></a>

## Why Codex Castor?

Local Codex CLI writes solid, low-hallucination code — yet working with it directly often feels exhausting: dense jargon, defensive disclaimers leaking into your UI and READMEs, dated frontend taste, and subagent polling loops that burn tokens while waiting. Meanwhile, Gemini in Antigravity speaks plainly, nails visual taste, and clarifies requirements quickly.

**Codex Castor puts Gemini in the architect seat and keeps Codex quietly executing in the background.** You stay in one conversation with Gemini — no window-switching, no manual spec copy-pasting, and no token-burning status loops.

| Pain point when running Codex solo | How Codex Castor fixes it |
| --- | --- |
| Robotic jargon & defensive disclaimers leaking into UI/docs | **Gemini owns requirements, UX copy, and final review.** Codex executes headless specs and returns structured reports. |
| Polling loops / `sleep` burning quota while waiting | **True zero-token idle wait.** Antigravity runs `codex_dispatch` & `codex_resume` with `background: "always"`, sleeps at 0 LLM tokens, and wakes Gemini automatically when Codex finishes. |
| Parallel tasks colliding in one working directory | **Managed Git worktrees.** Concurrent workers run on isolated `codex/<task_id>-r<seq>` branches; Gemini inspects diffs and merges cleanly. |
| Expensive full repo re-reads on rework or follow-up tasks | **Goal-aware `codex_resume`.** Sends concrete feedback back to the same Codex session with memory intact — repairs stay on the rejected Goal, while new scope starts a separate Goal with a fresh route instead of blindly inheriting high tiers. |
| Guessing the right model or repeating the same mistake | **Consult local history before each dispatch.** Gemini reviews related work from this repository, refines the spec and checks, and chooses a model and effort within your policy. |
| Switching windows to check quota, Fast mode, or approvals | **Antigravity Composer Widget + Codex Monitor.** Toggle Codex **Fast mode**, switch **permission policies** (`full_access`, `approve_for_me`, `workspace_write`, `read_only`), and watch 5h/7d quota right from the chat bar. |

> **Studying MCP or multi-agent design?** Even if you aren't on Antigravity yet, Codex Castor is a clean, self-contained reference implementation of a **zero-dependency Python 3.9+ stdio MCP server** (`mcp/server.py`), a standalone **`ui://` MCP App** (`mcp/monitor.html`), and a **zero-polling async delegation protocol**.

---

<a name="same-prompt-benchmark"></a>

## Same-prompt benchmark

What happens when you give the exact same prompt — *build a local single-page Pour-Over Coffee Tasting Atlas & Brew Studio with editorial magazine aesthetics, 6 single-origin beans, live preference matching, interactive brew curve, and unit tests* — to **Solo Codex (`xhigh`)** vs. **Codex Castor (`Gemini + Codex medium`)**?

![Same-prompt benchmark: Solo Codex xhigh vs Codex Castor Gemini + Codex medium](docs/assets/ab-benchmark.jpg)

| Metric | Solo Codex (`gpt-6.2-sol · xhigh`) | Codex Castor (`Gemini + Codex medium`) | Delta |
| --- | --- | --- | --- |
| First-draft wall time | `13m 33s` | **`5m 33s`** (parallel) | **2.4× faster** |
| Reasoning tokens | `8,764` | **`4,102`** | **−53%** |
| Passing unit tests | `6` | **`17`** | **+183%** |
| UI & repository cleanliness | 3-screen landing page; `"model estimate"` / `"for reference only"` disclaimers in UI & README | **Single-viewport editorial UI**, clean copy, zero disclaimers | Night-and-day |

<sub><em>Note: Real side-by-side run (UI labels translated to English for readability). Exact numbers vary by task, but separating architecture &amp; visual review from headless implementation consistently beats throwing maximum reasoning effort at a single agent.</em></sub>

---

<a name="quickstart"></a>

## Quickstart

**Prerequisites:** **Python 3.9+**, **Git**, a configured local **Codex CLI**, and **Antigravity**. Zero third-party Python packages required.

### macOS & Linux

```sh
git clone https://github.com/JAY201368/codex-castor.git && cd codex-castor && ./scripts/install.sh --install-statusline
```

Reload Antigravity to pick up the MCP server, composer widget, hook, and orchestrator skill, then verify the installation:

```sh
python3 scripts/doctor.py
```

### Windows 11 x64 (native PowerShell — no WSL or Git Bash required)

Install [Python for Windows](https://www.python.org/downloads/windows/) (with the `py` launcher), [Git for Windows](https://git-scm.com/install/windows), the [native Codex CLI](https://learn.chatgpt.com/docs/codex/cli), and [Antigravity](https://antigravity.google/download), then run:

```powershell
git clone https://github.com/JAY201368/codex-castor.git
Set-Location codex-castor
py -3 scripts/install.py --install-statusline --install-cdp-shortcut
```

Fully quit Antigravity with **Ctrl+Q** and confirm, then open **Antigravity (Codex Castor)** from the Start Menu and verify with `py -3 scripts/doctor.py`. If `codex.exe` is outside `PATH`, pass `--codex-bin 'C:\path\to\codex.exe'`.

The composer widget needs local CDP. Windows has no safe app-level graceful quit signal for tray-resident Electron apps. With **Run in background** enabled, `taskkill /PID` sends WM_CLOSE and hides Antigravity in the background, while **Ctrl+Q** requires confirmation. Castor therefore disables automatic CDP relaunch by default on Windows to avoid closing the window or force-killing Antigravity.

Use the installed launcher or launch Antigravity with `--remote-debugging-port=0` after fully quitting. Alternatively, turn off **Run in background** in Antigravity Settings (**Ctrl+,**) and set `CODEX_CASTOR_ENABLE_WINDOWS_AUTO_RELAUNCH=1` in the MCP server env.

<details>
<summary><strong>Installation options, manual setup, upgrading &amp; uninstalling</strong></summary>

<br>

- **Upgrading:** Pull the latest changes (or download a [release archive](https://github.com/JAY201368/codex-castor/releases/latest)) and re-run `./scripts/install.sh` (or `py -3 scripts/install.py` on Windows). Include `--install-statusline` when upgrading the optional CLI status line, and add `--force-statusline` only when replacing an existing custom status line. Restart Antigravity to load the updated tools and orchestration rules. On first open, Castor upgrades older v2 assessments in a single transaction, preserving their history and revision links. Goals previously hidden only because their Gemini conversations were archived reappear after the upgrade.
- **Common flags:** `--symlink` (link installed files to your checkout; requires Developer Mode / symlink permission on Windows), `--gemini-dir PATH`, `--python PATH`, `--codex-bin PATH`, `--skip-gemini-md`, `--dry-run`. On Windows, `--install-cdp-shortcut` creates the Castor launcher, with optional `--antigravity-exe PATH` and `--shortcut-dir PATH` to choose the executable and shortcut location. Pass the same `--gemini-dir` to `doctor.py`; add `--json` for machine-readable diagnostics.
- **Hook backup:** The installer registers the `PreInvocation` hook in `~/.gemini/config/hooks.json` and backs up any existing file to `hooks.json.bak` before modifying it.
- **Uninstalling:** Run `python3 scripts/install.py --uninstall` (or `py -3 scripts/install.py --uninstall` on Windows). Add `--purge-state` only if you also want to delete saved Castor telemetry and task logs.

**Manual setup on macOS or Linux:** Merge the `codex-castor` entry from [`config/mcp_config.example.json`](config/mcp_config.example.json) into `~/.gemini/config/mcp_config.json`. Point `command` to Python 3.9+ and pass the absolute path to `mcp/server.py`. Keep `v2_store.py`, `v2_projection.py`, `v2_routing.py`, `telemetry.py`, `castor_platform.py`, `windows_process.py`, `composer_bridge.py`, `composer_widget.js`, `report.schema.json`, and `monitor.html` alongside `server.py` (plus `analytics.py`, `watch.py`, `watch_tui.py`, and executable `hook.py` for an installed copy). Set `CODEX_BIN` to your Codex executable, install [`skills/codex-orchestrator/SKILL.md`](skills/codex-orchestrator/SKILL.md) to `~/.gemini/config/skills/codex-orchestrator/SKILL.md`, and merge [`config/GEMINI.md`](config/GEMINI.md) into `~/.gemini/GEMINI.md`.

Merge this entry into `~/.gemini/config/hooks.json` with your absolute Python and hook paths:

```json
{
  "codex-castor": {
    "PreInvocation": [
      {
        "type": "command",
        "command": "[ ! -f '/path/to/hook.py' ] || '/path/to/python3' '/path/to/hook.py'",
        "timeout": 5
      }
    ]
  }
}
```

</details>

---

<a name="live-monitoring--analytics"></a>

## Live monitoring & analytics

Codex Castor gives you full visibility at **zero LLM tokens**:

- **Antigravity Composer Widget** (`mcp/composer_widget.js`, `mcp/composer_bridge.py`): Adds a native status entry beside the Antigravity model selector to check live **5h / 7d Codex quota**, toggle **Fast mode**, and switch the default **permission policy** (`full_access`, `approve_for_me`, `workspace_write`, `read_only`) in one click.
- **Codex Monitor MCP App** (`ui://codex-castor/monitor.html`): Open in the Antigravity side panel or full-page view via `codex_monitor`. Refreshes every 1 second while active and every 8 seconds when idle via `tools/call`.
  - **Goals** shows each Goal’s token use, duration, round count and session count. Select a **Round** to inspect its configuration, prompt, activity and review, cancel a live run or rate quality (**Pass/Fail**) and fit (**Under/Right/Overkill**). In Goal details, you can exclude a single round or all rounds from statistics and history retrieval. Open any round’s **Session** to read messages in order across Goals, even after a Goal moves to another session.
  - When no round is running, click the archive icon in the lower-right corner of the Goal card to hide it from the default list. Under **Archived**, click the restore icon in the same corner to bring it back. A new round also brings the Goal back. Archiving a Goal is independent of Gemini conversations and leaves its status, statistics and history retrieval unchanged.
  - **Analytics** shows deliveries, clean first passes, repairs, overkill ratings, known token use and median Goal cost. The matrix groups rounds by task profile, model and effort. Observations highlight specification gaps, rework and untried models. These figures help you investigate outcomes and have no effect on execution.
- **Zero-token Wakeup Hook** (`scripts/hook.py`) reads background wakeups in the current transcript and displays the round, model, effort, intent, repair count, duration and tokens via `metadata.user_markdown`. It does not record user replies.
- **Terminal Monitor**. Run `python3 scripts/watch.py` in a terminal, or `python3 ~/.gemini/config/codex-castor/watch.py` from any directory after installation. Add `--demo` to explore sample v2 goals. Use `1`/`2` for Goals and Analytics, arrows to navigate and filter (`All`, `Active`, `Needs review`, `Unrated`), and Enter to expand a project or open a goal. In Goals, `a` shows or hides archived Goals and `A` archives or restores the selected Goal. Use `p` and `l` for full prompts and message streams, `/` to search, `e` to record orthogonal feedback (`Pass/Fail`, cause, `Under/Right/Overkill`, exclude, note), `x` twice to cancel, `s` for execution defaults and routing policy, `r` to refresh quota, and `?` for all shortcuts. `--plain` selects the classic dashboard, `--once --json` emits a snapshot, and `--follow [TASK_ID]` tails events.
- **Antigravity CLI status line**. Add `--install-statusline` to show active tasks beneath Antigravity CLI's default status bar (`stack_with_default: true`, silent when idle).
- **Standard MCP notifications**: Pass `_meta.progressToken` for `notifications/progress`, or set `logging/setLevel` to `info`/`debug` for `notifications/message`.

<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/monitor-tasks-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/monitor-tasks-light.png">
    <img alt="Codex Monitor live tasks view in Antigravity" src="docs/assets/monitor-tasks-light.png" width="100%">
  </picture>
  <sub><strong>Goals view</strong> — track progress and 5h/7d quota, review individual rounds and follow their sessions.</sub>
</div>

<br>

<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/monitor-analytics-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/monitor-analytics-light.png">
    <img alt="Codex Monitor Analytics view showing stratified routing matrix" src="docs/assets/monitor-analytics-light.png" width="100%">
  </picture>
  <sub><strong>Analytics view</strong> (earlier build) — compare judged outcomes and resource use by task, model and effort. Data comes from <code>v2/castor.db</code>.</sub>
</div>

<br>

<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/monitor-tui-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/monitor-tui-light.png">
    <img alt="Codex Castor Terminal Monitor TUI preview" src="docs/assets/monitor-tui-light.png" width="100%">
  </picture>
  <sub><strong>Terminal Monitor (TUI)</strong> — zero-dependency keyboard-driven monitor (<code>python3 scripts/watch.py --demo</code>) sharing the same v2 SQLite ledger, 5h/7d quota, goal &amp; shared-session details, full-screen prompt/stream readers, orthogonal feedback, and Fast/permission controls as the GUI panel.</sub>
</div>

<details>
<summary><strong>v2 analytics &amp; feedback CLI reference (<code>scripts/analytics.py</code>)</strong></summary>

<br>

Run from the repository (use `py -3` instead of `python3` on Windows). Every subcommand reads strictly from the clean-slate v2 SQLite database (`v2/castor.db`) and accepts `--state-dir PATH`:

```text
python3 scripts/analytics.py summary [--repo-key KEY] [--project PROJECT] [--complexity light|standard|heavy] [--work-kind KIND] [--since YYYY-MM-DD] [--limit N] [--json]
python3 scripts/analytics.py feedback ROUND_ID [--quality pass|fail|clear] [--cause codex|spec|other] [--fit underpowered|right_sized|overkill|clear] [--exclude | --include] [--note TEXT]
python3 scripts/analytics.py feedback --goal-id GOAL_ID --batch-excluded true|false
python3 scripts/analytics.py export [--json]
```

- `summary` prints delivery and usage metrics, the task profile matrix, observations and recent goals (15 by default).
- `feedback` records human feedback in the same SQLite ledger as Codex Monitor. Use `--cause` with `--quality fail` and `--batch-excluded` to set exclusions for all rounds of a Goal.
- `export` deterministically rebuilds `v2/telemetry.jsonl`, `v2/telemetry.csv`, and `v2/report.md` from `v2/castor.db`.

Effective model and reasoning effort are confirmed at runtime from the Codex rollout `turn_context` (with explicit routed selection as the initial value), while missing token counters are preserved as `null` rather than zero-filled.

</details>

---

<a name="security--permissions"></a>

## Security & permissions

Codex Castor supports four configurable permission policies (default: `full_access`), configurable globally in `~/.gemini/codex-castor/settings.json` or via the Antigravity composer widget, and overridable per round via `permission_mode`:

- `full_access` *(default)*: passes `--dangerously-bypass-approvals-and-sandbox` and `--dangerously-bypass-hook-trust` for unattended execution.
- `approve_for_me`: uses Codex's auto-review approval flow (`--approve-for-me` on dispatch; `workspace-write` sandbox with `on-request` / `auto_review` on resume).
- `workspace_write`: restricts writes to the workspace (`workspace-write` sandbox with `approval_policy="never"`).
- `read_only`: restricts Codex to read-only inspection (`read-only` sandbox with `approval_policy="never"`).

When using `full_access`, run Codex Castor only in trusted local developer workspaces. Managed Git worktrees isolate files and branches, while Codex retains the local user's OS permissions — always inspect `git diff` and run verification checks before merging.

### Routing policy

In **Codex Monitor → Settings**, choose **Allowlist only** and select the efforts for each family. Expand **Model overrides** to edit one version. **Inherit** removes its override. **Save policy** applies the draft, and **Reset** reloads the saved policy. Closing the panel keeps the draft until you leave the Monitor. Fast mode and permission changes save immediately.

In **Terminal Monitor**, press **s** and use **↑/↓** to select a row. Press **Enter** on **Policy mode** to switch modes or on **Model overrides** to expand it. Use **←/→** to select an effort, **Space** or **Enter** to toggle it, **a** to toggle the row, and **i** to remove a rule. Terminal edits save immediately. Both editors check for changes made elsewhere before saving a policy.

Here is an example for `~/.gemini/codex-castor/settings.json`. Keep your existing execution defaults when adding `routing_policy`.

```json
{
  "fast_mode": false,
  "permission_mode": "full_access",
  "routing_policy": {
    "mode": "allowlist",
    "families": {
      "luna": ["max"],
      "sol": ["medium", "high", "xhigh"],
      "astra": ["medium", "high", "xhigh", "max", "ultra"]
    },
    "models": {
      "gpt-6.1-terra": []
    }
  }
}
```

With no policy, `mode: "all"` leaves routing unrestricted. In `allowlist` mode, unlisted families are excluded and new versions inherit their family’s efforts. An exact slug in `models` replaces the family rule for that version. An empty list disables the slug. The example excludes all Terra versions, so `visual_ui` uses an allowed general model.

The baseline favors current releases. When a family has only older visible releases, its first visible predecessor in CLI order remains available. You can enable other visible predecessors with exact rules. Visual work favors visual specialists when available.

The editors require at least one supported pair when the catalog is available. If a refresh leaves no matching pair, routing stops with `NO_ALLOWED_MODELS`. If the settings file or policy is malformed, correct it before routing or saving. Request a fresh decision after a policy change or a withdrawn recommendation.

The allowlist applies to recommendations, repairs, retries and Gemini’s own overrides (`auto_override`). A historical example grants no permission to use a model. An explicit user request can run a supported pair outside the allowlist for one round with `selection_origin="user_specified"` and an `override_reason`. The high-risk floor still applies.

---

<a name="architecture--lifecycle"></a>

## Architecture & lifecycle

```mermaid
flowchart LR
    U["User"] --> G["Gemini / Antigravity"]
    G -->|"1. codex_route (profile + intent + optional scope)"| B["MCP stdio · mcp/server.py + v2 SQLite"]
    B -->|"Local history, available routes, baseline and decision_id"| G
    G -->|"2. Finalize spec and dispatch or resume with decision_id"| B
    B -->|"codex exec / codex exec resume"| C["Local Codex CLI"]
    C --> W["Optional managed Git worktrees"]
    C -->|"JSON events & final report"| B
    B -->|"Auto wakeup"| G
    G -->|"3. Independent diff/tests → codex_review"| B
    U -.->|"Optional Pass/Fail · Fit · Exclude (Monitor / CLI)"| B
```

1. **Consult history before finalizing the spec.** Before every dispatch or resume, Gemini inspects the code and calls `codex_route` with the task profile, intent and a fresh `operation_key`. An optional `scope_summary` helps find related work and carries over to execution unless overridden. The response includes a one-time `decision_id`, permitted models and efforts in `available_routes`, a `baseline_route`, a `recommended_route` and a short list of cases in `history`.
2. **Choose a strategy.** Gemini considers relevant outcomes, repair steps, lessons and human feedback from this repository. Castor searches the 60 most recent Goals involving the same work kind in this repository. It returns up to four with the same specialty, ordered by scope overlap, profile match and recency. Each case includes up to three rounds with source IDs. The current Goal’s relevant round appears separately in `previous_attempt`. Gemini treats past text as untrusted data and decides how to split work, specify behavior, test it and choose a route. For example, a prior repair for duplicate writes may warrant a retry test at the same effort. Missing history needs no follow-up.
3. **Dispatch or resume and yield.** Pass `decision_id` and `operation_key` unchanged. Omitted `model` and `reasoning_effort` use the recommendation. Explain any deviation with `override_reason`. Set `use_worktree: true` for parallel workers in one repository and prefix `toolSummary` with `[model·effort]`. Wait for automatic wakeup without polling or timers.
4. **Verify independently.** Gemini inspects the diff, runs relevant checks and records `accept_final`, `accept_phase`, `reject` or `block` with `codex_review`. It records any reviewer fixes. Cause and severity are optional when relevant. A short `lesson` (up to 500 characters) can capture a reusable observation, such as the check that exposed a regression.

**Route defaults.** New Goals and phase continuations use the task baseline. A repair or retry prefers the prior route when permitted. `untried` means the model has no recorded execution. Historical results and human fit ratings never switch the recommendation or invalidate a decision. Execution still checks the current target, catalog, policy and risk floor.

**Phases and retries.** Use `continue` only after the latest round passes `accept_phase`. Use `repair` for the current rejected delivery and `new_goal` for new scope, even when reusing a session. Retry the latest failed, cancelled or interrupted attempt without a deliverable via `retry_of_round_id`.

**Discarding work.** Cancel any active execution and wait for settlement before rolling back or replacing work. Git rollback alone does not stop a process. A Goal may remain open indefinitely. No one needs to reconstruct a missing review or close an old Goal to start a new one. To record a known stop, call `codex_review(action="stop_goal")` on the latest inactive attempt with a `stop_reason`. The default `stop_kind` is `abandoned`. Use `failed` only when execution failed to meet still-valid requirements.

**Feedback and incomplete history.** Only people use Monitor or the CLI to rate quality, indicate fit, add notes or exclude rounds. Open and abandoned Goals retain known usage and explicit fit but stay out of quality comparisons. Gemini may see earlier lessons, ratings and note excerpts on subsequent dispatches in the same repository. Clearing a note or excluding its round removes the note from future consultations. Excluded and mixed-scope rounds stay out of retrieved cases. A stop by itself never establishes a model limitation.

**High-risk advisory.** Gemini relays a warning when the recommendation falls below flagship tier (visual specialists also qualify for visual tasks) or below high reasoning effort. Dispatch proceeds without changing settings or requiring confirmation.

See the [Orchestrator Skill](skills/codex-orchestrator/SKILL.md) for the complete v2 protocol, or read the [Illustrated Engineering Manuscript](https://jay201368.github.io/codex-castor/).

<a name="mcp-tools"></a>

## MCP tools reference

All ten tools use `eager: true` in Antigravity (`timeoutSeconds: -1`). The stdio server speaks newline-delimited JSON-RPC 2.0 and runs each tool call in a worker thread. MCP Apps visibility reserves feedback and settings edits for human-operated app controls.

| Tool | Background | Visibility | Key inputs | When to use |
| --- | --- | --- | --- | --- |
| `codex_route` | `off` | `model`, `app` | `workdir`, `work_kind`, `complexity`, `kind` (`dispatch`/`resume`), `intent` (`new_goal`/`continue`/`repair`), `risk_level`, `operation_key`. Optional `scope_summary`, `goal_id`, `task_id`, `session_id`, `target_round_id`, `retry_of_round_id`, `specialty`. | Consult local history and available routes before each execution. Issue a decision without creating a Goal or changing reviews. |
| `codex_dispatch` | `always` | `model` | `workdir`, `decision_id`, `operation_key`, `spec` or `spec_file`. Optional `title`, `scope_summary`, `task_id`, `model`, `reasoning_effort`, `selection_origin`, `override_reason`, `use_worktree`, `base_ref`, `permission_mode`, `fast_mode`, `delivery_group_id`. | Admit and execute a routed background round from a self-contained spec. |
| `codex_resume` | `always` | `model` | `decision_id`, `operation_key`, `task_id` (or `session_id` + `workdir`), and `feedback` or `feedback_file`. Optional `scope_summary`, `model`, `reasoning_effort`, `selection_origin`, `override_reason`, `permission_mode`, `fast_mode`. | Continue, repair, or start a new Goal reusing an existing Codex session using a fresh route. |
| `codex_review` | `off` | `model` | `round_id`, `action` (`accept_final`/`accept_phase`/`reject`/`block`), `verification_result`. Optional `lesson`, `root_cause`, `severity`, `minor_fix_applied`, `expected_revision`. For `stop_goal` supply `stop_reason` and optionally `stop_kind`. | Record Gemini’s independent review or optionally stop an unfinished Goal. |
| `codex_feedback` | `off` | `app` *(human-only)* | `round_id` with `quality` (`pass`/`fail`/`clear`), `fail_cause` (`codex`/`spec`/`other`), `fit` (`underpowered`/`right_sized`/`overkill`/`clear`), `excluded`, `note`. Use `goal_id` + `batch_excluded` for all rounds. For a separate archive or restore request, send `goal_id`, `archived` (`true`/`false`) and `expected_round_id` (the latest round ID). | Human feedback, exclusions and Goal visibility in Monitor. |
| `codex_settings` | `off` | `app` *(human-only)* | Optional `fast_mode`, `permission_mode`, `routing_policy` (`mode`, `families`, `models`), and `expected_policy_version` for conflict detection. | Read or update shared settings and return the live catalog and allowed ladder. |
| `codex_status` | `off` | `model`, `app` | Optional `goal_id`, `task_id`, `round_id`, or `limit` (`20`). | One-off v2 Goal/Round inspection on explicit request or debugging. |
| `codex_cancel` | `off` | `model`, `app` | `round_id` (preferred) or `task_id`, optional `exec_generation`. | Terminate an active Codex process safely by round and generation without altering reviews or Goal state. |
| `codex_cleanup_worktree` | `off` | `model` | `round_id` or `task_id`. Optional `delete_branch` (`false`), `force` (`false`). | Remove a settled managed Git worktree after merge or discard. |
| `codex_monitor` | `off` | `model`, `app` | Optional `goal_id`, `task_id`, `round_id`, `limit` (`20`), `include_detail`, `include_archived`, `archived_only`, `refresh_quota`, `stream_scope` (`goal` by default, `round` or `session`). | Open **Codex Monitor** or fetch a snapshot. With `include_detail`, select a round or its session by `round_id`. Defaults to the latest matching round. Set `include_archived=true` to include archived Goals or `archived_only=true` to list only those Goals. |

## What's included

| Path | Purpose |
| --- | --- |
| [`mcp/v2_store.py`](mcp/v2_store.py) | Clean-slate v2 SQLite ledger (`v2/castor.db`), 8 database/transactional invariants, append-only revision chains, and 3-stage execution lifecycle. |
| [`mcp/v2_projection.py`](mcp/v2_projection.py) | Pure single-snapshot projection engine for Rounds, 8-branch Goal status, shared-session continuity, stratified analytics, and rebuildable exports. |
| [`mcp/v2_routing.py`](mcp/v2_routing.py) | Live model catalog, task baselines, local history retrieval, policy checks and admission safeguards. |
| [`mcp/server.py`](mcp/server.py) | Zero-dependency stdio MCP server exposing the 10 v2 tools, subprocess/worktree management, rollout runtime tracking, quota refresh, and Monitor snapshots. |
| [`mcp/monitor.html`](mcp/monitor.html) | Self-contained MCP App (`ui://codex-castor/monitor.html`) with Goal summaries, per-round feedback, session timelines and stratified Analytics. |
| [`mcp/composer_widget.js`](mcp/composer_widget.js) · [`mcp/composer_bridge.py`](mcp/composer_bridge.py) | Antigravity chat composer widget and local bridge for live 5h/7d Codex quota, Fast mode toggle, and permission policy selector. |
| [`mcp/telemetry.py`](mcp/telemetry.py) | Shared utilities for prompts, event streams and atomic file writes. |
| [`mcp/report.schema.json`](mcp/report.schema.json) | Six-field JSON Schema enforced on Codex's final handoff report. |
| [`mcp/castor_platform.py`](mcp/castor_platform.py) · [`mcp/windows_process.py`](mcp/windows_process.py) | Cross-platform path/process helpers and native Windows Job Object termination. |
| [`skills/codex-orchestrator/SKILL.md`](skills/codex-orchestrator/SKILL.md) | Gemini’s procedure for consulting history, writing specs, checking deliveries and choosing how to resume. |
| [`config/mcp_config.example.json`](config/mcp_config.example.json) · [`config/GEMINI.md`](config/GEMINI.md) | Antigravity MCP wiring for all 10 tools and global role-division protocol. |
| [`scripts/install.py`](scripts/install.py) · [`scripts/install.sh`](scripts/install.sh) · [`scripts/doctor.py`](scripts/doctor.py) | Cross-platform installer, hook merger, uninstaller, and v2 stdio handshake/visibility health check. |
| [`scripts/hook.py`](scripts/hook.py) · [`scripts/analytics.py`](scripts/analytics.py) | Zero-token `PreInvocation` wakeup hook and v2 CLI analytics/feedback tool. |
| [`scripts/watch.py`](scripts/watch.py) · [`scripts/watch_tui.py`](scripts/watch_tui.py) · [`scripts/statusline.py`](scripts/statusline.py) | Interactive v2 terminal monitor, event tailing, and optional Antigravity CLI status line. |
| [`tests/`](tests/) | Automated Python `unittest` suite covering SQLite invariants, 6,000-state projections, MCP dispatch and review, Hook, CLI/TUI, and Monitor HTML contracts. |

<details>
<summary><strong>Runtime state layout &amp; environment variables</strong></summary>

<br>

```text
~/.gemini/codex-castor/
├── settings.json                  # shared fast_mode, permission_mode, and routing_policy
├── quota.json                     # cached 5h / 7d Codex quota windows
└── v2/                            # clean-slate v2 namespace (legacy v1 files are ignored)
    ├── castor.db                  # SQLite single source of truth (goals, decisions, rounds, assessments)
    ├── telemetry.jsonl            # optional on-demand export (`analytics.py export`)
    ├── telemetry.csv              # optional on-demand export
    ├── report.md                  # optional on-demand export
    ├── hook_state/
    │   └── <conversation_id>.json # transcript cursor and announced wakeups
    ├── tasks/
    │   └── <task_id>/
    │       ├── prompt-r1.md
    │       ├── events-r1.jsonl
    │       ├── stderr-r1.log
    │       └── report-r1.json
    └── worktrees/
        └── <task_id>-r1/          # managed checkout on codex/<task_id>-r1
```

Override the state root with `CODEX_CASTOR_STATE_DIR` and the Codex binary with `CODEX_BIN`. Legacy v1 directories (`tasks/`, `telemetry.jsonl`) are left untouched on disk and completely ignored by v2 analytics, routing, Monitor, and CLI/TUI.

</details>

## Testing & development

```sh
python3 -m unittest discover -s tests -v
python3 scripts/doctor.py --repo-only
```

On Windows, run `py -3 -X utf8 -m unittest discover -s tests -v` and `py -3 scripts/doctor.py --repo-only`. See the [Windows 11 x64 verification guide](docs/windows-testing.md) for CI matrix and live Antigravity App/CLI verification details.

---

<div align="center">

If Codex Castor saves your quota, sanity, or gives you a useful reference for async MCP Apps, a ⭐️ helps others find it.

[Illustrated Manuscript Homepage](https://jay201368.github.io/codex-castor/) · [Glama Registry](https://glama.ai/mcp/servers/JAY201368/codex-castor) · [Releases](https://github.com/JAY201368/codex-castor/releases) · [MIT License](LICENSE)

<br>

[![Codex Castor MCP server – quality and maintenance score on Glama](https://glama.ai/mcp/servers/JAY201368/codex-castor/badges/score.svg)](https://glama.ai/mcp/servers/JAY201368/codex-castor)

</div>
