# herdr → Ghostty agent title bridge

## TL;DR

bridge 使用 herdr 的 Unix socket event API；标题聚合当前 workspace 内所有 tab/pane 的 agent 状态（包括 Codex 和 opencode），并把历史 replay burst 合并为一次 authoritative snapshot，不执行 `herdr agent list` 轮询。

---

## 验证基线

- 本地 server 默认 socket 路径是 `~/.config/herdr/herdr.sock`；remote attach 使用远端环境提供的 `HERDR_SOCKET_PATH`。
- 本轮 workspace 聚合代码已在 macOS 系统 Python 3.9 与当前 Python 3.14 完成标准库测试；当前 shell 不在 herdr managed pane，local/remote workspace live 状态仍需部署后验证。
- Codex integration 是 `current (v6)`，入口为 `~/.codex/herdr-agent-state.sh`。
- Codex integration 只在 `HERDR_ENV=1` 且存在 `HERDR_SOCKET_PATH`、`HERDR_PANE_ID` 时生效；不要在 herdr 外启动 Codex 后期待 herdr 状态事件。
- fish 自动启动不依赖远端不存在的 `TERM_PROGRAM=ghostty`；现有 `fish_title` 保持不变。
- 安装版 schema 确认状态为 `idle|working|blocked|done|unknown`，目标事件为 `pane.agent_status_changed`。
- protocol 16 的 `session.snapshot` 数据位于 `result.snapshot`；bridge 会先解包该 wrapper，再读取 `panes`。

## 架构与边界

```text
Agent screen/session integration
          │ pane agent state
          ▼
herdr server Unix socket
          │ initial snapshot + events.subscribe stream
          │ control replay quiet/max window → coalesced fresh snapshot
          ▼
bridge (one per managed pane)
          │ client.window_title.set
          ▼
foreground herdr client ── OSC title ──▶ Ghostty current tab
```

已知性能局限：当前是“每个 managed pane 一个 bridge”，但每个 bridge 都会订阅并聚合所在 workspace 的全部 panes。若同一 workspace 有 `P` 个 panes，就会产生 `P` 个常驻 Python 进程、`P` 个 reader threads 和 `P` 条重复订阅；每次状态变更会由这些实例重复遍历同一批 panes，并可能重复调用 `client.window_title.set`，最坏渲染工作接近 `O(P²)`。pane 数量增加时可能造成可感知卡顿。

因此，仓库当前保持 `HERDR_TITLE_BRIDGE_ENABLED=0`。在改成“每个 Herdr socket/server 只保留一个 watcher”、并以 socket 路径作为单实例 key 之前，不应重新启用该 bridge。

直接从 herdr 内部 pane 向 `/dev/tty` 写 OSC 只会写入 herdr 管理的内层 PTY，不能可靠越过 multiplexer 更新外层 Ghostty。默认 fish 配置因此使用 herdr 0.7.3 提供的 `client.window_title.set`；herdr foreground client 再更新外层 terminal title。

脚本保留严格的 direct OSC transport，供下文 `--test-title` 在 Ghostty 外层 shell 手动验收。正式同步统一使用 `herdr-client`。OSC payload 固定为 `ESC ] 0 ; title BEL`，标题中的控制字符会先删除，避免 escape injection。

## 安全边界

- 连接前后都以 `lstat` 校验 socket 是当前用户所有、无 group/other 权限的 Unix socket；直接父目录必须属于当前用户且不可被 group/other 写入，连接期间 inode 变化会拒绝。
- 单个 NDJSON frame 最大 `1 MiB`；订阅 ACK 使用绝对 `5s` deadline，ACK 前事件与 reader queue 都限制为 `1024` 条，超限后断开重连。
- direct OSC 使用 `O_NOFOLLOW` 打开，并在 open 后通过 `fstat`、owner、character-device 与 `isatty` 校验；partial write 会循环写完。
- lock 目录/文件收紧为 `0700/0600`，拒绝 symlink 与 hard link；fish log 目录/文件同样为 `0700/0600`，pane id 先完整白名单化并限长。
- 外部错误以单行 bounded repr 记录，最长 `512` 字符。剩余边界：frame 与 event count 是分别限流，最坏内存尚未按总 bytes 预算；普通 one-shot RPC 仍是 per-read timeout；日志也没有 rotation。socket 仅允许当前用户访问，但长期运行仍需管理历史日志容量。

