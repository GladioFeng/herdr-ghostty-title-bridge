#!/usr/bin/env python3
# 代码目的：
# 将 herdr 中 Codex agent 的事件状态同步到 Ghostty 当前 tab 标题。
#
# 代码逻辑：
# 1. 安全校验并连接 herdr Unix socket，用 session.snapshot 初始化目标 tab。
# 2. 由单 reader 订阅事件；status 立即处理，历史 control replay 合并后再 snapshot。
# 3. 通过安全 OSC 或 herdr client API 更新标题，断线后按稳定时长退避重连。
#
# 必需输入：
# - herdr Unix socket；managed pane 模式还需要 HERDR_PANE_ID。
#
# 预期输出：
# - Ghostty tab 标题显示 Codex 状态与当前 git repo/工作目录名称。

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


class TabView:
    """一次 authoritative snapshot 中目标 tab 的完整运行视图。"""

    def __init__(
        self,
        tab_id: str,
        panes: dict[str, dict[str, Any]],
        order: list[str],
        active: bool,
        workspace_id: Optional[str],
    ):
        self.tab_id = tab_id
        self.panes = panes
        self.order = order
        self.active = active
        self.workspace_id = workspace_id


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


def subscription_request(pane_id: str, request_id: str) -> dict[str, Any]:
    """构造 herdr protocol 16 的 per-pane 订阅。"""
    return {
        "id": request_id,
        "method": "events.subscribe",
        "params": {
            "subscriptions": [
                {"type": "pane.agent_status_changed", "pane_id": pane_id},
                {"type": "pane.focused"},
                {"type": "pane.moved"},
                {"type": "pane.closed"},
            ]
        },
    }


def tab_subscription_request(
    pane_ids: list[str], request_id: str
) -> dict[str, Any]:
    """订阅一个 tab 当前所有 pane 的 agent status 与 topology/focus 事件。"""
    subscriptions = [
        {"type": "pane.agent_status_changed", "pane_id": pane_id}
        for pane_id in pane_ids
    ]
    subscriptions.extend(
        [
            {"type": "pane.agent_detected"},
            {"type": "tab.focused"},
            {"type": "workspace.focused"},
            {"type": "layout.updated"},
        ]
    )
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


def agent_status_change_event(
    message: dict[str, Any], pane_id: Optional[str] = None
) -> Optional[tuple[str, str]]:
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
    if pane_id is not None and actual_pane != pane_id:
        return None
    return status, actual_pane


def focused_pane_event(message: dict[str, Any]) -> Optional[str]:
    if event_name(message) not in {"pane.focused", "pane_focused"}:
        return None
    pane_id = event_data(message).get("pane_id")
    return pane_id if isinstance(pane_id, str) else None


def moved_pane_event(message: dict[str, Any]) -> Optional[tuple[str, str]]:
    if event_name(message) not in {"pane.moved", "pane_moved"}:
        return None
    data = event_data(message)
    previous = data.get("previous_pane_id")
    pane = data.get("pane")
    current = pane.get("pane_id") if isinstance(pane, dict) else None
    if isinstance(previous, str) and isinstance(current, str):
        return previous, current
    return None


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


def snapshot_payload(result: dict[str, Any]) -> dict[str, Any]:
    """解包 protocol 16 的 {type: session_snapshot, snapshot: ...}。"""
    payload = result.get("snapshot")
    if result.get("type") == "session_snapshot" and isinstance(payload, dict):
        return payload
    # 保留 direct payload 兼容，便于旧版 herdr 与测试 fixture 使用。
    return result


def snapshot(socket_path: Path) -> dict[str, Any]:
    result = one_shot_request(socket_path, "session.snapshot", {})
    return snapshot_payload(result)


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


def recover_pane_id(
    socket_path: Path, initial: dict[str, Any], terminal_pid: str
) -> Optional[str]:
    """旧 public id 失效时，对当前 snapshot pane 做一次 PID identity 解析。"""
    process_infos: list[dict[str, Any]] = []
    for pane in panes_from_snapshot(initial):
        pane_id = pane.get("pane_id")
        if not isinstance(pane_id, str):
            continue
        info = process_info_for_pane(socket_path, pane_id)
        if info is not None:
            process_infos.append(info)
    return pane_id_from_process_infos(process_infos, terminal_pid)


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


