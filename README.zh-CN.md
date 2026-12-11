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
| 并发任务在同一工作区互相覆盖 | **托管 Git Worktree 隔离。** 每个并发任务独立运行在 `codex/<task_id>` 分支，验收无误后再合并清理。 |
| 返工修改要重读整个仓库 | **原会话带记忆返修（`codex_resume`）。** 审查意见直接打回原 Codex 会话，免去重读上下文，并自动沿用上一轮模型与推理强度。 |
| 不知道该选什么档位，只能硬拉 `xhigh` | **本地实证路由飞轮。** 沉淀耗时、Token、返工率、1–5 分评分与首条用户回复（`PreInvocation` 钩子），用真实数据指导选档。 |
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
py -3 scripts/install.py --install-statusline
```

重启 Antigravity 后运行 `py -3 scripts/doctor.py`。如果 `codex.exe` 不在 `PATH` 中，安装时通过 `--codex-bin 'C:\path\to\codex.exe'` 指定路径。

<details>
<summary><strong>安装选项、手动接入、升级与卸载说明</strong></summary>

<br>

- **升级：** 拉取最新代码（或下载 [Release 压缩包](https://github.com/JAY201368/codex-castor/releases/latest)）后重新执行 `./scripts/install.sh`（Windows 上运行 `py -3 scripts/install.py`）。已启用状态栏时加上 `--install-statusline`；仅在需要覆盖已有自定义状态栏时再加 `--force-statusline`。
- **常用参数：** `--symlink`（链接到本地仓库开发；Windows 上需开启开发人员模式或符号链接权限）、`--gemini-dir PATH`、`--python PATH`、`--codex-bin PATH`、`--skip-gemini-md`、`--dry-run`。自定义了目录时给 `doctor.py` 传入相同 `--gemini-dir`，加 `--json` 可输出机器可读诊断。
- **钩子备份：** 安装器将 `PreInvocation` 钩子合并进 `~/.gemini/config/hooks.json`，改动已有文件前自动备份为 `hooks.json.bak`。
- **卸载：** 执行 `python3 scripts/install.py --uninstall`（Windows 用 `py -3`）。仅在希望一并清空历史状态与统计数据时追加 `--purge-state`。

**在 macOS 或 Linux 上手动接入：** 将 [`config/mcp_config.example.json`](config/mcp_config.example.json) 中的 `codex-castor` 条目合并到 `~/.gemini/config/mcp_config.json`，把 `command` 指向 Python 3.9+、参数指向 `mcp/server.py` 的绝对路径。保持 `telemetry.py`、`castor_platform.py`、`windows_process.py`、`composer_bridge.py`、`composer_widget.js`、`report.schema.json` 与 `monitor.html` 同目录（安装副本还需同目录放置 `analytics.py` 与可执行的 `hook.py`）。设置 `CODEX_BIN` 指向 Codex 可执行文件，将 [`skills/codex-orchestrator/SKILL.md`](skills/codex-orchestrator/SKILL.md) 装入 `~/.gemini/config/skills/codex-orchestrator/SKILL.md`，并将 [`config/GEMINI.md`](config/GEMINI.md) 合并到 `~/.gemini/GEMINI.md`。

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
  - **Tasks（任务）** 区分运行中任务与可折叠的 **By Project（按项目）** 历史，带分类计数筛选（`All`、`Active`、`Rated`、`Unrated`）、模型/推理强度/Fast 标签、失败原因摘要、二次确认取消按钮、全屏 **原始 Prompt** 与分类 **活动流** 阅读视图（多轮返工支持逐轮切换），以及内嵌 1–5 星评分和备注。
  - **Analytics（分析）** 呈现总体关键指标与 **Model × Reasoning Effort** 表现矩阵（自动剔除失败任务），方便依据真实数据调整选档。
- **零开销唤醒钩子**（`scripts/hook.py`）：Antigravity `PreInvocation` 钩子在唤醒时直接把本轮模型、推理强度、耗时和 Token 总量通过 `metadata.user_markdown` 渲染在会话中，并静默记录该轮首条用户回复原文。
- **终端监控**。在终端运行 `python3 scripts/watch.py`，安装后可在任意目录运行 `python3 ~/.gemini/config/codex-castor/watch.py`。用 `--demo` 体验示例会话。按 `1`/`2` 切换任务与分析，方向键移动和筛选，回车展开项目或打开会话。按 `p`/`l` 查看完整提示词与消息流，`/` 搜索，`e` 评价，连按两次 `x` 取消任务，`s` 设置 Fast 模式与权限，`r` 刷新配额，`?` 查看全部快捷键。用 `--plain` 打开经典看板，`--once --json` 输出快照，`--follow [TASK_ID]` 跟踪事件。
- **Antigravity CLI 状态栏**。通过 `--install-statusline` 将活跃任务显示在 CLI 内置状态栏下方（`stack_with_default: true`，空闲时隐藏）。
- **标准 MCP 进度通知**：传入 `_meta.progressToken` 可接收 `notifications/progress`，或通过 `logging/setLevel` 接收 `notifications/message`。

<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/monitor-tasks-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/monitor-tasks-light.png">
    <img alt="Codex Monitor 实时任务监控面板" src="docs/assets/monitor-tasks-light.png" width="100%">
  </picture>
  <sub><strong>Tasks 视图</strong>——实时查看任务进度、5h/7d Codex 限额、模型与推理等级标签、分类活动流，并支持内嵌 1–5 星评分。</sub>
</div>

<br>

<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/monitor-analytics-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/monitor-analytics-light.png">
    <img alt="Codex Monitor Analytics 视图：模型与推理强度表现矩阵" src="docs/assets/monitor-analytics-light.png" width="100%">
  </picture>
  <sub><strong>Analytics 视图</strong>——模型 × 推理强度实证表现矩阵，自动同步本地 <code>telemetry.jsonl</code>、<code>telemetry.csv</code> 与 <code>report.md</code>。</sub>
</div>

<br>

<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/monitor-tui-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/monitor-tui-light.png">
    <img alt="Codex Castor 终端监控 TUI 界面预览" src="docs/assets/monitor-tui-light.png" width="100%">
  </picture>
  <sub><strong>终端监控（TUI）</strong>——零依赖全键盘交互面板（<code>python3 scripts/watch.py --demo</code>），与 GUI 端共享同一套任务分层、5h/7d 配额、会话详情、全屏 Prompt/活动流阅读、评分与 Fast/权限控制。</sub>
</div>

<details>
<summary><strong>运行指标与分析命令行参考（<code>scripts/analytics.py</code>）</strong></summary>

<br>

在仓库目录运行（Windows 上将 `python3` 替换为 `py -3`），每个子命令均支持 `--state-dir PATH`：

```text
python3 scripts/analytics.py summary [--model MODEL] [--effort EFFORT] [--project PROJECT] [--since YYYY-MM-DD] [--limit N] [--json]
python3 scripts/analytics.py backfill [--json]
python3 scripts/analytics.py feedback TASK_ID [--rating 1-5] [--verdict VERDICT] [--tags TAG1,TAG2] [--notes TEXT] [--user-prompt TEXT] [--round N]
python3 scripts/analytics.py export [--md PATH] [--csv PATH]
```

- `summary` 显示总体关键指标、模型 × 推理强度表现矩阵及近期任务（默认 15 项；`--since` 按创建日期包含式筛选）。
- `backfill` 从已保存的任务产物重建账本与导出文件，并保留已有反馈。
- `feedback` 与 `codex_feedback` 更新同一份记录（默认作用于当前轮）。
- `export` 重新生成状态目录中的 `report.md` 和 `telemetry.csv`，或写入指定路径。

服务端按优先级解析**实际使用的模型和推理强度**：当前轮 rollout 的 `turn_context` → `codex_dispatch`/`codex_resume` 显式传参 → 上一轮记录 → 项目 `.codex/config.toml` → 用户 `~/.codex/config.toml`（或 `$CODEX_HOME/config.toml`）。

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

---

<a name="architecture--lifecycle"></a>

## 架构与执行流程

```mermaid
flowchart LR
    U["用户"] --> G["Gemini / Antigravity"]
    G -->|"规格或审查反馈"| B["MCP stdio · mcp/server.py"]
    B -->|"codex exec / codex exec resume"| C["本地 Codex CLI"]
    C --> W["可选托管工作树 · codex/task-a、codex/task-b"]
    C -->|"JSON 事件与交付报告"| B
    B -->|"工具返回，由 Antigravity 唤醒 Gemini"| G
    G -->|"独立审查差异并运行测试"| W