## 仓库文件与部署路径

- `scripts/herdr-ghostty-title-bridge/herdr-ghostty-title-bridge.py`：bridge 主程序，仅 Python 标准库。
- `scripts/herdr-ghostty-title-bridge/test_bridge.py`：单元与 fake-socket MVP 测试。
- `.config/fish/conf.d/herdr-ghostty-title-bridge.fish`：workspace 聚合模式自动启动与 `herdr-title-restart` 命令。
- `home/dot_local/bin/symlink_herdr-ghostty-title-bridge.py.tmpl`：由 chezmoi 将主程序链接到 `~/.local/bin/herdr-ghostty-title-bridge.py`。

herdr、Codex、Ghostty 原始配置没有修改。`~/.config/fish` 已由 dots 管理，因此无需为该 conf.d 文件增加重复链接。

## 自动启动条件

fish 配置只在以下条件全部满足时启动：

1. interactive fish；
2. `HERDR_ENV=1`；
3. `HERDR_SOCKET_PATH`、`HERDR_PANE_ID` 和 `HERDR_TAB_ID` 存在；
4. `~/.local/bin/herdr-ghostty-title-bridge.py` 可执行。

配置会记录当前 pane 的 bridge PID；再次 `source` 时用 `kill -0` 检查该 PID。进程仍存活则避免重复启动，进程已经退出则自动重新启动，不再依赖永久 pane marker。

bridge 断线后按 `0.5s → 1s → 2s ... → 30s` 自动重连。该 timer 仅用于 socket 故障恢复，不查询 agent 状态。

这里有意不提供 LaunchAgent：workspace 聚合依赖每个 managed pane 动态生成的 `HERDR_SOCKET_PATH`、`HERDR_PANE_ID`、`HERDR_TAB_ID` 与 `$fish_pid`，而用户级 `launchd` 进程没有这些 session 身份，容易订阅错误 workspace。fish `conf.d` 才是正确的 per-session 启动入口；此前的 plist 备用方案不再保留。

## 使用与快速重启

`herdr-title-restart` 必须在 herdr managed pane 的交互式 fish 中运行。它只重启当前 pane 的 title bridge，不重启 herdr、agent 或远程连接。更新 dots 后，已经打开的 pane 先加载一次新版 fish 配置：

```fish
source ~/.config/fish/conf.d/herdr-ghostty-title-bridge.fish
herdr-title-restart
```

新建的 pane 会自动加载配置，以后只需运行：

```fish
herdr-title-restart
```

命令成功时会输出新的 bridge PID。若 agent 正占用前台，先退出到 fish，完成重启后再重新运行 agent。

### Local：Ghostty 中直接运行 herdr

在本机 Ghostty shell 中启动 herdr：

```fish
herdr
```

进入 herdr managed pane 后运行 Codex：

```fish
codex
```

需要加载新版 bridge 时，在这个 managed pane 中运行 `herdr-title-restart`。不要在启动 herdr 之前的外层 Ghostty shell 中运行该命令，外层 shell 没有 `HERDR_PANE_ID`、`HERDR_TAB_ID` 和对应 socket 身份。

### Remote A：本地运行 `herdr --remote`

先把 bridge 主程序和 fish 配置同步到远端。然后在本机 Ghostty shell 中连接远端 herdr：

```fish
herdr --remote nvidia
```

本地进程只是 attached client；herdr server、pane、Codex、bridge 与 socket 都在 `nvidia`。进入远端 managed pane 后执行：

```fish
# 仅更新前已经打开的 pane 需要 source
source ~/.config/fish/conf.d/herdr-ghostty-title-bridge.fish
herdr-title-restart
codex
```

新建的远端 pane 已自动加载配置，可以省略 `source`。多个更新前已经打开的 pane 需要分别重启各自的 bridge。

### Remote B：SSH 后直接运行远端 herdr

在本机 Ghostty shell 中先 SSH，再在远端 shell 启动 herdr：

```fish
ssh nvidia
herdr
```