def pane_is_codex(pane: dict[str, Any]) -> bool:
    for key in ("agent", "display_agent"):
        value = pane.get(key)
        if isinstance(value, str) and value.lower().startswith("codex"):
            return True
    return False


def pane_display_name(pane: dict[str, Any]) -> str:
    """返回适合紧凑 tab title 的 pane 名称。"""
    for key in ("label", "title"):
        value = pane.get(key)
        if isinstance(value, str):
            cleaned = sanitize_title(value, limit=32)
            if cleaned:
                return cleaned
    pane_id = pane.get("pane_id")
    return sanitize_title(pane_id, limit=32) if isinstance(pane_id, str) else "pane"


def format_tab_title(panes: list[dict[str, Any]], tab_id: str) -> str:
    """格式化当前 tab 内所有 Codex pane：`🔴 api | 🟡 tests`。"""
    items: list[str] = []
    for pane in panes:
        status = pane.get("agent_status")
        if pane.get("tab_id") != tab_id or status not in STATUSES:
            continue
        if not pane_is_codex(pane):
            continue
        icon, _ = STATUSES[status]
        items.append(f"{icon} {pane_display_name(pane)}")
    return sanitize_title(" | ".join(items))


def pane_project(pane: dict[str, Any], fallback: Optional[str]) -> str:
    cwd = pane.get("foreground_cwd") or pane.get("cwd") or fallback or Path.cwd()
    return project_name(cwd)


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


def update_from_pane(
    pane: dict[str, Any], sink: TitleSink, project_fallback: Optional[str]
) -> None:
    status = pane.get("agent_status")
    if status not in STATUSES or not pane_is_codex(pane):
        sink.clear()
        return
    sink.set(format_title(status, pane_project(pane, project_fallback)))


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
    panes: dict[str, dict[str, Any]], order: list[str], tab_id: str
) -> list[dict[str, Any]]:
    result = [panes[pane_id] for pane_id in order if pane_id in panes]
    result.extend(
        pane
        for pane_id, pane in panes.items()
        if pane_id not in order and pane.get("tab_id") == tab_id
    )
    return result


def tab_view_from_snapshot(
    result: dict[str, Any],
    requested_tab_id: str,
    *,
    anchor_terminal_id: Optional[str] = None,
) -> TabView:
    """只信 fresh snapshot，并用稳定 terminal_id 解析 compact 后的 tab。"""
    tab_id = requested_tab_id
    anchor: Optional[dict[str, Any]] = None
    if anchor_terminal_id:
        anchor = next(
            (
                pane
                for pane in panes_from_snapshot(result)
                if pane.get("terminal_id") == anchor_terminal_id
            ),
            None,
        )
        if anchor is None:
            raise TargetMoved(
                f"snapshot 中没有 anchor terminal {anchor_terminal_id}"
            )
        actual_tab_id = anchor.get("tab_id")
        if not isinstance(actual_tab_id, str):
            raise BridgeError("anchor terminal 缺少 tab_id")
        tab_id = actual_tab_id

    target_panes = [
        pane for pane in panes_from_snapshot(result) if pane.get("tab_id") == tab_id
    ]
    if not target_panes:
        raise BridgeError(f"snapshot 中没有 tab {tab_id} 的 panes")

    panes = {
        pane_id: dict(pane)
        for pane in target_panes
        if isinstance((pane_id := pane.get("pane_id")), str)
    }
    if not panes:
        raise BridgeError(f"snapshot 中 tab {tab_id} 没有有效 pane_id")
    workspace_id = (
        anchor.get("workspace_id") if anchor is not None else None
    ) or target_panes[0].get("workspace_id")
    return TabView(
        tab_id=tab_id,
        panes=panes,
        order=tab_pane_order(result, tab_id),
        active=result.get("focused_tab_id") == tab_id,
        workspace_id=workspace_id if isinstance(workspace_id, str) else None,
    )


