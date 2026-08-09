#!/usr/bin/env python3
# 代码目的：
# 将 herdr 中 agent 的事件状态同步到 Ghostty 当前 tab 标题。
#
# 代码逻辑：
# 1. 安全校验并连接 herdr Unix socket，用 session.snapshot 初始化目标 workspace。
# 2. 由单 reader 订阅事件；status/title 立即处理，control replay 合并后 snapshot。
# 3. 通过安全 OSC 或 herdr client API 更新标题，断线后按稳定时长退避重连。
#
# 必需输入：
# - herdr Unix socket；managed pane 模式还需要 HERDR_PANE_ID、HERDR_TAB_ID。
#
# 预期输出：
# - Ghostty tab 标题显示当前 workspace 各 agent pane 的状态与名称。

"""Event-driven bridge between herdr agent state and a Ghostty tab title."""

from __future__ import annotations

import argparse
from collections import deque
import fcntl
import json
import logging
import os
from pathlib import Path
import platform
import queue
import re
import socket
import stat
import subprocess
import sys
import threading
import time
import uuid
from typing import Any, BinaryIO, Callable, Iterator, Optional, Union


LOG = logging.getLogger("herdr-ghostty-title-bridge")
STATUSES = {
    "working": ("🟡", "Working"),
    "blocked": ("🔴", "Blocked"),
    "done": ("🔵", "Done"),
    "idle": ("🟢", "Idle"),
}
AGENT_STATUSES = frozenset((*STATUSES, "unknown"))
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
STABLE_SUBSCRIPTION_SECONDS = 5.0
CONTROL_QUIET_SECONDS = 0.05
CONTROL_MAX_SECONDS = 0.25
MAX_JSON_FRAME_BYTES = 1024 * 1024
ACK_TIMEOUT_SECONDS = 5.0
MAX_ERROR_TEXT = 512
EVENT_QUEUE_CAPACITY = 1024


class BridgeError(RuntimeError):
    """可恢复的 bridge/socket 错误。"""


class TargetMoved(BridgeError):
    """pane public id 变化，需要重新 snapshot 与 subscribe。"""


def safe_error_text(value: object, limit: int = MAX_ERROR_TEXT) -> str:
    """把外部错误压成单行 bounded repr，避免日志注入与无限放大。"""
    try:
        rendered = repr(value)
    except Exception:
        rendered = f"<{type(value).__name__}>"
    rendered = rendered.replace("\r", "\\r").replace("\n", "\\n")
    if len(rendered) > limit:
        return rendered[: max(0, limit - 3)] + "..."
    return rendered


class AnchorIdentity:
    """由 shell PID 验证、并从 fresh snapshot 读取的稳定 terminal 身份。"""

    def __init__(
        self,
        pane: dict[str, Any],
        terminal_id: str,
        snapshot_result: dict[str, Any],
    ):
        self.pane = pane
        self.terminal_id = terminal_id
        self.snapshot = snapshot_result


class WorkspaceView:
    """一次 authoritative snapshot 中目标 workspace 的完整运行视图。"""

    def __init__(
        self,
        workspace_id: str,
        panes: dict[str, dict[str, Any]],
        order: list[str],
        tab_labels: dict[str, str],
        active: bool,
    ):
        self.workspace_id = workspace_id
        self.panes = panes
        self.order = order
        self.tab_labels = tab_labels
        self.active = active


def sanitize_title(value: str, limit: int = 200) -> str:
    """移除能注入额外 OSC 的控制字符，并压缩空白。"""
    normalized = value.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    cleaned = CONTROL_RE.sub("", normalized)
    return " ".join(cleaned.split())[:limit]


def format_title(status: str, project: str) -> str:
    """把 herdr semantic status 格式化为用户指定标题。"""
    if status not in STATUSES:
        raise ValueError(f"不支持的状态：{status}")
    icon, label = STATUSES[status]
    safe_project = sanitize_title(project) or "unknown"
    return f"{icon} Codex {label} | {safe_project}"


def osc_title_bytes(title: str) -> bytes:
    """生成 Ghostty 支持的 OSC 0 标题序列。"""
    return f"\x1b]0;{sanitize_title(title)}\x07".encode("utf-8")


def project_name(cwd: Optional[Union[str, os.PathLike]]) -> str:
    """从 cwd 向上找最近的 .git；找不到时使用 cwd basename。"""
    path = Path(cwd or Path.cwd()).expanduser()
    try:
        path = path.resolve(strict=False)
    except OSError:
        pass
    if path.is_file():
        path = path.parent
    for candidate in (path, *path.parents):
        if (candidate / ".git").exists():
            return candidate.name or str(candidate)
    return path.name or str(path)


def workspace_subscription_request(
    pane_ids: list[str], request_id: str, protocol: object = None
) -> dict[str, Any]:
    """订阅一个 workspace 当前所有 pane 的 status、title 与 lifecycle 事件。"""
    subscriptions = [
        {"type": "pane.agent_status_changed", "pane_id": pane_id}
        for pane_id in pane_ids
    ]
    subscriptions.extend(
        [
            {"type": "pane.agent_detected"},
            {"type": "pane.created"},
            {"type": "pane.closed"},
            {"type": "pane.moved"},
            {"type": "tab.created"},
            {"type": "tab.closed"},
            {"type": "tab.renamed"},
            {"type": "tab.moved"},
            {"type": "workspace.focused"},
            {"type": "layout.updated"},
        ]
    )
    # v0.7.3/0.7.4 都报 protocol 16；17 才能可靠判定支持该事件。
    if isinstance(protocol, int) and protocol >= 17:
        subscriptions.append({"type": "pane.updated"})
    return {
        "id": request_id,
        "method": "events.subscribe",
        "params": {"subscriptions": subscriptions},
    }