进入远端 herdr managed pane 后运行：

```fish
codex
```

需要重启 title bridge 时，仍在该 managed pane 中运行 `herdr-title-restart`。SSH 登录后的外层远端 shell 没有 `HERDR_ENV=1`，不能在那里重启 bridge。OSC title 会由远端 herdr client 经 SSH PTY 返回本机 Ghostty。

本机日志位于 `~/Library/Logs/herdr-ghostty-title-bridge/`；远端 Linux 日志位于 `~/.local/state/herdr-ghostty-title-bridge/`。可用以下命令确认 bridge PID 仍存活：

```fish
kill -0 "$__HERDR_GHOSTTY_TITLE_BRIDGE_PID"; and echo "tab title bridge 正在运行"
```

## 测试

### 1. 静态与 fake-socket MVP

```fish
set -l repo ~/code/dots
set -l bridge_dir $repo/scripts/herdr-ghostty-title-bridge
PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 $bridge_dir/test_bridge.py
PYTHONDONTWRITEBYTECODE=1 python3 $bridge_dir/test_bridge.py
fish -n $repo/.config/fish/conf.d/herdr-ghostty-title-bridge.fish
git -C $repo diff --check
git -C $repo diff --cached --check
```

fake server 的 workspace 聚合测试会验证以下状态转换：

```text
🔴 api | 🟢 tests
🔴 api | 🔴 tests
🔴 api | 🟡 tests
🔴 api
(empty title / clear)
```

跨 tab 单元测试另行验证 Codex 与 opencode 聚合、`🔴 backend/api | 🟡 backend/opencode | 🔵 docs/writer` 格式及非 agent pane 过滤。

### 2. replay 性能接受测试

这不是依赖机器速度的 microbenchmark，而是直接计数 API 放大倍数：fake server 注入 `100` 条交错的 stale/current `layout.updated` replay，并包含 ACK 前状态事件。接受条件是：

- 初始化之外只出现 `1` 次 fresh `session.snapshot`；
- 运行期 replay reconcile 不调用 `pane.process_info`；
- 历史 reversed layout 不改变标题顺序；
- ACK 前与 burst 后的 status event 都不会丢失，`unknown` 或 agent 切换会移除旧状态标题。

对应测试为 `test_fake_socket_workspace_stream_aggregates_and_updates_titles`；另一个 backlog 测试会让 replay 在 ACK 前等待超过 `250ms`，仍要求只有一次 fresh snapshot。

### 3. 只测 OSC 格式

在普通 Ghostty shell 中运行；它不连接 herdr：

```fish
~/.local/bin/herdr-ghostty-title-bridge.py \
  --transport osc \
  --tty (tty) \
  --terminal-pid "$fish_pid" \
  --project title-test \
  --test-title working
```

预期当前 Ghostty tab 变为 `🟡 Codex Working | title-test`。之后 fish 的 `fish_title` 可能在下一个 prompt 恢复常规标题，这是单次测试的正常现象。

### 4. live event 验证

启动 herdr 后，可以在 managed pane 中检查 live 状态：

```fish
herdr api snapshot | jq '.panes[] | {pane_id, agent, agent_status, foreground_cwd}'
tail -f ~/Library/Logs/herdr-ghostty-title-bridge/*.log
```

然后在该 herdr pane 中启动 Codex，观察 `working / blocked / done / idle`。这里的 `api snapshot` 是一次性人工诊断，不是 bridge 的轮询机制。

## workspace 多 tab/pane 与 PID/session 隔离

