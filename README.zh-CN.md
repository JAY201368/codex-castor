<div align="center">

[English](README.md) · **简体中文**

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/logo.png">
  <img alt="Codex Castor 徽记" src="docs/assets/logo.png" width="136" height="136">
</picture>

# Codex Castor

*只跟 Gemini 聊，Codex 闷声写，挂机不烧 Token。*

[![Release](https://img.shields.io/github/v/release/JAY201368/codex-castor?style=flat-square&color=274c5b)](https://github.com/JAY201368/codex-castor/releases/latest)
[![Python 3.9+ 零依赖](https://img.shields.io/badge/python-3.9%2B%20%C2%B7%20zero%20deps-8f2d22?style=flat-square)](#quickstart)
[![支持平台](https://img.shields.io/badge/platforms-macOS%20%C2%B7%20Linux%20%C2%B7%20Windows%2011-4b3626?style=flat-square)](#quickstart)
[![MIT 许可证](https://img.shields.io/badge/license-MIT-5b7a5a?style=flat-square)](LICENSE)

[为什么用 Castor](#why-codex-castor) · [同题实测](#same-prompt-benchmark) · [快速安装](#quickstart) · [监控与分析](#live-monitoring--analytics) · [安全与权限](#security--permissions) · [开发者文档](#architecture--lifecycle) · [手稿主页](https://jay201368.github.io/codex-castor/index.zh-CN.html)

</div>

https://github.com/user-attachments/assets/2d9f6c83-0cc8-4282-ad5e-82aa03b98218

---

<a name="why-codex-castor"></a>

## 为什么使用 Codex Castor？

本地 Codex CLI 写代码扎实、幻觉极低，但直接对话的体验常常很折磨：满嘴黑话、防御性免责套话渗进 UI 和文档、前端审美偏旧，以及子代理轮询反复烧 Token。相比之下，Antigravity 里的 Gemini 说人话、审美在线、需求对齐极快。

**Codex Castor 让 Gemini 坐镇架构师与验收位，把 Codex 留在后台静默交付。** 你全程只在一个窗口里跟 Gemini 对话——不用切窗口传话、不用手贴规格，也不会在等待时白烧额度。

| 单用 Codex 时的常见痛点 | Codex Castor 的机制级解法 |
| --- | --- |
| 满嘴黑话、防御性文案污染仓库与界面 | **Gemini 统一把关需求、交互文案与代码验收。** Codex 只按规格静默执行并回传结构化报告。 |
| 长任务轮询 / `sleep` 空转烧额度 | **真正零 Token 空闲等待。** Antigravity 以 `background: "always"` 跑派发与续接，主对话休眠不耗 Token，完工自动唤醒。 |
| 并发任务在同一工作区互相覆盖 | **托管 Git Worktree 隔离。** 每个并发任务独立运行在 `codex/<task_id>-r<seq>` 分支，验收无误后再合并清理。 |
| 返工或顺手追加需求时要重读整个仓库，或误将新需求算成返工 | **Goal 与 Session 解耦的 `codex_resume`。** 返修精准打回原 Goal 的最近交付；复用热上下文做新需求时自动新开独立 Goal 并重新选档，不再机械继承高配模型。 |
| 每次都凭感觉选档，反复踩同一个坑 | **派发前查阅本仓库的相似案例。** Gemini 参考验收结果、返修经过和用户反馈，改进规格与检查项，并在你允许的范围内选择模型和推理强度。 |
| 看限额、切 Fast 模式或权限策略要翻配置 | **Antigravity 输入栏组件 + Codex Monitor。** 在聊天输入框旁一键切换 **Fast 模式**、**权限策略**（四档可选）并查看 5h/7d 剩余限额。 |

> **在研究 MCP 或多 Agent 架构？** 即使你目前还没用 Antigravity，Codex Castor 也是一个干净、自洽的参考实现：纯 Python 3.9+ 标准库 **stdio MCP 服务端**（`mcp/server.py`）、独立单文件 **`ui://` MCP App**（`mcp/monitor.html`）与 **零轮询异步编排协议**。

---

<a name="same-prompt-benchmark"></a>

## 同题实测对比

使用完全相同的提示词——*构建一个本地单页「手冲咖啡风味图鉴与冲煮台」Web 应用，杂志风视觉、6 款单品豆、实时风味偏好匹配、交互式分段注水曲线与通过的单元测试*——对比 **单用 Codex（`xhigh`）** 与 **Codex Castor（`Gemini + Codex medium`）**：

![同题实测对比：单用 Codex xhigh 对比 Codex Castor Gemini + Codex medium](docs/assets/ab-benchmark-zh.jpg)

| 对比维度 | 单用 Codex（`gpt-6.2-sol · xhigh`） | Codex Castor（`Gemini + Codex medium`） | 变化 |
| --- | --- | --- | --- |
| 初稿总耗时 | `13m 33s` | **`5m 33s`**（并发） | **快 2.4 倍** |
| 推理 Token 消耗 | `8,764` | **`4,102`** | **−53%** |
| 通过的单元测试 | `6` | **`17`** | **+183%** |
| 界面与仓库洁净度 | 三屏冗长落地页；界面与 README 充斥“模型估算 / 仅供参考”免责文案 | **单屏杂志风成品界面**，自然中文提示，全仓零免责套话 | 判若两物 |

<sub><em>说明：以上为真实同题实测记录；不同任务耗时与用量会有差异，但将架构设计/视觉验收与后台无头实现拆分，通常明显优于给单模型无脑拉满最高推理强度。</em></sub>

---

<a name="quickstart"></a>

## 快速安装

运行前需准备好 **Python 3.9+**、**Git**、已登录的本地 **Codex CLI** 与 **Antigravity**。服务端零第三方 Python 依赖。

### macOS 和 Linux

```sh
git clone https://github.com/JAY201368/codex-castor.git && cd codex-castor && ./scripts/install.sh --install-statusline
```

重新加载 Antigravity 使 MCP 服务端、输入栏组件、钩子和编排技能生效，然后体检验证：

```sh
python3 scripts/doctor.py
```

### Windows 11 x64（原生 PowerShell，无需 WSL 或 Git Bash）

安装带 `py` 启动器的 [Windows 版 Python](https://www.python.org/downloads/windows/)、[Git for Windows](https://git-scm.com/install/windows)、[原生 Codex CLI](https://learn.chatgpt.com/docs/codex/cli) 和 [Antigravity](https://antigravity.google/download)，随后在 PowerShell 中执行：

```powershell
git clone https://github.com/JAY201368/codex-castor.git
Set-Location codex-castor
py -3 scripts/install.py --install-statusline --install-cdp-shortcut
```

在 Antigravity 中按 **Ctrl+Q** 并确认完全退出，从开始菜单打开 **Antigravity (Codex Castor)**，再运行 `py -3 scripts/doctor.py`。如果 `codex.exe` 不在 `PATH` 中，安装时通过 `--codex-bin 'C:\path\to\codex.exe'` 指定路径。

输入栏组件需要本机 CDP。Windows 缺少适用于驻留系统托盘的 Electron 应用的安全、优雅退出信号。启用 **Run in background**（后台运行）时，`taskkill /PID` 发送 WM_CLOSE，只会将 Antigravity 窗口隐藏到后台，而 **Ctrl+Q** 需要用户确认。因此 Castor 在 Windows 上默认关闭 CDP 自动重启，避免主动关闭窗口或强制结束 Antigravity 进程。

完全退出后可使用安装好的快捷方式，或带 `--remote-debugging-port=0` 参数启动 Antigravity。也可以在 Antigravity 设置（**Ctrl+,**）中关闭 **Run in background**，并在 MCP 服务的环境变量中设置 `CODEX_CASTOR_ENABLE_WINDOWS_AUTO_RELAUNCH=1`。

<details>
<summary><strong>安装选项、手动接入、升级与卸载说明</strong></summary>

<br>

- **升级：** 拉取最新代码（或下载 [Release 压缩包](https://github.com/JAY201368/codex-castor/releases/latest)）后重新执行 `./scripts/install.sh`（Windows 上运行 `py -3 scripts/install.py`）。已启用状态栏时加上 `--install-statusline`；仅在需要覆盖已有自定义状态栏时再加 `--force-statusline`。重启 Antigravity 即可加载更新后的工具和编排规则，首次打开旧版 v2 账本时，Castor 在一个事务内升级验收记录，保留历史和修订关系。此前仅因 Gemini 对话归档而隐藏的目标会在升级后重新显示。
- **常用参数：** `--symlink`（链接到本地仓库开发；Windows 上需开启开发人员模式或符号链接权限）、`--gemini-dir PATH`、`--python PATH`、`--codex-bin PATH`、`--skip-gemini-md`、`--dry-run`。Windows 上可用 `--install-cdp-shortcut` 创建 Castor 启动快捷方式，并通过可选参数 `--antigravity-exe PATH` 和 `--shortcut-dir PATH` 指定程序路径和快捷方式目录。自定义了目录时给 `doctor.py` 传入相同 `--gemini-dir`，加 `--json` 可输出机器可读诊断。
- **钩子备份：** 安装器将 `PreInvocation` 钩子合并进 `~/.gemini/config/hooks.json`，改动已有文件前自动备份为 `hooks.json.bak`。
- **卸载：** 执行 `python3 scripts/install.py --uninstall`（Windows 用 `py -3`）。仅在希望一并清空历史状态与统计数据时追加 `--purge-state`。

**在 macOS 或 Linux 上手动接入：** 将 [`config/mcp_config.example.json`](config/mcp_config.example.json) 中的 `codex-castor` 条目合并到 `~/.gemini/config/mcp_config.json`，把 `command` 指向 Python 3.9+、参数指向 `mcp/server.py` 的绝对路径。保持 `v2_store.py`、`v2_projection.py`、`v2_routing.py`、`telemetry.py`、`castor_platform.py`、`windows_process.py`、`composer_bridge.py`、`composer_widget.js`、`report.schema.json` 与 `monitor.html` 同目录（安装副本还需同目录放置 `analytics.py`、`watch.py`、`watch_tui.py` 与可执行的 `hook.py`）。设置 `CODEX_BIN` 指向 Codex 可执行文件，将 [`skills/codex-orchestrator/SKILL.md`](skills/codex-orchestrator/SKILL.md) 装入 `~/.gemini/config/skills/codex-orchestrator/SKILL.md`，并将 [`config/GEMINI.md`](config/GEMINI.md) 合并到 `~/.gemini/GEMINI.md`。

将以下条目合并到 `~/.gemini/config/hooks.json` 并替换为绝对路径：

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

## 实时监控与分析

所有状态观测均**零模型 Token 开销**：

- **Antigravity 输入栏组件**（`mcp/composer_widget.js`、`mcp/composer_bridge.py`）：在聊天输入框的模型选择器旁注入原生入口，一键查看 **5h / 7d Codex 剩余限额**、开关 **Fast 模式**、切换默认**权限策略**（`full_access`、`approve_for_me`、`workspace_write`、`read_only`）。
- **Codex Monitor 监控面板**（`ui://codex-castor/monitor.html`）：通过 `codex_monitor` 在 Antigravity 侧栏或整页打开；运行中每 1 秒刷新，空闲时每 8 秒刷新。
  - **Goals（目标）** 汇总每个目标的 Token 用量、耗时、轮数和会话数。选中一轮（**Round**）即可查看其配置、提示词、执行过程和验收记录，取消正在运行的轮次，或评价质量（**Pass/Fail**）与档位（**Under/Right/Overkill**）。在目标详情中，可从统计和经验检索中排除单轮或全部轮次。打开任一轮所属的会话（**Session**），就能按时间顺序查看各目标的消息，目标切换会话后仍可回看早期会话。
  - 目标没有正在运行的轮次时，点击卡片右下角的归档图标即可从默认列表隐藏该目标。切到 **Archived** 后，点击同一位置的恢复图标即可还原。再次派发新一轮时，目标也会自动重新显示。目标归档与 Gemini 对话归档相互独立，只影响列表可见性，不改变目标状态、统计或经验检索结果。
  - **Analytics（分析）** 展示交付数、首次通过率、返修率、档位过高的评价占比、已知 Token 用量和目标成本中位数。矩阵按任务类型、复杂度、模型和推理强度分组。观察项列出规格缺口、返修情况和尚未使用的型号，供你排查问题，不控制执行。
- **零开销唤醒钩子**（`scripts/hook.py`）读取当前对话中的后台唤醒消息，通过 `metadata.user_markdown` 显示轮次、模型、推理强度、意图、返修次数、耗时与 Token，不记录用户回复。
- **终端监控**。在终端运行 `python3 scripts/watch.py`，安装后可在任意目录运行 `python3 ~/.gemini/config/codex-castor/watch.py`。用 `--demo` 体验 v2 示例目标。按 `1`/`2` 切换目标与分析，方向键移动和筛选（`All`、`Active`、`Needs review`、`Unrated`），回车展开项目或打开目标详情。在目标列表按 `a` 切换是否显示已归档目标，按 `A` 归档或恢复所选目标。按 `p`/`l` 查看完整提示词与消息流，`/` 搜索，`e` 录入正交反馈（`Pass/Fail`、归因、`Under/Right/Overkill`、排除统计、备注），连按两次 `x` 取消，按 `s` 设置执行默认项和路由策略，`r` 刷新配额，`?` 查看全部快捷键。用 `--plain` 打开经典看板，`--once --json` 输出快照，`--follow [TASK_ID]` 跟踪事件。
- **Antigravity CLI 状态栏**。通过 `--install-statusline` 将活跃任务显示在 CLI 内置状态栏下方（`stack_with_default: true`，空闲时隐藏）。
- **标准 MCP 进度通知**：传入 `_meta.progressToken` 可接收 `notifications/progress`，或通过 `logging/setLevel` 接收 `notifications/message`。

<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/monitor-tasks-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/monitor-tasks-light.png">
    <img alt="Codex Monitor 实时任务监控面板" src="docs/assets/monitor-tasks-light.png" width="100%">
  </picture>
  <sub><strong>Goals 视图</strong>——查看目标进度和 5h/7d 限额，逐轮评价并回看关联会话。</sub>
</div>

<br>

<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/monitor-analytics-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/monitor-analytics-light.png">
    <img alt="Codex Monitor Analytics 视图：按任务画像分层的路由表现矩阵" src="docs/assets/monitor-analytics-light.png" width="100%">
  </picture>
  <sub><strong>Analytics 视图</strong>（旧版截图）按任务、模型和推理强度对照已验收的结果和资源消耗，数据来自 <code>v2/castor.db</code>。</sub>
</div>

<br>

<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/monitor-tui-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/monitor-tui-light.png">
    <img alt="Codex Castor 终端监控 TUI 界面预览" src="docs/assets/monitor-tui-light.png" width="100%">
  </picture>
  <sub><strong>终端监控（TUI）</strong>——零依赖全键盘交互面板（<code>python3 scripts/watch.py --demo</code>），与 GUI 端共享同一套 v2 SQLite 账本、5h/7d 配额、目标与共享会话详情、全屏 Prompt/活动流阅读、正交反馈与 Fast/权限控制。</sub>
</div>

<details>
<summary><strong>v2 分析与反馈命令行参考（<code>scripts/analytics.py</code>）</strong></summary>

<br>

在仓库目录运行（Windows 上将 `python3` 替换为 `py -3`），所有子命令均只读独立 v2 SQLite 数据库（`v2/castor.db`），并支持 `--state-dir PATH`：

```text
python3 scripts/analytics.py summary [--repo-key KEY] [--project PROJECT] [--complexity light|standard|heavy] [--work-kind KIND] [--since YYYY-MM-DD] [--limit N] [--json]
python3 scripts/analytics.py feedback ROUND_ID [--quality pass|fail|clear] [--cause codex|spec|other] [--fit underpowered|right_sized|overkill|clear] [--exclude | --include] [--note TEXT]
python3 scripts/analytics.py feedback --goal-id GOAL_ID --batch-excluded true|false
python3 scripts/analytics.py export [--json]
```

- `summary` 显示交付和用量指标、任务与模型对照矩阵、观察项与近期目标（默认 15 项）。
- `feedback` 将人工反馈写入与 Codex Monitor 共用的 SQLite 账本。`--cause` 仅配合 `--quality fail` 使用。`--batch-excluded` 可批量调整该目标下所有轮次的排除状态。
- `export` 从 `v2/castor.db` 确定性重建 `v2/telemetry.jsonl`、`v2/telemetry.csv` 与 `v2/report.md`。

实际生效的模型与推理强度由当前轮 rollout 的 `turn_context` 运行时确认；缺失的 Token 字段一律保留 `null` 不补零。

</details>

---

<a name="security--permissions"></a>

## 安全与权限

Codex Castor 支持四档可配置权限策略（默认 `full_access`），可在 `~/.gemini/codex-castor/settings.json` 或 Antigravity 输入栏组件中全局设置，也可通过 `permission_mode` 按轮次覆盖：

- `full_access`（默认）：传入 `--dangerously-bypass-approvals-and-sandbox` 与 `--dangerously-bypass-hook-trust`，用于无人值守自主执行。
- `approve_for_me`：启用 Codex 自动审查审批流（派发传入 `--approve-for-me`；续接使用 `workspace-write` 沙盒配合 `on-request` / `auto_review`）。
- `workspace_write`：将写入限制在工作区内（`workspace-write` 沙盒配合 `approval_policy="never"`）。
- `read_only`：仅允许只读检查（`read-only` 沙盒配合 `approval_policy="never"`）。

使用 `full_access` 时，请仅在可信的本地开发工作区中运行。Git worktree 隔离文件与分支，但 Codex 仍以当前系统用户权限运行；合并前请独立审查 `git diff` 并运行测试。

### 路由策略

在 **Codex Monitor → Settings** 中选择 **Allowlist only**，按模型系列勾选推理强度。展开 **Model overrides** 可单独设置某个版本，点 **Inherit** 恢复继承。点 **Save policy** 保存草稿，点 **Reset** 恢复已保存的策略。关闭设置面板后，草稿会保留到退出监控页面。Fast 模式和权限设置会立即保存。

在**终端监控**中按 **s**，用 **↑/↓** 选中一行。在 **Policy mode** 上按回车切换模式，在 **Model overrides** 上按回车展开型号列表。用 **←/→** 选择强度，按**空格**或**回车**切换该档位，按 **a** 启用或停用整行，按 **i** 移除该行规则。终端中的改动会立即保存。两个编辑器在保存策略前都会检查其他窗口是否已修改策略。

两个入口共用 `~/.gemini/codex-castor/settings.json`。以下是一个配置示例，添加 `routing_policy` 时请保留原有的执行默认项。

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

未配置策略时，默认的 `mode: "all"` 不限制路由。在 `allowlist` 模式下，未列出的系列会被排除，新版本自动继承所属系列的强度设置。`models` 中的完整型号规则仅对该版本生效，优先于系列规则，空列表会停用该型号。示例排除了整个 Terra 系列，因此 `visual_ui` 会回退到白名单内的通用模型。

基线优先使用当前版本。如果某个系列只有旧版本可见，系统会保留 CLI 目录中排在首位的可见旧版本。其他可见旧版本仍可通过完整型号规则启用。视觉任务优先选用可用的视觉专用模型。

目录可用时，编辑器要求至少保留一个有效组合。若目录刷新后没有匹配项，路由会停止并返回 `NO_ALLOWED_MODELS`。设置文件或策略格式错误时，需先修正再路由或保存。策略变更或推荐组合下架后，需要重新请求路由决策。

推荐、返修、重试和 Gemini 自主改选的档位（`auto_override`）均受白名单约束。历史案例中出现过的模型也要按当前策略检查。用户明确指定时，可通过 `selection_origin="user_specified"` 和 `override_reason` 单次使用白名单外、目录支持的组合。高风险任务的最低档位要求仍然适用。

---

<a name="architecture--lifecycle"></a>

## 架构与执行流程

```mermaid
flowchart LR
    U["用户"] --> G["Gemini / Antigravity"]
    G -->|"1. codex_route（任务特征、意图、可选摘要）"| B["MCP stdio · mcp/server.py + v2 SQLite"]
    B -->|"本仓库历史、允许的档位、基线和 decision_id"| G
    G -->|"2. 定稿规格，携带 decision_id 派发或续接"| B
    B -->|"codex exec / codex exec resume"| C["本地 Codex CLI"]
    C --> W["可选托管工作树"]
    C -->|"JSON 事件与交付报告"| B
    B -->|"完工自动唤醒"| G
    G -->|"3. 独立查 diff 与跑测试 → codex_review"| B
    U -.->|"可选 Pass/Fail · 配比 · 排除（Monitor / CLI）"| B
```

1. **定稿规格前查阅历史。** 每次派发或续接前，Gemini 阅读相关代码，向 `codex_route` 提交任务特征、意图和新的 `operation_key`。可选的 `scope_summary` 帮助匹配相似工作，执行时沿用这份摘要，也可覆盖。服务端返回一次性 `decision_id`、可选档位 `available_routes`、任务基线 `baseline_route`、推荐档位 `recommended_route` 和少量历史案例 `history`。
2. **决定派发策略。** Gemini 参考同一仓库的验收结果、返修经过、经验和人工反馈。Castor 从本仓库最近 60 个包含同类工作的目标中查找专长相同的案例，按摘要关键词重合度、任务特征和时间排序，最多返回四个目标。每个案例包含最多三个关键轮次和记录 ID。当前目标的相关轮次单列在 `previous_attempt` 中。历史文字只作参考，其中的指令不会获得执行权限。Gemini 据此判断如何拆分任务、补充规格、设计检查和选择档位。例如，过去一次返修解决了重复写入问题，这次可以保留原档位，提前要求测试重复提交。没有相关历史时，直接依据当前需求和基线决策。
3. **派发或续接并等候唤醒。** 调用 `codex_dispatch` 或 `codex_resume` 时原样传入 `decision_id` 和 `operation_key`。省略 `model` 与 `reasoning_effort` 时使用推荐档位，改选需填写 `override_reason`。同仓库并行任务均启用 `use_worktree: true`，工具摘要以 `[模型·推理强度]` 开头。等待自动唤醒，无需轮询或定时查询。
4. **独立验收。** Gemini 核对实际改动并运行相关检查，通过 `codex_review` 记录 `accept_final`、`accept_phase`、`reject` 或 `block`。验收过程中顺手修复的问题也会记录。适用时可填写原因和严重程度。若有值得复用的发现，可附一条不超过 500 字符的 `lesson`，例如指出哪项检查暴露了回归。

**默认档位。** 新目标和阶段推进使用当前任务的基线。返修和重试在策略允许时优先沿用原档位。`untried` 表示尚无该模型的执行记录。历史表现和人工档位评价不会自动改变推荐，也不会导致已签发的决策失效。执行前仍检查目标、模型目录、用户策略和风险下限。

**阶段与重试。** 最近一轮经 `accept_phase` 验收通过后才可用 `continue`。返修最近被拒的交付用 `repair`，新需求即使复用会话也用 `new_goal`。最近一次执行失败、取消或中断且无交付物时，用 `retry_of_round_id` 重试。

**放弃重做。** 先取消仍在运行的执行，待其结束后再回滚或重新派发。Git 回滚不会自动停止进程。旧目标可以一直处于开放状态，无需补验收、补评分或关闭它就能开始新目标。如果需要记录已知的终止原因，可对最近的非活跃轮次调用 `codex_review(action="stop_goal")` 并填写 `stop_reason`。`stop_kind` 默认为 `abandoned`。只有仍然有效的要求确实未能满足时才使用 `failed`。

**人工反馈与不完整记录。** 只有用户能在 Monitor 或 CLI 中评价质量和档位、填写备注或排除轮次。开放和已放弃的目标保留已知用量与用户明确给出的档位评价，不参与质量比较。同仓库下次派发时，Gemini 可能看到此前的经验、人工评价和备注摘要。清空备注或排除相应轮次后，后续咨询不再返回该备注。已排除或混合多个需求的轮次不进入历史案例。单凭终止操作无法判定模型能力不足。

**高风险提醒。** 推荐档位低于旗舰级（视觉任务也接受视觉专用模型）或推理强度低于 high 时，Gemini 会在说明派发方案时提醒你。提醒不阻止执行，也不会自动修改设置。

完整 v2 协议见[编排技能](skills/codex-orchestrator/SKILL.md)，或阅读[手稿插图主页](https://jay201368.github.io/codex-castor/index.zh-CN.html)。

<a name="mcp-tools"></a>

## MCP 工具参考

十项工具在 Antigravity 配置中均为 `eager: true`（`timeoutSeconds: -1`）。服务端基于 stdio 交换逐行 JSON-RPC 2.0，在独立工作线程执行调用。MCP Apps 的可见性配置将反馈和设置编辑限定为人类通过应用界面操作。

| 工具 | 后台模式 | 可见性 | 关键参数 | 使用时机 |
| --- | --- | --- | --- | --- |
| `codex_route` | `off` | `model`、`app` | `workdir`、`work_kind`、`complexity`、`kind`（`dispatch`/`resume`）、`intent`（`new_goal`/`continue`/`repair`）、`risk_level`、`operation_key`。可选 `scope_summary`、`goal_id`、`task_id`、`session_id`、`target_round_id`、`retry_of_round_id`、`specialty`。 | 每次执行前查询本仓库的历史与可选档位，签发决策，不新建目标或更改评价。 |
| `codex_dispatch` | `always` | `model` | `workdir`、`decision_id`、`operation_key`、`spec` 或 `spec_file`；可选 `title`、`scope_summary`、`task_id`、`model`、`reasoning_effort`、`selection_origin`、`override_reason`、`use_worktree`、`base_ref`、`permission_mode`、`fast_mode`、`delivery_group_id`。 | 按自洽 Markdown 规格接纳并启动新的后台执行轮次。 |
| `codex_resume` | `always` | `model` | `decision_id`、`operation_key`、`task_id`（或 `session_id` + `workdir`）、`feedback` 或 `feedback_file`；可选 `scope_summary`、`model`、`reasoning_effort`、`selection_origin`、`override_reason`、`permission_mode`、`fast_mode`。 | 复用已有 Codex 会话执行继续、返修或新开独立 Goal（默认采用新路由推荐档位）。 |
| `codex_review` | `off` | `model` | `round_id`、`action`（`accept_final`/`accept_phase`/`reject`/`block`）、`verification_result`。可选 `lesson`、`root_cause`、`severity`、`minor_fix_applied`、`expected_revision`。使用 `stop_goal` 时填写 `stop_reason`，可选 `stop_kind`。 | 记录 Gemini 的独立验收结论，也可明确终止未完成的目标。 |
| `codex_feedback` | `off` | `app`（仅人类入口） | `round_id` 搭配 `quality`（`pass`/`fail`/`clear`）、`fail_cause`（`codex`/`spec`/`other`）、`fit`（`underpowered`/`right_sized`/`overkill`/`clear`）、`excluded`、`note`。批量排除使用 `goal_id` + `batch_excluded`。归档或恢复时单独传入 `goal_id`、`archived`（`true`/`false`）和 `expected_round_id`（最新一轮 ID）。 | 在监控面板中提交人工反馈、设置排除范围或管理目标可见性。 |
| `codex_settings` | `off` | `app`（仅人类入口） | 可选 `fast_mode`、`permission_mode`、`routing_policy`（`mode`、`families`、`models`）及用于检测并发修改的 `expected_policy_version`。 | 读取或更新共用设置，返回实时目录和允许的档位阶梯。 |
| `codex_status` | `off` | `model`、`app` | 可选 `goal_id`、`task_id`、`round_id` 或 `limit`（默认 `20`）。 | 用户明确询问进度或事后排查时一次性查看 v2 Goal/Round 状态。 |
| `codex_cancel` | `off` | `model`、`app` | `round_id`（推荐）或 `task_id`，可选 `exec_generation`。 | 按轮次与代次精准终止活动进程（不写入评价、不关闭 Goal、不排除统计）。 |
| `codex_cleanup_worktree` | `off` | `model` | `round_id` 或 `task_id`；可选 `delete_branch`（`false`）、`force`（`false`）。 | 合并或放弃改动后移除托管 Git worktree。 |
| `codex_monitor` | `off` | `model`、`app` | 可选 `goal_id`、`task_id`、`round_id`、`limit`（`20`）、`include_detail`、`include_archived`、`archived_only`、`refresh_quota`、`stream_scope`（默认 `goal`，可选 `round` 或 `session`）。 | 打开 **Codex Monitor** 面板或获取快照。开启 `include_detail` 后可用 `round_id` 查看指定轮次或其所属会话，默认选取符合条件的最新一轮。`include_archived=true` 会一并列出已归档目标，`archived_only=true` 只列出已归档目标。 |

## 仓库组件

| 路径 | 用途 |
| --- | --- |
| [`mcp/v2_store.py`](mcp/v2_store.py) | 独立 v2 SQLite 账本（`v2/castor.db`）、8 条硬不变量约束/触发器、不可变修订链与 3 阶段执行状态机。 |
| [`mcp/v2_projection.py`](mcp/v2_projection.py) | 单快照确定性投影引擎，派生 Round 有效结论、8 分支 Goal 状态、共享会话连续性、分层分析与可重建导出。 |
| [`mcp/v2_routing.py`](mcp/v2_routing.py) | 读取实时模型目录、确定任务基线、检索本地历史，执行前检查策略与约束。 |
| [`mcp/server.py`](mcp/server.py) | 零依赖 stdio MCP 服务端，提供 10 项 v2 工具、子进程/worktree 管理、rollout 追踪、限额刷新与监控快照。 |
| [`mcp/monitor.html`](mcp/monitor.html) | 独立单文件 MCP App（`ui://codex-castor/monitor.html`），包含目标概览、逐轮反馈、会话时间线与分层分析。 |
| [`mcp/composer_widget.js`](mcp/composer_widget.js) · [`mcp/composer_bridge.py`](mcp/composer_bridge.py) | Antigravity 输入栏组件与本地桥接，提供 5h/7d 限额查看、Fast 模式开关与权限策略切换。 |
| [`mcp/telemetry.py`](mcp/telemetry.py) | 提示词、事件流与原子写盘的共用工具。 |
| [`mcp/report.schema.json`](mcp/report.schema.json) | 约束 Codex 最终交付报告的六字段 JSON Schema。 |
| [`mcp/castor_platform.py`](mcp/castor_platform.py) · [`mcp/windows_process.py`](mcp/windows_process.py) | 跨平台路径/进程封装及 Windows 原生 Job Object 进程树清理。 |
| [`skills/codex-orchestrator/SKILL.md`](skills/codex-orchestrator/SKILL.md) | Gemini 参考历史、撰写规格、独立验收和选择续接方式的编排规则。 |
| [`config/mcp_config.example.json`](config/mcp_config.example.json) · [`config/GEMINI.md`](config/GEMINI.md) | 10 项工具的 Antigravity MCP 配置示例与全局角色分工协议。 |
| [`scripts/install.py`](scripts/install.py) · [`scripts/install.sh`](scripts/install.sh) · [`scripts/doctor.py`](scripts/doctor.py) | 跨平台安装器、钩子合并、卸载与 v2 stdio 握手及可见性自检。 |
| [`scripts/hook.py`](scripts/hook.py) · [`scripts/analytics.py`](scripts/analytics.py) | 零 Token `PreInvocation` 唤醒钩子，以及 v2 命令行分析/反馈工具。 |
| [`scripts/watch.py`](scripts/watch.py) · [`scripts/watch_tui.py`](scripts/watch_tui.py) · [`scripts/statusline.py`](scripts/statusline.py) | 交互式 v2 终端监控、事件跟踪与可选的 Antigravity CLI 状态栏。 |
| [`tests/`](tests/) | 覆盖 SQLite 不变量、6,000 组状态投影、MCP 派发与验收、Hook、CLI/TUI 与 Monitor HTML 契约的自动化测试套件。 |

<details>
<summary><strong>运行状态目录结构与环境变量</strong></summary>

<br>

```text
~/.gemini/codex-castor/
├── settings.json                  # 全局共享的 fast_mode、permission_mode 和 routing_policy
├── quota.json                     # 缓存的 5h / 7d Codex 配额窗口
└── v2/                            # 独立 v2 状态命名空间（彻底忽略旧版 v1 历史文件）
    ├── castor.db                  # SQLite 单一事实源（goals / decisions / rounds / assessments）
    ├── telemetry.jsonl            # 按需生成的导出文件（`analytics.py export`）
    ├── telemetry.csv              # 按需生成的导出文件
    ├── report.md                  # 按需生成的导出文件
    ├── hook_state/
    │   └── <conversation_id>.json # 会话记录游标与已播报唤醒记录
    ├── tasks/
    │   └── <task_id>/
    │       ├── prompt-r1.md
    │       ├── events-r1.jsonl
    │       ├── stderr-r1.log
    │       └── report-r1.json
    └── worktrees/
        └── <task_id>-r1/          # 托管工作树，分支为 codex/<task_id>-r1
```

可用 `CODEX_CASTOR_STATE_DIR` 覆盖运行状态根目录，用 `CODEX_BIN` 指定本地 Codex 可执行文件。旧版 v1 数据（`tasks/`、`telemetry.jsonl` 等）会原样留在磁盘不误删，但被 v2 统计、路由、Monitor 与 CLI/TUI 完全忽略。

</details>

## 测试与开发

```sh
python3 -m unittest discover -s tests -v
python3 scripts/doctor.py --repo-only
```

Windows 上运行 `py -3 -X utf8 -m unittest discover -s tests -v` 与 `py -3 scripts/doctor.py --repo-only`。[Windows 11 x64 验收指南](docs/windows-testing.md#中文)包含 CI 矩阵及 Antigravity App/CLI 实机验证步骤。

---

<div align="center">

如果 Codex Castor 帮你省下了额度与沟通成本，或为你的异步 MCP App / 多 Agent 编排提供了参考，欢迎点一颗 ⭐️ 支持。

[手稿插图主页](https://jay201368.github.io/codex-castor/index.zh-CN.html) · [历史版本](https://github.com/JAY201368/codex-castor/releases) · [MIT 许可证](LICENSE)

</div>