def event_name(message: dict[str, Any]) -> Optional[str]:
    """兼容 protocol 16 lifecycle underscore 与 dedicated dot envelope。"""
    name = message.get("event")
    return name if isinstance(name, str) else None


def event_data(message: dict[str, Any]) -> dict[str, Any]:
    data = message.get("data")
    return data if isinstance(data, dict) else {}


def agent_status_change_event(message: dict[str, Any]) -> Optional[tuple[str, str]]:
    """提取所有合法 agent status 变更，包括 unknown 与 agent 切换。"""
    if event_name(message) not in {
        "pane.agent_status_changed",
        "pane_agent_status_changed",
    }:
        return None
    data = event_data(message)
    actual_pane = data.get("pane_id")
    status = data.get("agent_status")
    if not isinstance(actual_pane, str) or status not in AGENT_STATUSES:
        return None
    return status, actual_pane


def resolve_socket_path(value: Optional[str]) -> Path:
    """遵循 herdr 文档的环境变量/默认 session 路径。"""
    if value:
        return Path(value).expanduser()
    if os.environ.get("HERDR_SOCKET_PATH"):
        return Path(os.environ["HERDR_SOCKET_PATH"]).expanduser()
    session = os.environ.get("HERDR_SESSION")
    base = Path(os.environ.get("HERDR_CONFIG_PATH", "~/.config/herdr")).expanduser()
    if base.suffix == ".toml":
        base = base.parent
    if session:
        return base / "sessions" / session / "herdr.sock"
    return base / "herdr.sock"


def request_id(prefix: str) -> str:
    return f"ghostty-title:{prefix}:{uuid.uuid4().hex}"


def validate_socket_path(path: Path) -> os.stat_result:
    """拒绝 symlink/foreign/public Unix socket 与可被替换的直接父目录。"""
    socket_path = Path(path)
    euid = os.geteuid()
    try:
        parent = os.lstat(socket_path.parent)
        metadata = os.lstat(socket_path)
    except OSError as error:
        raise BridgeError(
            f"无法检查 herdr socket {socket_path}: {safe_error_text(error)}"
        ) from error

    if not stat.S_ISDIR(parent.st_mode):
        raise BridgeError(f"herdr socket 父路径不是目录：{socket_path.parent}")
    if parent.st_uid != euid:
        raise BridgeError(f"herdr socket 父目录不属于当前用户：{socket_path.parent}")
    if stat.S_IMODE(parent.st_mode) & 0o022:
        raise BridgeError(f"herdr socket 父目录可被其他用户写入：{socket_path.parent}")
    if not stat.S_ISSOCK(metadata.st_mode):
        raise BridgeError(f"herdr socket 路径不是 Unix socket：{socket_path}")
    if metadata.st_uid != euid:
        raise BridgeError(f"herdr socket 不属于当前用户：{socket_path}")
    if stat.S_IMODE(metadata.st_mode) & 0o077:
        raise BridgeError(f"herdr socket 允许 group/other 访问：{socket_path}")
    return metadata


class JsonLineSocket:
    """herdr newline-delimited JSON transport。"""

    def __init__(self, path: Path, timeout: float = 5.0):
        self.path = path
        self.timeout = timeout
        self.socket: Optional[socket.socket] = None
        self.reader: Optional[BinaryIO] = None

    def __enter__(self) -> "JsonLineSocket":
        before = validate_socket_path(self.path)
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            client.settimeout(self.timeout)
            client.connect(str(self.path))
            after = validate_socket_path(self.path)
            if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
                raise BridgeError("herdr socket 在连接期间被替换")
            self.socket = client
            self.reader = client.makefile("rb")
            return self
        except Exception:
            client.close()
            raise

    def __exit__(self, *_: object) -> None:
        if self.reader is not None:
            self.reader.close()
        if self.socket is not None:
            self.socket.close()

    def send(self, message: dict[str, Any]) -> None:
        if self.socket is None:
            raise BridgeError("socket 尚未连接")
        payload = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
        self.socket.sendall(payload.encode("utf-8") + b"\n")

    def messages(self) -> Iterator[dict[str, Any]]:
        if self.reader is None:
            raise BridgeError("socket 尚未连接")
        while True:
            line = self.reader.readline(MAX_JSON_FRAME_BYTES + 1)
            if not line:
                raise BridgeError("herdr socket 已关闭")
            if len(line) > MAX_JSON_FRAME_BYTES:
                raise BridgeError(
                    f"herdr JSON frame 超过 {MAX_JSON_FRAME_BYTES} bytes"
                )
            if not line.endswith(b"\n"):
                raise BridgeError("herdr JSON frame 缺少 LF 终止符")
            try:
                message = json.loads(line)
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                LOG.warning("忽略无效 JSON line：%s", safe_error_text(error))
                continue
            if isinstance(message, dict):
                yield message

    def response(self, wanted_id: str) -> dict[str, Any]:
        for message in self.messages():
            if message.get("id") != wanted_id:
                continue
            if "error" in message:
                raise BridgeError(f"herdr API error: {safe_error_text(message['error'])}")
            result = message.get("result")
            if not isinstance(result, dict):
                raise BridgeError(
                    f"herdr response 缺少 result：{safe_error_text(message)}"
                )
            return result
        raise BridgeError("herdr socket 已关闭")


