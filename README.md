# Herdr Ghostty Agent Title

将当前 Herdr workspace 中各个 coding agent 的状态与名称显示在 Ghostty tab 标题中。

```text
🔴 backend/api | 🟡 tests/unit | 🔵 docs/writer
```

## Introduction

Herdr Ghostty Agent Title 是一个 Herdr workflow plugin。它读取当前 focused workspace 的 agent 状态，并持续同步到 Ghostty tab 标题。

状态映射：

- `blocked` → 🔴
- `working` → 🟡
- `done` → 🔵
- `idle` → 🟢

名称依次取自 pane title、Codex thread title、label/agent name、Git repository/branch，最后回退到 cwd 或 pane ID。

## Compact mode

设置环境变量后，标题改为统计整个 Herdr server 的 agent 状态：

```text
hostname 🔴 2 🔵 1 🟡 5 🟢 12
```

在启动 Herdr server 前设置：

```fish
set -gx HERDR_GHOSTTY_TITLE_COMPACT 1
```

仅精确值 `1` 启用 compact；未设置、`0` 或其他值保持默认 detailed 模式。修改变量后需要重启对应的 Herdr server，`plugin restart` 和 `server reload-config` 不会把当前 shell 后来设置的变量注入已运行的 server。

使用 `herdr --remote` 时，在远程 Herdr server 所在 host 设置变量。compact 隐藏零计数和 `unknown`，并使用以下顺序：`blocked`、`done`、`working`、`idle`。

## Dependencies

- [Ghostty](https://ghostty.org/)
- [Herdr](https://herdr.dev/) `>= 0.8.0`
- Python `>= 3.9`
- macOS 或 Linux

插件仅使用 Python 标准库，无需安装额外 Python package。

## Install

通过 Herdr 从 GitHub 安装：

```fish
herdr plugin install GladioFeng/herdr-ghostty-title-bridge
herdr plugin action invoke start --plugin ghostty-agent-title
```

首次安装后需要手动执行一次 `start`。后续 Herdr server restore 会通过 plugin startup hook 自动启动 watcher。

本地开发时可以使用 `plugin link`：

```fish
git clone https://github.com/GladioFeng/herdr-ghostty-title-bridge.git ~/code/herdr-ghostty-title-bridge
herdr plugin link ~/code/herdr-ghostty-title-bridge
herdr plugin action invoke start --plugin ghostty-agent-title
```

## Usage

```fish
# 查看 watcher 状态
herdr plugin action invoke status --plugin ghostty-agent-title

# 立即刷新标题
herdr plugin action invoke refresh --plugin ghostty-agent-title

# 重启 watcher
herdr plugin action invoke restart --plugin ghostty-agent-title

# 停止 watcher
herdr plugin action invoke stop --plugin ghostty-agent-title

# 查看 plugin action 日志
herdr plugin log list --plugin ghostty-agent-title --limit 10
```

使用 `herdr --remote` 时，需要在远程 host 上安装并启动插件。

## Tech Stack & How It Works

- `herdr-plugin.toml`：声明 startup hook、event hooks 和 actions。
- `bin/herdr-ghostty-agent-title`：使用 Python 标准库实现 watcher、socket 通信和标题渲染。
- Herdr Unix socket：提供 event subscription、`session.snapshot` 和 `client.window_title.set` API。

运行流程：

```text
Herdr events → session.snapshot → render agent states → client.window_title.set → Ghostty
```

每个 Herdr socket 只运行一个 watcher。事件会经过 debounce 后触发刷新，并由定时 reconcile 覆盖 client detach/reattach 场景。默认 detailed 模式读取 `session.snapshot`；compact 模式只读取 `agent.list` 并统计状态。

Watcher lifecycle、debounce 和 reconcile 设计参考了 [wjarka/herdr-ghostty-tab-title](https://github.com/wjarka/herdr-ghostty-tab-title)。

## License

[MIT](LICENSE) © 2026 GladioFeng