def publish_tab_title(
    panes: dict[str, dict[str, Any]],
    order: list[str],
    tab_id: str,
    sink: TitleSink,
    last_title: Optional[str],
) -> str:
    """发布变化后的聚合标题；空字符串用于清除已经失效的状态。"""
    title = format_tab_title(ordered_cached_panes(panes, order, tab_id), tab_id)
    if title != last_title:
        if title:
            delivered = sink.set(title)
        else:
            delivered = sink.clear()
        if delivered is False:
            return last_title
    return title


def run_tab_subscription(
    socket_path: Path,
    tab_id: str,
    sink: TitleSink,
    anchor_pane_id: Optional[str] = None,
    terminal_pid: Optional[str] = None,
    *,
    on_subscribed: Optional[Callable[[], None]] = None,
) -> None:
    """聚合目标 tab；status 立即处理，replay/control burst 合并后再 snapshot。"""
    initial = snapshot(socket_path)
    anchor_terminal_id: Optional[str] = None
    current_snapshot = initial
    if terminal_pid or anchor_pane_id:
        identity = resolve_anchor_identity(
            socket_path, initial, anchor_pane_id, terminal_pid
        )
        anchor_terminal_id = identity.terminal_id
        current_snapshot = identity.snapshot

    view = tab_view_from_snapshot(
        current_snapshot,
        tab_id,
        anchor_terminal_id=anchor_terminal_id,
    )
    if view.tab_id != tab_id:
        LOG.info("tab id 已变化：%s -> %s", tab_id, view.tab_id)
    tab_id = view.tab_id
    panes = view.panes
    order = view.order
    active = view.active
    target_workspace_id = view.workspace_id
    subscribed_pane_ids = frozenset(panes)
    last_title: Optional[str] = None

    def render() -> None:
        nonlocal last_title
        last_title = publish_tab_title(panes, order, tab_id, sink, last_title)

    if active:
        render()

    def reconcile() -> float:
        """把一个 control burst 折叠成一次 authoritative snapshot。"""
        nonlocal tab_id, panes, order, active, target_workspace_id
        snapshot_started_at = time.monotonic()
        current = snapshot(socket_path)
        refreshed = tab_view_from_snapshot(
            current,
            tab_id,
            anchor_terminal_id=anchor_terminal_id,
        )
        if frozenset(refreshed.panes) != subscribed_pane_ids:
            raise TargetMoved("tab pane topology changed; resubscribe required")
        if refreshed.tab_id != tab_id:
            LOG.info("tab id 已变化：%s -> %s", tab_id, refreshed.tab_id)
        tab_id = refreshed.tab_id
        panes = refreshed.panes
        order = refreshed.order
        active = refreshed.active
        target_workspace_id = refreshed.workspace_id
        if active:
            render()
        return snapshot_started_at

    sub_id = request_id("subscribe-tab")
    with JsonLineSocket(socket_path) as client:
        client.send(tab_subscription_request(list(panes), sub_id))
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
                "tab.focused",
                "tab_focused",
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
                if name in {"tab.focused", "tab_focused"}:
                    focused_tab_id = data.get("tab_id")
                    if isinstance(focused_tab_id, str) and focused_tab_id != tab_id:
                        active = False
                elif name in {"workspace.focused", "workspace_focused"}:
                    focused_workspace_id = data.get("workspace_id")
                    if (
                        isinstance(focused_workspace_id, str)
                        and focused_workspace_id != target_workspace_id
                    ):
                        active = False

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


def refresh_pane(socket_path: Path, pane_id: str) -> Optional[dict[str, Any]]:
    try:
        result = one_shot_request(socket_path, "pane.get", {"pane_id": pane_id})
    except BridgeError as error:
        LOG.debug("刷新 pane %s 失败：%s", pane_id, safe_error_text(error))
        return None
    pane = result.get("pane")
    return pane if isinstance(pane, dict) else None