class SocketEventReader:
    """订阅 socket 的唯一 reader；把消息按接收顺序交给业务线程。"""

    def __init__(self, client: JsonLineSocket):
        self.client = client
        self.inbox: queue.Queue[tuple[str, float, object]] = queue.Queue(
            maxsize=EVENT_QUEUE_CAPACITY
        )
        self.stopping = threading.Event()
        self.thread = threading.Thread(
            target=self._read,
            name="herdr-title-event-reader",
            daemon=True,
        )

    def _read(self) -> None:
        terminal_error: object = BridgeError("herdr event stream 意外结束")
        try:
            for message in self.client.messages():
                if self.stopping.is_set():
                    return
                try:
                    self.inbox.put_nowait(("message", time.monotonic(), message))
                except queue.Full:
                    raise BridgeError(
                        f"event queue 超过 {EVENT_QUEUE_CAPACITY} 条，断开重连"
                    )
        except Exception as error:
            terminal_error = error
        finally:
            if not self.stopping.is_set():
                terminal_item = ("error", time.monotonic(), terminal_error)
                while True:
                    try:
                        self.inbox.put_nowait(terminal_item)
                        break
                    except queue.Full:
                        try:
                            self.inbox.get_nowait()
                        except queue.Empty:
                            continue

    def start(self) -> None:
        self.thread.start()

    def get(self, timeout: Optional[float]) -> tuple[str, float, object]:
        return self.inbox.get(timeout=timeout)

    def close(self) -> None:
        """先 shutdown 解阻塞，再 join，最后由 JsonLineSocket 关闭文件。"""
        self.stopping.set()
        if self.client.socket is not None:
            try:
                self.client.socket.shutdown(socket.SHUT_RD)
            except OSError:
                pass
        self.thread.join(timeout=1.0)
        if self.thread.is_alive():
            if self.client.socket is not None:
                self.client.socket.close()
            self.thread.join(timeout=1.0)
        if self.thread.is_alive():
            raise BridgeError("event reader 无法退出，拒绝启动下一次订阅")