```

1. **撰写自洽规格。** Gemini 先读仓库，再写清目标、上下文与关键文件、详细要求、约束与非目标、验证命令和验收标准。
2. **动态选档、派发并休眠。** 会话首次派发前读取 `~/.codex/models_cache.json`（不可用时回退 `~/.codex/config.toml`）并结合历史反馈选择 `model` 和 `reasoning_effort`，`toolSummary` 以 `[<model>·<effort>]` 开头，多任务并发开启 `use_worktree: true`，随后**干净结束当前轮次**——零轮询、零 `sleep`、零定时查询。
3. **独立验收与原会话返修。** 收到自动唤醒后，Gemini 拿到包含六字段[结构化交付报告](mcp/report.schema.json)（`status`、`summary`、`files_changed`、`commands_run`、`tests_summary`、`open_issues`）、`git.diff_stat`、`git.status_short` 与遥测的精简返回，独立核对 `git diff` 并运行测试；需返工则通过 `codex_resume` 精准打回原会话，通过则合并并清理工作树。
4. **沉淀反馈闭环。** `PreInvocation` 钩子自动展示本轮指标并记录首条用户回复，Codex Monitor 的评分与备注持续反哺后续路由。

完整流程见[编排技能](skills/codex-orchestrator/SKILL.md)，或阅读[手稿插图主页](https://jay201368.github.io/codex-castor/index.zh-CN.html)。

<a name="mcp-tools"></a>

## MCP 工具参考

七项工具在 Antigravity 配置中均为 `eager: true`（`timeoutSeconds: -1`）。服务端基于 stdio 交换逐行 JSON-RPC 2.0，每次工具调用在独立工作线程中执行。

| 工具 | 后台模式 | 关键参数 | 使用时机 |
| --- | --- | --- | --- |
| `codex_dispatch` | `always` | 绝对路径 `workdir`，`spec` 或 `spec_file`。可选 `title`、`task_id`、`use_worktree`（`false`）、`base_ref`（`HEAD`）、`model`、`reasoning_effort`、`permission_mode`、`fast_mode`、`extra_writable_dirs`。 | 按自洽 Markdown 规格启动新实现任务。 |
| `codex_resume` | `always` | `task_id`（或 `session_id` + `workdir`），`feedback` 或 `feedback_file`。可选 `model`、`reasoning_effort`、`permission_mode`、`fast_mode`（省略模型/强度时自动沿用上一轮）。 | 将具体审查意见交回已有 Codex 会话带记忆返修。 |
| `codex_feedback` | `off` | `task_id`。可选 `rating`（`1–5`）、`verdict`（`accepted`、`rework`、`partial`、`rejected`、`abandoned`）、`tags`、`notes`、`user_first_prompt`、`round`。 | 记录或更新任务评分、结论或首条用户回复原文。 |
| `codex_status` | `off` | `task_id` 或 `limit`（默认 `20`）。 | 用户明确询问进度或事后排查时一次性查看。 |
| `codex_cancel` | `off` | `task_id`。 | 终止 Codex 及所有后代进程（Windows 使用 Job Object；macOS/Linux 使用 `SIGTERM` → `SIGKILL`）。 |
| `codex_cleanup_worktree` | `off` | `task_id`。可选 `delete_branch`（`false`）、`force`（`false`）。 | 合并或放弃改动后移除托管 Git worktree。 |
| `codex_monitor` | `off` | 可选 `task_id`、`limit`（`20`）、`include_detail`（`false`）、`refresh_quota`（`false`）。 | 打开 **Codex Monitor** 面板或获取结构化快照、限额、分析及分轮详情。 |

## 仓库组件

| 路径 | 用途 |
| --- | --- |
| [`mcp/server.py`](mcp/server.py) | 零依赖 stdio MCP 服务端，管理子进程、worktree、模型/强度追踪、限额刷新、失败摘要及监控快照。 |
| [`mcp/monitor.html`](mcp/monitor.html) | 独立单文件 MCP App（`ui://codex-castor/monitor.html`），包含任务与分析视图、分轮详情与内嵌反馈。 |
| [`mcp/composer_widget.js`](mcp/composer_widget.js) · [`mcp/composer_bridge.py`](mcp/composer_bridge.py) | Antigravity 输入栏组件与本地桥接，提供 5h/7d 限额查看、Fast 模式开关与权限策略切换。 |
| [`mcp/telemetry.py`](mcp/telemetry.py) | 加锁的指标与反馈账本，同步导出 JSONL/CSV/Markdown，支持历史回填与汇总分析。 |
| [`mcp/report.schema.json`](mcp/report.schema.json) | 约束 Codex 最终交付报告的六字段 JSON Schema。 |
| [`mcp/castor_platform.py`](mcp/castor_platform.py) · [`mcp/windows_process.py`](mcp/windows_process.py) | 跨平台路径/进程封装及 Windows 原生 Job Object 进程树清理。 |
| [`skills/codex-orchestrator/SKILL.md`](skills/codex-orchestrator/SKILL.md) | Gemini 撰写规格、动态选档、独立验收与指标汇报的完整技能流程。 |
| [`config/mcp_config.example.json`](config/mcp_config.example.json) · [`config/GEMINI.md`](config/GEMINI.md) | Antigravity MCP 后台接入示例（`background: "always"`）与全局角色分工协议。 |
| [`scripts/install.py`](scripts/install.py) · [`scripts/install.sh`](scripts/install.sh) · [`scripts/doctor.py`](scripts/doctor.py) | 跨平台安装器、钩子合并、卸载与 MCP stdio 握手自检。 |
| [`scripts/hook.py`](scripts/hook.py) · [`scripts/analytics.py`](scripts/analytics.py) | 零 Token `PreInvocation` 唤醒与首条回复记录钩子，以及命令行分析工具。 |
| [`scripts/watch.py`](scripts/watch.py) · [`scripts/watch_tui.py`](scripts/watch_tui.py) · [`scripts/statusline.py`](scripts/statusline.py) | 交互式终端监控、事件跟踪与可选的 Antigravity CLI 状态栏。 |
| [`tests/`](tests/) | 覆盖 macOS、Linux 与 Windows CI 的 Python `unittest` 与 Node.js UI 测试套件。 |

<details>
<summary><strong>运行状态目录结构与环境变量</strong></summary>

<br>

```text
~/.gemini/codex-castor/
├── settings.json                # 默认 fast_mode 与 permission_mode
├── telemetry.jsonl
├── telemetry.csv
├── report.md
├── hook_state/
│   └── <conversation_id>.json   # 会话记录游标与待记录轮次
├── tasks/
│   └── <task_id>/
│       ├── spec.md
│       ├── meta.json
│       ├── events-r1.jsonl
│       ├── stderr-r1.log
│       ├── report-r1.json
│       ├── feedback-r2.md
│       ├── events-r2.jsonl
│       ├── stderr-r2.log
│       └── report-r2.json
└── worktrees/
    └── <task_id>/               # 托管工作树，分支为 codex/<task_id>
```

可用 `CODEX_CASTOR_STATE_DIR` 覆盖运行状态根目录，用 `CODEX_BIN` 指定本地 Codex 可执行文件。外层进程状态与 `report.status` 独立记录，验收或返工前应一并检查。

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