def run_pane_subscription(
    socket_path: Path,
    pane_id: str,
    sink: TitleSink,
    project_fallback: Optional[str],
    terminal_pid: Optional[str] = None,
    *,
    on_subscribed: Optional[Callable[[], None]] = None,
) -> None:
    initial = snapshot(socket_path)
    pane = find_pane(initial, pane_id)
    if pane is None and terminal_pid:
        recovered_pane_id = recover_pane_id(socket_path, initial, terminal_pid)
        if recovered_pane_id:
            LOG.info(
                "pane id 已变化：%s -> %s（terminal_pid=%s）",
                pane_id,
                recovered_pane_id,
                terminal_pid,
            )
            pane_id = recovered_pane_id
            pane = find_pane(initial, pane_id)
    if pane is None:
        raise BridgeError(
            f"snapshot 中没有 pane {pane_id}，且无法通过 terminal_pid={terminal_pid} 恢复"
        )
    active = bool(pane.get("focused"))
    if active:
        update_from_pane(pane, sink, project_fallback)

    sub_id = request_id("subscribe")
    with JsonLineSocket(socket_path) as client:
        client.send(subscription_request(pane_id, sub_id))
        if client.socket is not None:
            client.socket.settimeout(None)
        event_reader = SocketEventReader(client)
        event_reader.start()
        try:
            pending = wait_for_subscription_ack(
                event_reader,
                sub_id,
                timeout=ACK_TIMEOUT_SECONDS,
            )
            if on_subscribed is not None:
                on_subscribed()
            while True:
                item = pending.popleft() if pending else event_reader.get(None)
                kind, _received_at, value = item
                if kind == "error":
                    if isinstance(value, BridgeError):
                        raise value
                    raise BridgeError(
                        f"读取 herdr event stream 失败：{safe_error_text(value)}"
                    )
                if not isinstance(value, dict):
                    continue
                message = value
                moved = moved_pane_event(message)
                if moved and moved[0] == pane_id:
                    raise TargetMoved(f"pane id changed: {moved[0]} -> {moved[1]}")

                focused = focused_pane_event(message)
                if focused is not None:
                    active = focused == pane_id
                    if active:
                        refreshed = refresh_pane(socket_path, pane_id) or pane
                        pane = refreshed
                        update_from_pane(pane, sink, project_fallback)
                    continue

                parsed = agent_status_change_event(message, pane_id)
                if parsed is not None:
                    data = event_data(message)
                    pane.update(data)
                    if active:
                        update_from_pane(pane, sink, project_fallback)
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
        description="Event-driven herdr Codex status -> Ghostty tab title bridge"
    )
    parser.add_argument("--socket", help="herdr Unix socket；默认按 herdr 规则解析")
    parser.add_argument(
        "--pane-id", default=os.environ.get("HERDR_PANE_ID"), help="目标 herdr pane id"
    )
    parser.add_argument(
        "--tab-id", default=os.environ.get("HERDR_TAB_ID"), help="目标 herdr tab id"
    )
    parser.add_argument(
        "--scope",
        choices=("pane", "tab"),
        default="tab" if os.environ.get("HERDR_TAB_ID") else "pane",
        help="pane=单 Codex；tab=当前 tab 聚合",
    )
    parser.add_argument(
        "--transport",
        choices=("osc", "herdr-client"),
        default="herdr-client" if os.environ.get("HERDR_ENV") == "1" else "osc",
    )
    parser.add_argument("--tty", help="OSC 输出 TTY，例如 /dev/ttys003")
    parser.add_argument("--terminal-pid", default=str(os.getppid()))
    parser.add_argument("--project", help="无法从 pane cwd 推导时的 project 名称/路径")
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
    if args.scope == "pane" and not args.pane_id and not args.test_title:
        raise BridgeError("pane scope 需要 --pane-id 或 HERDR_PANE_ID")
    if args.scope == "tab" and not args.tab_id and not args.test_title:
        raise BridgeError("tab scope 需要 --tab-id 或 HERDR_TAB_ID")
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
                LOG.info("连接 %s（scope=%s, pane=%s）", socket_path, args.scope, args.pane_id)
                if args.scope == "pane":
                    run_pane_subscription(
                        socket_path,
                        args.pane_id,
                        sink,
                        args.project,
                        args.terminal_pid,
                        on_subscribed=mark_subscribed,
                    )
                elif args.scope == "tab":
                    run_tab_subscription(
                        socket_path,
                        args.tab_id,
                        sink,
                        anchor_pane_id=args.pane_id,
                        terminal_pid=args.terminal_pid,
                        on_subscribed=mark_subscribed,
                    )
            except (BridgeError, OSError, TimeoutError, json.JSONDecodeError) as error:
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