def wait_for_subscription_ack(
    event_reader: Any,
    wanted_id: str,
    *,
    timeout: float = ACK_TIMEOUT_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> deque[tuple[str, float, object]]:
    """使用 absolute deadline 等待 ACK，并保留 ACK 前到达的 events。"""
    deadline = clock() + timeout
    pending: deque[tuple[str, float, object]] = deque()
    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            raise BridgeError(f"等待 events.subscribe ACK 超过 {timeout:.1f}s")
        try:
            item = event_reader.get(timeout=remaining)
        except queue.Empty as error:
            raise BridgeError(f"等待 events.subscribe ACK 超过 {timeout:.1f}s") from error
        kind, _received_at, value = item
        if kind == "error":
            if isinstance(value, BridgeError):
                raise value
            raise BridgeError(
                f"读取 herdr event stream 失败：{safe_error_text(value)}"
            )
        if not isinstance(value, dict):
            continue
        if value.get("id") != wanted_id:
            if len(pending) >= EVENT_QUEUE_CAPACITY:
                raise BridgeError(
                    f"ACK 前事件超过 {EVENT_QUEUE_CAPACITY} 条，断开重连"
                )
            pending.append(item)
            continue
        if "error" in value:
            raise BridgeError(f"herdr API error: {safe_error_text(value['error'])}")
        result = value.get("result")
        if not isinstance(result, dict):
            raise BridgeError(
                f"herdr response 缺少 result：{safe_error_text(value)}"
            )
        return pending


def one_shot_request(
    socket_path: Path, method: str, params: dict[str, Any]
) -> dict[str, Any]:
    req_id = request_id(method)
    with JsonLineSocket(socket_path) as client:
        client.send({"id": req_id, "method": method, "params": params})
        return client.response(req_id)


def snapshot(socket_path: Path) -> dict[str, Any]:
    result = one_shot_request(socket_path, "session.snapshot", {})
    payload = result.get("snapshot")
    if result.get("type") != "session_snapshot" or not isinstance(payload, dict):
        raise BridgeError(
            f"session.snapshot 返回未知 schema：{safe_error_text(result)}"
        )
    return payload


def panes_from_snapshot(result: dict[str, Any]) -> list[dict[str, Any]]:
    panes = result.get("panes", [])
    return [pane for pane in panes if isinstance(pane, dict)]


def find_pane(result: dict[str, Any], pane_id: str) -> Optional[dict[str, Any]]:
    return next(
        (pane for pane in panes_from_snapshot(result) if pane.get("pane_id") == pane_id),
        None,
    )


def pane_id_from_process_infos(
    process_infos: list[dict[str, Any]], terminal_pid: str
) -> Optional[str]:
    """用 managed shell PID 找回 compact/restore 后变化的 public pane id。"""
    try:
        wanted_pid = int(terminal_pid)
    except (TypeError, ValueError):
        return None

    # shell_pid 在 Codex 成为 foreground process 后仍保持稳定，优先级最高。
    for info in process_infos:
        if info.get("shell_pid") == wanted_pid and isinstance(info.get("pane_id"), str):
            return info["pane_id"]

    # 兼容调用方传入 foreground terminal process PID 的情况。
    for info in process_infos:
        processes = info.get("foreground_processes", [])
        if not isinstance(processes, list):
            continue
        if any(isinstance(item, dict) and item.get("pid") == wanted_pid for item in processes):
            pane_id = info.get("pane_id")
            return pane_id if isinstance(pane_id, str) else None
    return None


def process_info_for_pane(
    socket_path: Path, pane_id: str
) -> Optional[dict[str, Any]]:
    """读取单个 pane process info；目标消失时返回 None。"""
    try:
        result = one_shot_request(
            socket_path, "pane.process_info", {"pane_id": pane_id}
        )
    except (BridgeError, OSError):
        return None
    info = result.get("process_info")
    return info if isinstance(info, dict) else None


def process_info_matches_terminal_pid(
    info: Optional[dict[str, Any]], terminal_pid: str
) -> bool:
    """判断 process info 是否属于启动 bridge 的 managed shell。"""
    return bool(info) and pane_id_from_process_infos([info], terminal_pid) is not None


def resolve_anchor_identity(
    socket_path: Path,
    initial: dict[str, Any],
    anchor_pane_id: Optional[str],
    terminal_pid: Optional[str],
) -> AnchorIdentity:
    """优先验证旧 public ID，并用 fresh snapshot 二次确认 terminal 身份。"""
    if not terminal_pid:
        pane = find_pane(initial, anchor_pane_id) if anchor_pane_id else None
        terminal_id = pane.get("terminal_id") if pane else None
        if pane is None or not isinstance(terminal_id, str):
            raise BridgeError(f"无法验证 tab anchor：pane={anchor_pane_id}")
        return AnchorIdentity(dict(pane), terminal_id, initial)

    current = initial
    for _attempt in range(3):
        pane_ids = [
            pane_id
            for pane in panes_from_snapshot(current)
            if isinstance((pane_id := pane.get("pane_id")), str)
        ]
        if anchor_pane_id in pane_ids:
            pane_ids.remove(anchor_pane_id)
            pane_ids.insert(0, anchor_pane_id)

        matched_pane_id: Optional[str] = None
        for pane_id in pane_ids:
            info = process_info_for_pane(socket_path, pane_id)
            if process_info_matches_terminal_pid(info, terminal_pid):
                matched_pane_id = pane_id
                break
        if matched_pane_id is None:
            raise BridgeError(
                f"无法通过 terminal_pid={terminal_pid} 验证 tab anchor 身份"
            )

        fresh = snapshot(socket_path)
        confirmed = find_pane(fresh, matched_pane_id)
        confirmed_info = process_info_for_pane(socket_path, matched_pane_id)
        if confirmed is not None and process_info_matches_terminal_pid(
            confirmed_info, terminal_pid
        ):
            terminal_id = confirmed.get("terminal_id")
            if isinstance(terminal_id, str):
                final = snapshot(socket_path)
                final_pane = find_pane(final, matched_pane_id)
                if final_pane is not None and final_pane.get("terminal_id") == terminal_id:
                    return AnchorIdentity(dict(final_pane), terminal_id, final)
                current = final
                continue
        current = fresh

    raise BridgeError(
        f"terminal_pid={terminal_pid} 在 snapshot 变化期间无法稳定确认 anchor"
    )


def pane_has_agent(pane: dict[str, Any]) -> bool:
    for key in ("agent", "display_agent"):
        value = pane.get(key)
        if isinstance(value, str) and value.strip():
            return True
    return False


def git_repo_branch(cwd: str) -> Optional[str]:
    """返回 ` repo  branch`；不在 Git repo 或查询失败时返回 None。"""
    try:
        result = subprocess.run(
            ["git", "-C", str(Path(cwd).expanduser()), "rev-parse",
             "--show-toplevel", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            timeout=1,
        )
        root, branch, *_ = result.stdout.splitlines()
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    repo = Path(root).name or root
    return sanitize_title(f" {repo}  {branch}", limit=32) or None


def terminal_thread_title(value: object) -> Optional[str]:
    """从 Codex terminal title 提取稳定 thread title，忽略 spinner 与 UUID。"""
    if not isinstance(value, str):
        return None
    thread_title = value.split(" | ", 1)[0]
    thread_title = re.sub(r"^\[\*\]\s*", "", thread_title)
    thread_title = re.sub(r"\s+[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏]\s+.*$", "", thread_title)
    try:
        uuid.UUID(thread_title)
    except ValueError:
        return sanitize_title(thread_title, limit=32) or None
    return None


def pane_display_name(pane: dict[str, Any]) -> str:
    """返回适合紧凑 tab title 的 pane 名称。"""
    value = pane.get("title")
    if isinstance(value, str):
        cleaned = sanitize_title(value, limit=32)
        if cleaned:
            return cleaned
    thread_title = terminal_thread_title(pane.get("terminal_title_stripped"))
    if thread_title:
        return thread_title
    value = pane.get("label")
    if isinstance(value, str):
        cleaned = sanitize_title(value, limit=32)
        if cleaned:
            return cleaned
    for key in ("foreground_cwd", "cwd"):
        value = pane.get(key)
        if isinstance(value, str):
            name = git_repo_branch(value) or sanitize_title(Path(value).name, limit=32)
            if name:
                return name
    pane_id = pane.get("pane_id")
    return sanitize_title(pane_id, limit=32) if isinstance(pane_id, str) else "pane"


def pane_render_signature(pane: dict[str, Any]) -> tuple[object, ...]:
    """只保留影响外层标题的字段，过滤 Codex spinner-only 更新。"""
    name_source: tuple[object, ...]
    value = pane.get("title")
    cleaned = sanitize_title(value, limit=32) if isinstance(value, str) else ""
    if cleaned:
        name_source = ("title", cleaned)
    elif thread_title := terminal_thread_title(
        pane.get("terminal_title_stripped")
    ):
        name_source = ("thread", thread_title)
    else:
        value = pane.get("label")
        cleaned = sanitize_title(value, limit=32) if isinstance(value, str) else ""
        if cleaned:
            name_source = ("label", cleaned)
        else:
            terminal_title = pane.get("terminal_title_stripped")
            terminal_tail = None
            if isinstance(terminal_title, str) and " | " in terminal_title:
                terminal_tail = terminal_title.rsplit(" | ", 1)[1]
            name_source = (
                "cwd",
                pane.get("foreground_cwd"),
                pane.get("cwd"),
                terminal_tail,
            )
    return (
        pane.get("agent_status"),
        pane_has_agent(pane),
        pane.get("tab_id"),
        name_source,
    )


def format_workspace_title(
    panes: list[dict[str, Any]], tab_labels: dict[str, str]
) -> str:
    """格式化 workspace 内所有 agent pane；多 tab 时显示 `tab/pane`。"""
    items: list[str] = []
    show_tab = len(tab_labels) > 1
    for pane in panes:
        status = pane.get("agent_status")
        if status not in STATUSES:
            continue
        if not pane_has_agent(pane):
            continue
        icon, _ = STATUSES[status]
        name = pane_display_name(pane)
        tab_id = pane.get("tab_id")
        if show_tab and isinstance(tab_id, str):
            tab_label = sanitize_title(tab_labels.get(tab_id, tab_id), limit=32)
            name = f"{tab_label}/{name}"
        items.append(f"{icon} {name}")
    return sanitize_title(" | ".join(items))


class TitleSink:
    def set(self, title: str) -> Optional[bool]:
        raise NotImplementedError

    def clear(self) -> Optional[bool]:
        """清除自定义标题；direct OSC transport 退化为空标题。"""
        return self.set("")


class OscTitleSink(TitleSink):
    """向启动 bridge 的 Ghostty tab TTY 直接输出 OSC 0。"""

    def __init__(self, tty_path: str):
        self.tty_path = tty_path

    def set(self, title: str) -> bool:
        flags = os.O_WRONLY | os.O_NOCTTY
        flags |= getattr(os, "O_CLOEXEC", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(self.tty_path, flags)
        except OSError as error:
            raise BridgeError(
                f"无法安全打开 OSC TTY {self.tty_path}: {safe_error_text(error)}"
            ) from error
        try:
            metadata = os.fstat(fd)
            if not stat.S_ISCHR(metadata.st_mode) or not os.isatty(fd):
                raise BridgeError(f"OSC 输出不是字符 TTY：{self.tty_path}")
            if metadata.st_uid != os.geteuid():
                raise BridgeError(f"OSC TTY 不属于当前用户：{self.tty_path}")
            payload = osc_title_bytes(title)
            offset = 0
            while offset < len(payload):
                written = os.write(fd, payload[offset:])
                if written <= 0:
                    raise BridgeError("OSC TTY write 未取得进展")
                offset += written
        finally:
            os.close(fd)
        return True


class HerdrClientTitleSink(TitleSink):
    """让 foreground herdr client 把标题传给外层 Ghostty。"""

    def __init__(self, socket_path: Path):
        self.socket_path = socket_path

    @staticmethod
    def _delivery(result: dict[str, Any], expected_reason: str) -> bool:
        reason = result.get("reason")
        if reason == "no_foreground_client":
            LOG.debug("当前没有 foreground herdr client，跳过标题交付")
            return False
        if reason != expected_reason:
            raise BridgeError(
                "herdr title API 返回未知结果："
                f"{safe_error_text(result)}"
            )
        return True

    def set(self, title: str) -> bool:
        result = one_shot_request(
            self.socket_path,
            "client.window_title.set",
            {"title": sanitize_title(title)},
        )
        return self._delivery(result, "set")

    def clear(self) -> bool:
        result = one_shot_request(
            self.socket_path,
            "client.window_title.clear",
            {},
        )
        return self._delivery(result, "cleared")


def tab_pane_order(initial: dict[str, Any], tab_id: str) -> list[str]:
    """按 layout 的视觉顺序返回 pane ids；无 layout 时保持 snapshot 顺序。"""
    fallback = [
        pane["pane_id"]
        for pane in panes_from_snapshot(initial)
        if pane.get("tab_id") == tab_id and isinstance(pane.get("pane_id"), str)
    ]
    layouts = initial.get("layouts", [])
    if not isinstance(layouts, list):
        return fallback
    layout = next(
        (
            item
            for item in layouts
            if isinstance(item, dict) and item.get("tab_id") == tab_id
        ),
        None,
    )
    if layout is None or not isinstance(layout.get("panes"), list):
        return fallback
    layout_panes = [item for item in layout["panes"] if isinstance(item, dict)]
    layout_panes.sort(
        key=lambda item: (
            item.get("rect", {}).get("y", 0),
            item.get("rect", {}).get("x", 0),
        )
    )
    ordered = [
        item["pane_id"]
        for item in layout_panes
        if isinstance(item.get("pane_id"), str)
    ]
    ordered.extend(pane_id for pane_id in fallback if pane_id not in ordered)
    return ordered


def ordered_cached_panes(
    panes: dict[str, dict[str, Any]], order: list[str]
) -> list[dict[str, Any]]:
    result = [panes[pane_id] for pane_id in order if pane_id in panes]
    result.extend(
        pane
        for pane_id, pane in panes.items()
        if pane_id not in order
    )
    return result


def workspace_view_from_snapshot(
    result: dict[str, Any],
    requested_tab_id: str,
    *,
    anchor_terminal_id: Optional[str] = None,
) -> WorkspaceView:
    """只信 fresh snapshot，并用稳定 terminal_id 解析目标 workspace。"""
    snapshot_panes = panes_from_snapshot(result)
    if anchor_terminal_id:
        anchor = next(
            (
                pane
                for pane in snapshot_panes
                if pane.get("terminal_id") == anchor_terminal_id
            ),
            None,
        )
        if anchor is None:
            raise TargetMoved(
                f"snapshot 中没有 anchor terminal {anchor_terminal_id}"
            )
    else:
        anchor = next(
            (
                pane
                for pane in snapshot_panes
                if pane.get("tab_id") == requested_tab_id
            ),
            None,
        )
        if anchor is None:
            raise BridgeError(f"snapshot 中没有 tab {requested_tab_id} 的 panes")

    workspace_id = anchor.get("workspace_id")
    if not isinstance(workspace_id, str):
        raise BridgeError("anchor terminal 缺少 workspace_id")
    target_panes = [
        pane for pane in snapshot_panes if pane.get("workspace_id") == workspace_id
    ]
    if not target_panes:
        raise BridgeError(f"snapshot 中没有 workspace {workspace_id} 的 panes")

    panes = {
        pane_id: dict(pane)
        for pane in target_panes
        if isinstance((pane_id := pane.get("pane_id")), str)
    }
    if not panes:
        raise BridgeError(f"snapshot 中 workspace {workspace_id} 没有有效 pane_id")

    tabs = [
        tab
        for tab in result.get("tabs", [])
        if isinstance(tab, dict)
        and tab.get("workspace_id") == workspace_id
        and isinstance(tab.get("tab_id"), str)
    ]
    tab_ids = [tab["tab_id"] for tab in tabs]
    tab_labels = {
        tab["tab_id"]: tab.get("label") or tab["tab_id"] for tab in tabs
    }
    for pane in target_panes:
        tab_id = pane.get("tab_id")
        if isinstance(tab_id, str) and tab_id not in tab_ids:
            tab_ids.append(tab_id)
            tab_labels[tab_id] = tab_id

    focused_workspace_id = result.get("focused_workspace_id")
    active = (
        focused_workspace_id == workspace_id
        if isinstance(focused_workspace_id, str)
        else result.get("focused_tab_id") in tab_ids
    )
    return WorkspaceView(
        workspace_id=workspace_id,
        panes=panes,
        order=[
            pane_id
            for tab_id in tab_ids
            for pane_id in tab_pane_order(result, tab_id)
        ],
        tab_labels=tab_labels,
        active=active,
    )


def publish_workspace_title(
    panes: dict[str, dict[str, Any]],
    order: list[str],
    tab_labels: dict[str, str],
    sink: TitleSink,
    last_title: Optional[str],
) -> str:
    """发布变化后的聚合标题；空字符串用于清除已经失效的状态。"""
    title = format_workspace_title(ordered_cached_panes(panes, order), tab_labels)
    if title != last_title:
        if title:
            delivered = sink.set(title)
        else:
            delivered = sink.clear()
        if delivered is False:
            return last_title
    return title


def run_workspace_subscription(
    socket_path: Path,
    anchor_tab_id: str,
    sink: TitleSink,
    anchor_pane_id: Optional[str] = None,
    terminal_pid: Optional[str] = None,
    *,
    on_subscribed: Optional[Callable[[], None]] = None,
) -> None:
    """聚合目标 workspace；status/title 立即处理，control burst 合并 snapshot。"""
    initial = snapshot(socket_path)
    anchor_terminal_id: Optional[str] = None
    current_snapshot = initial
    if terminal_pid or anchor_pane_id:
        identity = resolve_anchor_identity(
            socket_path, initial, anchor_pane_id, terminal_pid
        )
        anchor_terminal_id = identity.terminal_id
        current_snapshot = identity.snapshot

    view = workspace_view_from_snapshot(
        current_snapshot,
        anchor_tab_id,
        anchor_terminal_id=anchor_terminal_id,
    )
    workspace_id = view.workspace_id
    panes = view.panes
    order = view.order
    tab_labels = view.tab_labels
    active = view.active
    subscribed_pane_ids = frozenset(panes)
    last_title: Optional[str] = None

    def render() -> None:
        nonlocal last_title
        last_title = publish_workspace_title(
            panes, order, tab_labels, sink, last_title
        )

    if active:
        render()

    def reconcile() -> float:
        """把一个 control burst 折叠成一次 authoritative snapshot。"""
        nonlocal panes, order, tab_labels, active
        snapshot_started_at = time.monotonic()
        current = snapshot(socket_path)
        refreshed = workspace_view_from_snapshot(
            current,
            anchor_tab_id,
            anchor_terminal_id=anchor_terminal_id,
        )
        if refreshed.workspace_id != workspace_id:
            raise TargetMoved("anchor workspace changed; resubscribe required")
        if frozenset(refreshed.panes) != subscribed_pane_ids:
            raise TargetMoved("workspace pane topology changed; resubscribe required")
        panes = refreshed.panes
        order = refreshed.order
        tab_labels = refreshed.tab_labels
        active = refreshed.active
        if active:
            render()
        return snapshot_started_at

    sub_id = request_id("subscribe-workspace")
    with JsonLineSocket(socket_path) as client:
        client.send(
            workspace_subscription_request(
                list(panes), sub_id, current_snapshot.get("protocol")
            )
        )
        if client.socket is not None:
            client.socket.settimeout(None)
        event_reader = SocketEventReader(client)
        event_reader.start()
        try:
            # reader 在等待 ACK 前已经启动，因此 ACK 前到达的 event 不会丢失。
            pending = wait_for_subscription_ack(
                event_reader,
                sub_id,
                timeout=ACK_TIMEOUT_SECONDS,
            )

            if on_subscribed is not None:
                on_subscribed()

            dirty_first: Optional[float] = None
            dirty_last: Optional[float] = None
            covered_through = float("-inf")
            control_names = {
                "pane.created",
                "pane_created",
                "pane.closed",
                "pane_closed",
                "pane.moved",
                "pane_moved",
                "pane.agent_detected",
                "pane_agent_detected",
                "tab.created",
                "tab_created",
                "tab.closed",
                "tab_closed",
                "tab.renamed",
                "tab_renamed",
                "tab.moved",
                "tab_moved",
                "workspace.focused",
                "workspace_focused",
                "layout.updated",
                "layout_updated",
            }

            while True:
                timeout: Optional[float] = None
                if dirty_first is not None and dirty_last is not None:
                    deadline = min(
                        dirty_last + CONTROL_QUIET_SECONDS,
                        dirty_first + CONTROL_MAX_SECONDS,
                    )
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        covered_through = max(covered_through, reconcile())
                        dirty_first = None
                        dirty_last = None
                        continue
                    timeout = remaining
                try:
                    item = pending.popleft() if pending else event_reader.get(timeout)
                except queue.Empty:
                    covered_through = max(covered_through, reconcile())
                    dirty_first = None
                    dirty_last = None
                    continue

                kind, received_at, value = item
                if kind == "error":
                    if isinstance(value, BridgeError):
                        raise value
                    raise BridgeError(
                        f"读取 herdr event stream 失败：{safe_error_text(value)}"
                    )
                message = value
                if not isinstance(message, dict):
                    continue
                if received_at <= covered_through:
                    # fresh snapshot 已覆盖 snapshot 开始前收到的 backlog。
                    continue

                name = event_name(message)
                data = event_data(message)
                if name in {"workspace.focused", "workspace_focused"}:
                    focused_workspace_id = data.get("workspace_id")
                    if (
                        isinstance(focused_workspace_id, str)
                        and focused_workspace_id != workspace_id
                    ):
                        active = False

                if name in {"pane.updated", "pane_updated"}:
                    updated_pane = data.get("pane")
                    if not isinstance(updated_pane, dict):
                        continue
                    pane_id = updated_pane.get("pane_id")
                    if not isinstance(pane_id, str) or pane_id not in panes:
                        continue
                    if updated_pane.get("workspace_id") != workspace_id:
                        if dirty_first is None:
                            dirty_first = received_at
                        dirty_last = received_at
                        continue
                    previous = panes[pane_id]
                    previous_revision = previous.get("revision")
                    updated_revision = updated_pane.get("revision")
                    if (
                        isinstance(previous_revision, int)
                        and isinstance(updated_revision, int)
                        and updated_revision <= previous_revision
                    ):
                        continue
                    panes[pane_id] = dict(updated_pane)
                    if (
                        active
                        and pane_render_signature(previous)
                        != pane_render_signature(updated_pane)
                    ):
                        render()
                    continue

                parsed_change = agent_status_change_event(message)
                if parsed_change is not None:
                    _status, pane_id = parsed_change
                    if pane_id in panes:
                        panes[pane_id].update(data)
                        if active:
                            render()
                    else:
                        if dirty_first is None:
                            dirty_first = received_at
                        dirty_last = received_at
                    continue

                if name in control_names:
                    if dirty_first is None:
                        dirty_first = received_at
                    dirty_last = received_at
        finally:
            event_reader.close()


def instance_lock_directory(
    environ: Optional[dict[str, str]] = None,
    home: Optional[Path] = None,
    system: Optional[str] = None,
) -> Path:
    """返回 macOS/Linux 合适的 per-user lock 目录。"""
    env = os.environ if environ is None else environ
    user_home = Path.home() if home is None else home
    platform_name = platform.system() if system is None else system
    if platform_name == "Darwin":
        return user_home / "Library/Caches/herdr-ghostty-title-bridge"
    if env.get("XDG_RUNTIME_DIR"):
        return Path(env["XDG_RUNTIME_DIR"]) / "herdr-ghostty-title-bridge"
    if env.get("XDG_CACHE_HOME"):
        return Path(env["XDG_CACHE_HOME"]) / "herdr-ghostty-title-bridge"
    return user_home / ".cache/herdr-ghostty-title-bridge"


def acquire_instance_lock(terminal_pid: str, pane_id: Optional[str]) -> BinaryIO:
    """用 terminal PID + pane id 避免同一 session 重复启动。"""
    key = re.sub(r"[^A-Za-z0-9_.-]", "_", f"{terminal_pid}-{pane_id or 'focused'}")
    lock_dir = instance_lock_directory()
    try:
        lock_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        directory_fd = os.open(
            lock_dir,
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0),
        )
    except OSError as error:
        raise BridgeError(
            f"无法安全打开 lock 目录 {lock_dir}: {safe_error_text(error)}"
        ) from error

    try:
        directory_metadata = os.fstat(directory_fd)
        if not stat.S_ISDIR(directory_metadata.st_mode):
            raise BridgeError(f"lock 路径不是目录：{lock_dir}")
        if directory_metadata.st_uid != os.geteuid():
            raise BridgeError(f"lock 目录不属于当前用户：{lock_dir}")
        os.fchmod(directory_fd, 0o700)

        lock_fd: Optional[int] = None
        try:
            lock_fd = os.open(
                f"{key}.lock",
                os.O_RDWR
                | os.O_CREAT
                | os.O_APPEND
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0),
                0o600,
                dir_fd=directory_fd,
            )
            lock_metadata = os.fstat(lock_fd)
            if not stat.S_ISREG(lock_metadata.st_mode):
                raise BridgeError("lock 文件不是普通文件")
            if lock_metadata.st_uid != os.geteuid():
                raise BridgeError("lock 文件不属于当前用户")
            if lock_metadata.st_nlink != 1:
                raise BridgeError("lock 文件存在 hard link，拒绝使用")
            os.fchmod(lock_fd, 0o600)
            handle = os.fdopen(lock_fd, "a+b")
            lock_fd = None
        except BridgeError:
            if lock_fd is not None:
                os.close(lock_fd)
            raise
        except OSError as error:
            if lock_fd is not None:
                os.close(lock_fd)
            raise BridgeError(
                f"无法安全打开 lock 文件：{safe_error_text(error)}"
            ) from error

        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            handle.close()
            raise BridgeError(
                f"bridge 已在运行：terminal_pid={terminal_pid}, pane={pane_id}"
            ) from error
        return handle
    finally:
        os.close(directory_fd)


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Event-driven herdr agent status -> Ghostty tab title bridge"
    )
    parser.add_argument("--socket", help="herdr Unix socket；默认按 herdr 规则解析")
    parser.add_argument(
        "--pane-id", default=os.environ.get("HERDR_PANE_ID"), help="目标 herdr pane id"
    )
    parser.add_argument(
        "--tab-id",
        default=os.environ.get("HERDR_TAB_ID"),
        help="用于定位 workspace 的 anchor herdr tab id",
    )
    parser.add_argument(
        "--transport",
        choices=("osc", "herdr-client"),
        default="herdr-client" if os.environ.get("HERDR_ENV") == "1" else "osc",
    )
    parser.add_argument("--tty", help="OSC 输出 TTY，例如 /dev/ttys003")
    parser.add_argument("--terminal-pid", default=str(os.getppid()))
    parser.add_argument("--project", help="单次测试标题使用的 project 名称/路径")
    parser.add_argument(
        "--check-socket",
        action="store_true",
        help="仅检查 herdr socket owner/权限后退出",
    )
    parser.add_argument("--reconnect-min", type=float, default=0.5)
    parser.add_argument("--reconnect-max", type=float, default=30.0)
    parser.add_argument("--log-level", choices=("DEBUG", "INFO", "WARNING"), default="INFO")
    parser.add_argument(
        "--test-title",
        choices=tuple(STATUSES),
        help="仅发送一次测试标题后退出，不连接 herdr",
    )
    return parser.parse_args(argv)


