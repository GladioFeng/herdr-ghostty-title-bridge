#!/usr/bin/env python3
# 代码目的：
# 验证 Herdr Ghostty 标题插件的单 watcher 、渲染和 socket 安全边界。
#
# 代码逻辑：
# 1. 用固定 snapshot 验证 focused workspace 、 layout 顺序和名称优先级。
# 2. 用 socketpair/fake Unix server 验证单订阅、突发合并和定时重推。
# 3. 验证 socket-keyed lock 、文件权限和 manifest lifecycle 。
#
# 必需输入：
# - 仓库内 bin/herdr-ghostty-agent-title 与 herdr-plugin.toml 。
#
# 预期输出：
# - unittest 全部通过，且无需外部 Python 依赖。

from __future__ import annotations

import fcntl
import importlib.machinery
import importlib.util
import json
import os
import socket
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "bin" / "herdr-ghostty-agent-title"
loader = importlib.machinery.SourceFileLoader("bridge", str(SCRIPT))
spec = importlib.util.spec_from_loader(loader.name, loader)
bridge = importlib.util.module_from_spec(spec)
loader.exec_module(bridge)


def snapshot_fixture():
    return {
        "focused_workspace_id": "w1",
        "workspaces": [{"workspace_id": "w1", "focused": True}],
        "tabs": [
            {
                "tab_id": "backend",
                "workspace_id": "w1",
                "number": 2,
                "label": "backend",
            },
            {"tab_id": "tests", "workspace_id": "w1", "number": 1, "label": "tests"},
        ],
        "agents": [
            {
                "pane_id": "p1",
                "tab_id": "backend",
                "workspace_id": "w1",
                "agent": "codex",
                "agent_status": "blocked",
                "title": "api",
            },
            {
                "pane_id": "p2",
                "tab_id": "tests",
                "workspace_id": "w1",
                "agent": "codex",
                "agent_status": "working",
                "title": "unit",
            },
            {
                "pane_id": "p3",
                "tab_id": "backend",
                "workspace_id": "w1",
                "agent": "codex",
                "agent_status": "done",
                "title": "docs",
            },
            {
                "pane_id": "p4",
                "tab_id": "backend",
                "workspace_id": "w1",
                "agent": "codex",
                "agent_status": "unknown",
                "title": "hidden",
            },
            {
                "pane_id": "p5",
                "tab_id": "backend",
                "workspace_id": "w1",
                "agent_status": "idle",
                "title": "not-agent",
            },
        ],
        "panes": [],
        "layouts": [
            {
                "tab_id": "tests",
                "panes": [
                    {"pane_id": "shell-only", "rect": {"x": 0, "y": 0}},
                    {"pane_id": "p2", "rect": {"x": 20, "y": 0}},
                ],
            },
            {
                "tab_id": "backend",
                "panes": [
                    {"pane_id": "p3", "rect": {"x": 20, "y": 0}},
                    {"pane_id": "p1", "rect": {"x": 0, "y": 0}},
                ],
            },
        ],
    }


def compact_agents_fixture():
    return [
        {"workspace_id": "w1", "agent_status": "blocked"},
        {"workspace_id": "w1", "agent_status": "working"},
        {"workspace_id": "w2", "agent_status": "working"},
        {"workspace_id": "w2", "agent_status": "done"},
        {"workspace_id": "w2", "agent_status": "idle"},
        {"workspace_id": "w2", "agent_status": "unknown"},
    ]


def make_watcher(compact=False):
    value = "1" if compact else "0"
    with mock.patch.dict(os.environ, {"HERDR_GHOSTTY_TITLE_COMPACT": value}):
        return bridge.Watcher(Path("/tmp/not-used"), log=lambda *_: None)


class RecordingSink:
    def __init__(self, delivered=True):
        self.delivered = delivered
        self.calls = []

    def set(self, title):
        self.calls.append(("set", title))
        return self.delivered

    def clear(self):
        self.calls.append(("clear", None))
        return self.delivered


