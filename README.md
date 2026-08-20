# Herdr Ghostty Agent Title

把当前 focused Herdr workspace 中每个 agent 的状态和名称显示在 Ghostty tab 标题中。

```text
🔴 backend/api | 🟡 tests/unit | 🔵 docs/writer
```

状态映射：`blocked=🔴`、`working=🟡`、`done=🔵`、`idle=🟢`。名称优先使用 pane title 、 Codex thread title 、 label/agent name 、 Git repo/branch ，最后退回 cwd 或 pane id 。

## 为什么是单 watcher

旧版集成会为每个 managed pane 启动一个 Python 进程，但每个进程又聚合同一 workspace 的全部 panes ；`P` 个 panes 会产生 `P` 个进程、 reader threads 和重复订阅，最坏渲染工作接近 `O(P²)`。

本插件按 Herdr socket 加锁：每个 server/session 固定为一个 Python watcher 、一条 event subscription 。事件只作为刷新信号， 50 ms quiet / 250 ms hard debounce 后重读一次 authoritative `session.snapshot`；每 10 秒强制重推一次非空标题，覆盖 client detach/reattach 。

该运行模型复用了 [`wjarka/herdr-ghostty-tab-title`](https://github.com/wjarka/herdr-ghostty-tab-title) 的 single-watcher 、 debounce 、 reconcile 与 lifecycle 设计；标题 renderer 和 socket 安全校验来自本项目原有实现。

## 安装

要求 Herdr `>= 0.8.0`、 Python `>= 3.9`，仅使用 Python 标准库。

```fish
git clone https://github.com/GladioFeng/herdr-ghostty-title-bridge.git ~/code/herdr-ghostty-title-bridge
herdr plugin link ~/code/herdr-ghostty-title-bridge
herdr plugin action invoke ghostty-agent-title start
```

`plugin link` 不会触发 startup hook ，因此第一次链接后需手动执行一次 `start`。之后 Herdr server restore 会通过 `[[startup]]` 启动 watcher ；低频 create hooks 会执行廉价的 `ensure` 自愈。

## 使用

```fish
herdr plugin action invoke ghostty-agent-title status
herdr plugin action invoke ghostty-agent-title refresh
herdr plugin action invoke ghostty-agent-title restart
herdr plugin action invoke ghostty-agent-title stop
```

日志位于 Herdr 注入的 `HERDR_PLUGIN_STATE_DIR`，文件名按 socket hash 区分不同 named sessions 。

远程 `herdr --remote` 场景需要在远程 host 安装并链接本插件。远程 named session 的 socket 父目录必须仅当前用户可写；若看到“ socket 父目录可被其他用户写入”，先修正对应目录，例如：

```fish
chmod 700 ~/.config/herdr/sessions/degradome
```

## 测试

```fish
python3 -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