def make_sink(args: argparse.Namespace, socket_path: Path) -> TitleSink:
    if args.transport == "herdr-client":
        return HerdrClientTitleSink(socket_path)
    tty_path = args.tty
    if not tty_path:
        try:
            tty_path = os.ttyname(sys.stdout.fileno())
        except OSError as error:
            raise BridgeError("OSC transport 需要 --tty；stdout 不是 TTY") from error
    return OscTitleSink(tty_path)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    socket_path = resolve_socket_path(args.socket)
    if args.check_socket:
        validate_socket_path(socket_path)
        return 0
    if not args.tab_id and not args.test_title:
        raise BridgeError("需要 anchor --tab-id 或 HERDR_TAB_ID")
    lock = acquire_instance_lock(args.terminal_pid, args.pane_id)
    sink = make_sink(args, socket_path)
    try:
        if args.test_title:
            sink.set(format_title(args.test_title, args.project or project_name(Path.cwd())))
            return 0

        delay = max(0.05, args.reconnect_min)

        subscribed_at: Optional[float] = None

        def mark_subscribed() -> None:
            nonlocal subscribed_at
            subscribed_at = time.monotonic()

        while True:
            subscribed_at = None
            try:
                LOG.info(
                    "连接 %s（anchor-tab=%s, pane=%s）",
                    socket_path,
                    args.tab_id,
                    args.pane_id,
                )
                run_workspace_subscription(
                    socket_path,
                    args.tab_id,
                    sink,
                    anchor_pane_id=args.pane_id,
                    terminal_pid=args.terminal_pid,
                    on_subscribed=mark_subscribed,
                )
            except (BridgeError, OSError) as error:
                if (
                    subscribed_at is not None
                    and time.monotonic() - subscribed_at
                    >= STABLE_SUBSCRIPTION_SECONDS
                ):
                    delay = max(0.05, args.reconnect_min)
                LOG.warning(
                    "连接中断：%s；%.1fs 后重连",
                    safe_error_text(error),
                    delay,
                )
                time.sleep(delay)
                delay = min(max(delay * 2, 0.05), max(args.reconnect_max, 0.05))
    except KeyboardInterrupt:
        LOG.info("收到中断，退出")
        return 0
    finally:
        lock.close()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BridgeError as error:
        LOG.error("%s", safe_error_text(error))
        raise SystemExit(2)