- bridge 用 `HERDR_TAB_ID` 和 shell PID 确认稳定 anchor，再聚合 anchor 所在 workspace 的所有 Codex panes。
- pane 名称依次使用 `label`、`title`、` git-repo  branch`、当前目录 basename，最后回退到 `pane_id`；Git 信息只在标题渲染时通过 `git rev-parse` 读取，不轮询。
- workspace 只有一个 tab 时标题保持 `🔴 api | 🟡 tests`；多个 tab 时显示 `🔴 backend/api | 🟡 tests/unit | 🔵 docs/writer`。非 Codex pane 不显示。
- 只有目标 workspace 聚焦时才写标题；同一 workspace 内未聚焦 tab/pane 的状态变化也会立即更新聚合标题。
- `layout.updated`、focus 与 lifecycle replay 只标记 control dirty；bridge 在 `50ms` quiet window 或 `250ms` hard deadline 后统一读取一次 fresh snapshot，不信任 replay 排列顺序，也不做轮询。snapshot 开始前已接收的 backlog 会被该 snapshot 一次覆盖。
- lock key 使用 `$fish_pid + HERDR_PANE_ID`。Ghostty 单一 app PID 可承载多个 tab，所以不能只用 Ghostty app PID 做隔离。
- herdr public pane/tab/workspace id 在 restore/compact/move 后可能变化或被复用；bridge 建立 workspace 订阅前用 fish PID 与两次 fresh snapshot 确认 anchor，再缓存稳定 `terminal_id`。运行期 reconcile 只按该 `terminal_id` 从 fresh snapshot 定位，不扫描 process info；workspace 或 pane 集合变化时才断开并重新订阅。
- 若多个 Ghostty tab attach 同一个 herdr server，herdr 只有一个 foreground attached client。需要严格的 tab 级独立状态时，每个 Ghostty tab 使用不同 named session：`herdr --session <name>`。

## 远程部署要求

使用 `herdr --remote` 或 SSH 后直接运行远端 herdr 时，server、pane、Codex integration 与 socket 都位于远端主机。因此 bridge 主程序和 fish conf 也必须安装在远端；只安装 Mac 本地文件不会生效。

Linux 远端的 bridge 要求 herdr socket 父目录权限为 `700`。首次部署时在远端运行：

```fish
mkdir -p ~/.config/herdr/sessions
chmod 700 ~/.config/herdr ~/.config/herdr/sessions
setfacl -d -m u::rwx,g::---,m::---,o::--- ~/.config/herdr/sessions
```

最后一条命令让以后新建的 named session 自动继承 `700`；已有 session 还需运行 `chmod 700 ~/.config/herdr/sessions/<name>`。

nvidia 运行时需要具备以下文件：

```text
~/.local/bin/herdr-ghostty-title-bridge.py
~/.config/fish/conf.d/herdr-ghostty-title-bridge.fish
```

测试和 README 保留在远端 dots checkout 的 `scripts/herdr-ghostty-title-bridge/`。更新仓库后运行 `chezmoi apply`，或手动确认 `~/.local/bin/herdr-ghostty-title-bridge.py` 指向仓库版本。应用前先运行 `chezmoi --no-pager apply --dry-run --verbose`。

两种远程入口的启动、`source` 与快速重启命令见“使用与快速重启”。

Linux 日志路径：

```fish
tail -f ~/.local/state/herdr-ghostty-title-bridge/*.log
```

remote server 通常没有 `TERM_PROGRAM=ghostty`；fish 配置因此以 `HERDR_ENV=1`、`HERDR_SOCKET_PATH`、`HERDR_PANE_ID` 和 `HERDR_TAB_ID` 作为 managed-pane 判断，不再依赖本地 terminal 环境变量。

本轮代码没有自动 push、pull 或部署到 `nvidia`。完成 commit/pull 后，应在远端重新运行双 Python 测试、`fish -n`，再 source 配置并做 managed-pane live 验证；部署前不要把本地测试结果写成 remote 已验证。

## 查看变更

所有源码、测试、文档与启动配置都位于 dots repository：

```fish
git -C ~/code/dots status --short
git -C ~/code/dots diff -- \
    .config/fish/conf.d/herdr-ghostty-title-bridge.fish \
    home/dot_local/bin/symlink_herdr-ghostty-title-bridge.py.tmpl \
    scripts/herdr-ghostty-title-bridge
git -C ~/code/dots diff --cached -- \
    .config/fish/conf.d/herdr-ghostty-title-bridge.fish \
    home/dot_local/bin/symlink_herdr-ghostty-title-bridge.py.tmpl \
    scripts/herdr-ghostty-title-bridge
```

## 参考

- herdr Socket API：https://herdr.dev/docs/socket-api/
- herdr Agents/status authority：https://herdr.dev/docs/agents/
- Ghostty OSC 0：https://ghostty.org/docs/vt/osc/0