class BridgeTests(unittest.TestCase):
    def test_detailed_title_uses_tab_and_layout_order(self):
        self.assertEqual(
            bridge.render_snapshot(snapshot_fixture()),
            "🟡 tests/unit | 🔴 backend/api | 🔵 backend/docs",
        )

    def test_focused_workspace_fallbacks_and_empty_clear(self):
        data = snapshot_fixture()
        data["focused_workspace_id"] = None
        self.assertEqual(bridge.focused_workspace_id(data), "w1")
        data["workspaces"] = []
        data["focused_tab_id"] = "tests"
        self.assertEqual(bridge.focused_workspace_id(data), "w1")
        data["tabs"] = []
        data["focused_tab_id"] = None
        data["focused_pane_id"] = "p1"
        self.assertEqual(bridge.focused_workspace_id(data), "w1")
        data["agents"] = []
        data["panes"] = []
        self.assertEqual(bridge.render_snapshot(data), "")

    def test_compact_title_counts_all_workspaces(self):
        self.assertEqual(
            bridge.render_compact(compact_agents_fixture(), "host"),
            "host 🔴 1 🔵 1 🟡 2 🟢 1",
        )
        self.assertEqual(bridge.render_compact([], "host"), "host")
        self.assertEqual(
            bridge.render_compact([{"agent_status": "unknown"}], "host"),
            "host",
        )

    def test_compact_requires_exact_env_value(self):
        for value, expected in (("1", True), ("0", False), ("true", False)):
            with (
                self.subTest(value=value),
                mock.patch.dict(os.environ, {"HERDR_GHOSTTY_TITLE_COMPACT": value}),
            ):
                self.assertIs(bridge.compact_enabled(), expected)
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(bridge.compact_enabled())

    def test_name_priority_and_spinner_filter(self):
        cache = mock.Mock()
        live = set()
        base = {
            "pane_id": "p1",
            "title": "title",
            "terminal_title_stripped": "thread | Ready",
            "label": "label",
            "name": "agent-name",
            "cwd": "/tmp/repo",
        }
        self.assertEqual(bridge.pane_display_name(base, cache, live), "title")
        base["title"] = ""
        self.assertEqual(bridge.pane_display_name(base, cache, live), "thread")
        base["terminal_title_stripped"] = "thread ⠧ Working | main"
        self.assertEqual(bridge.pane_display_name(base, cache, live), "thread")
        base["terminal_title_stripped"] = str(__import__("uuid").uuid4())
        self.assertEqual(bridge.pane_display_name(base, cache, live), "label")
        base["label"] = ""
        self.assertEqual(bridge.pane_display_name(base, cache, live), "agent-name")
        base["terminal_title_stripped"] = " [herdr-title]: ~/code/repo"
        self.assertEqual(bridge.pane_display_name(base, cache, live), "agent-name")

    def test_git_cache_avoids_repeated_subprocess(self):
        with tempfile.TemporaryDirectory() as directory:
            subprocess.run(["git", "init", "-q", directory], check=True)
            real_run = subprocess.run
            cache = bridge.GitNameCache()
            with mock.patch.object(
                bridge.subprocess, "run", side_effect=real_run
            ) as run:
                first = cache.get(directory)
                second = cache.get(directory)
            self.assertEqual(first, second)
            self.assertEqual(run.call_count, 1)

    def test_sanitize_controls_and_limit(self):
        self.assertEqual(bridge.sanitize_title("a\n\x1b]0;bad\tb", 5), "a ]0;")
        self.assertLessEqual(len(bridge.render_snapshot(snapshot_fixture())), 200)

    def test_publish_clear_and_no_foreground_retry(self):
        watcher = make_watcher()
        sink = RecordingSink(delivered=False)
        watcher.sink = sink
        with mock.patch.object(
            bridge, "session_snapshot", return_value=snapshot_fixture()
        ):
            watcher.refresh()
            watcher.refresh()
        self.assertEqual(len(sink.calls), 2)
        self.assertIsNone(watcher.last_title)
        sink.delivered = True
        with mock.patch.object(
            bridge, "session_snapshot", return_value={"focused_workspace_id": None}
        ):
            watcher.refresh()
        self.assertEqual(sink.calls[-1][0], "clear")

    def test_compact_refresh_skips_snapshot_and_git(self):
        watcher = make_watcher(compact=True)
        watcher.compact_label = "host"
        watcher.sink = RecordingSink()
        with (
            mock.patch.object(
                bridge, "agent_list", return_value=compact_agents_fixture()
            ) as listed,
            mock.patch.object(bridge, "session_snapshot") as snapshotted,
            mock.patch.object(bridge.subprocess, "run") as git_run,
        ):
            watcher.refresh()
        listed.assert_called_once_with(Path("/tmp/not-used"))
        snapshotted.assert_not_called()
        git_run.assert_not_called()
        self.assertIsNone(watcher.git_cache)
        self.assertEqual(
            watcher.sink.calls,
            [("set", "host 🔴 1 🔵 1 🟡 2 🟢 1")],
        )

    def test_single_lock_per_socket_and_private_modes(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.dict(os.environ, {"HERDR_PLUGIN_STATE_DIR": directory}),
        ):
            first = bridge.acquire_lock(Path("/tmp/a.sock"))
            self.assertIsNotNone(first)
            self.assertIsNone(bridge.acquire_lock(Path("/tmp/a.sock")))
            second = bridge.acquire_lock(Path("/tmp/b.sock"))
            self.assertIsNotNone(second)
            self.assertEqual(os.stat(directory).st_mode & 0o777, 0o700)
            self.assertEqual(
                os.stat(bridge.state_path("lock", Path("/tmp/a.sock"))).st_mode & 0o777,
                0o600,
            )
            for fd in (first, second):
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)

    def test_socket_validation_accepts_private_and_rejects_file(self):
        with tempfile.TemporaryDirectory() as directory:
            os.chmod(directory, 0o700)
            path = Path(directory) / "herdr.sock"
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(str(path))
            os.chmod(path, 0o600)
            try:
                bridge.validate_socket_path(path)
                os.chmod(path, 0o666)
                with self.assertRaises(bridge.BridgeError):
                    bridge.validate_socket_path(path)
            finally:
                server.close()
            path.unlink()
            path.write_text("not a socket")
            with self.assertRaises(bridge.BridgeError):
                bridge.validate_socket_path(path)

    def test_subscription_is_single_and_preserves_buffered_event(self):
        for subscriptions in (
            bridge.DETAILED_SUBSCRIPTIONS,
            bridge.COMPACT_SUBSCRIPTIONS,
        ):
            with (
                self.subTest(subscriptions=subscriptions),
                tempfile.TemporaryDirectory() as directory,
            ):
                os.chmod(directory, 0o700)
                path = Path(directory) / "herdr.sock"
                ready = threading.Event()
                seen = []

                def serve():
                    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    server.bind(str(path))
                    os.chmod(path, 0o600)
                    server.listen(1)
                    ready.set()
                    client, _ = server.accept()
                    request = json.loads(client.makefile("rb").readline())
                    seen.append(request)
                    ack = {
                        "id": request["id"],
                        "result": {"type": "subscription_started"},
                    }
                    event = {
                        "event": "pane_updated",
                        "data": {"type": "pane_updated"},
                    }
                    client.sendall(
                        json.dumps(event).encode()
                        + b"\n"
                        + json.dumps(ack).encode()
                        + b"\n"
                    )
                    client.close()
                    server.close()

                thread = threading.Thread(target=serve)
                thread.start()
                ready.wait(1)
                client, buffered = bridge.open_subscription(path, subscriptions)
                client.close()
                thread.join(1)
                self.assertEqual(seen[0]["method"], "events.subscribe")
                self.assertEqual(
                    [item["type"] for item in seen[0]["params"]["subscriptions"]],
                    list(subscriptions),
                )
                self.assertIn(b"pane_updated", buffered)

    def test_event_burst_refreshes_once(self):
        reader, writer = socket.socketpair()
        try:
            watcher = make_watcher()

            def refreshed(force=False):
                watcher.stopping = True

            watcher.refresh = mock.Mock(side_effect=refreshed)
            payload = b"".join(
                json.dumps({"event": "pane_updated"}).encode() + b"\n"
                for _ in range(100)
            )
            writer.sendall(payload)
            watcher._pump(reader)
            watcher.refresh.assert_called_once_with()
        finally:
            reader.close()
            writer.close()

    def test_compact_event_burst_skips_json_decode(self):
        reader, writer = socket.socketpair()
        try:
            watcher = make_watcher(compact=True)

            def refreshed(force=False):
                watcher.stopping = True

            watcher.refresh = mock.Mock(side_effect=refreshed)
            payload = b"".join(b'{"event":"pane_updated"}\n' for _ in range(100))
            writer.sendall(payload)
            with mock.patch.object(
                bridge.json, "loads", side_effect=AssertionError("decoded event")
            ):
                watcher._pump(reader)
            watcher.refresh.assert_called_once_with()
        finally:
            reader.close()
            writer.close()

    def test_reconcile_force_repushes_without_events(self):
        reader, writer = socket.socketpair()
        try:
            watcher = make_watcher()

            def refreshed(force=False):
                watcher.stopping = True

            watcher.refresh = mock.Mock(side_effect=refreshed)
            with mock.patch.object(bridge, "RECONCILE_SECONDS", 0.01):
                watcher._pump(reader)
            watcher.refresh.assert_called_once_with(force=True)
        finally:
            reader.close()
            writer.close()

    def test_manifest_has_one_watcher_lifecycle(self):
        text = (ROOT / "herdr-plugin.toml").read_text()
        self.assertIn('id = "ghostty-agent-title"', text)
        self.assertIn('version = "0.2.0"', text)
        self.assertEqual(text.count("[[startup]]"), 1)
        self.assertEqual(text.count("[[actions]]"), 5)
        self.assertIn(
            'command = ["python3", "bin/herdr-ghostty-agent-title", "restart"]',
            text,
        )
        self.assertIn(
            'command = ["python3", "bin/herdr-ghostty-agent-title", "ensure"]', text
        )
        for legacy in (
            "HERDR_PANE_ID",
            "HERDR_TAB_ID",
            "terminal-pid",
            "pane.process_info",
        ):
            self.assertNotIn(legacy, (SCRIPT.read_text() + text))


if __name__ == "__main__":
    unittest.main()
