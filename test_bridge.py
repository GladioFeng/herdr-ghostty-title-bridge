#!/usr/bin/env python3
# 代码目的：
# 验证 herdr → Ghostty title bridge 的状态格式化、socket 事件和 fish 启动配置。
#
# 代码逻辑：
# 1. 从仓库内加载 bridge 主程序与 fish 配置。
# 2. 用 fake Unix socket 验证 event/replay 正确性、API 放大倍数与安全边界。
# 3. 输出 unittest 结果，供 macOS 与 nvidia 使用相同命令复现。
#
# 必需输入：
# - 同目录的 herdr-ghostty-title-bridge.py。
# - 仓库内 .config/fish/conf.d/herdr-ghostty-title-bridge.fish。
#
# 预期输出：
# - 所有测试通过并输出 OK；失败时指出不符合预期的行为。

"""herdr Ghostty title bridge 的标准库单元测试与 fake-socket 集成测试。"""

from contextlib import redirect_stderr
import importlib.util
import io
import json
import os
from pathlib import Path
import pty
import select
import socket
import stat
import tempfile
import threading
import unittest
from unittest import mock


HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
SCRIPT = HERE / "herdr-ghostty-title-bridge.py"
FISH_CONFIG = REPO_ROOT / ".config/fish/conf.d/herdr-ghostty-title-bridge.fish"
INSTALL_CONFIG = REPO_ROOT / "install.conf.yaml"


def load_bridge():
    spec = importlib.util.spec_from_file_location("herdr_ghostty_bridge", SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载 {SCRIPT}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RecordingSink:
    def __init__(self):
        self.titles = []

    def set(self, title):
        self.titles.append(title)

    def clear(self):
        return self.set("")


class BridgeTests(unittest.TestCase):
    def test_dotbot_link_matches_fish_executable(self):
        install_config = INSTALL_CONFIG.read_text(encoding="utf-8")
        fish_config = FISH_CONFIG.read_text(encoding="utf-8")
        self.assertIn(
            "~/.local/bin/herdr-ghostty-title-bridge.py: "
            "scripts/herdr-ghostty-title-bridge/herdr-ghostty-title-bridge.py",
            install_config,
        )
        self.assertIn(
            '$HOME/.local/bin/herdr-ghostty-title-bridge.py',
            fish_config,
        )

    def test_cli_rejects_removed_focused_scope(self):
        bridge = load_bridge()
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                bridge.parse_args(["--scope", "focused"])

    def test_fish_config_checks_recorded_bridge_pid_liveness(self):
        config = FISH_CONFIG.read_text(encoding="utf-8")
        self.assertIn(
            "__HERDR_GHOSTTY_TITLE_BRIDGE_PID",
            config,
            "fish 配置只记录 pane marker，bridge 退出后无法重新 source 启动",
        )
        self.assertIn("kill -0", config, "fish 配置没有验证已记录 PID 是否仍存活")

    def test_fish_config_allows_remote_managed_pane_without_term_program(self):
        config = FISH_CONFIG.read_text(encoding="utf-8")
        self.assertNotIn(
            'test "$TERM_PROGRAM" = ghostty',
            config,
            "herdr --remote 的远端 pane 没有 TERM_PROGRAM，当前条件会跳过 bridge",
        )

    def test_fish_config_uses_linux_state_directory_for_remote_logs(self):
        config = FISH_CONFIG.read_text(encoding="utf-8")
        self.assertIn(
            "XDG_STATE_HOME",
            config,
            "remote Linux 不应把 bridge 日志写到 macOS 的 ~/Library/Logs",
        )

    def test_fish_config_starts_tab_aggregation_scope(self):
        config = FISH_CONFIG.read_text(encoding="utf-8")
        self.assertIn("--scope tab", config)
        self.assertIn("--tab-id", config)
        self.assertIn("HERDR_TAB_ID", config)

    def test_fish_config_exposes_safe_restart_command(self):
        config = FISH_CONFIG.read_text(encoding="utf-8")
        self.assertIn("function herdr-title-restart", config)
        self.assertIn('command ps -p "$old_pid" -o command=', config)
        self.assertIn(
            'source "$HOME/.config/fish/conf.d/herdr-ghostty-title-bridge.fish"',
            config,
        )

    def test_status_titles_match_requested_labels(self):
        bridge = load_bridge()
        expected = {
            "working": "🟡 Codex Working | demo",
            "blocked": "🔴 Codex Blocked | demo",
            "done": "🔵 Codex Done | demo",
            "idle": "🟢 Codex Idle | demo",
        }
        self.assertEqual(
            {state: bridge.format_title(state, "demo") for state in expected},
            expected,
        )

    def test_tab_title_aggregates_codex_status_with_pane_labels(self):
        bridge = load_bridge()
        panes = [
            {
                "pane_id": "w1:p1",
                "tab_id": "w1:t1",
                "label": "api",
                "agent": "codex",
                "agent_status": "blocked",
            },
            {
                "pane_id": "w1:p2",
                "tab_id": "w1:t1",
                "label": "tests",
                "agent": "codex",
                "agent_status": "working",
            },
            {
                "pane_id": "w1:p3",
                "tab_id": "w1:t1",
                "label": "docs",
                "agent": "codex",
                "agent_status": "done",
            },
            {
                "pane_id": "w1:p4",
                "tab_id": "w1:t1",
                "label": "claude",
                "agent": "claude",
                "agent_status": "working",
            },
            {
                "pane_id": "w1:p5",
                "tab_id": "w1:t2",
                "label": "other-tab",
                "agent": "codex",
                "agent_status": "idle",
            },
        ]
        self.assertEqual(
            bridge.format_tab_title(panes, "w1:t1"),
            "🔴 api | 🟡 tests | 🔵 docs",
        )

    def test_tab_title_is_cleared_when_last_codex_status_disappears(self):
        bridge = load_bridge()
        pane = {
            "pane_id": "w1:p1",
            "tab_id": "w1:t1",
            "label": "api",
            "agent": "codex",
            "agent_status": "blocked",
        }

        sink = RecordingSink()
        last_title = bridge.publish_tab_title(
            {"w1:p1": pane}, ["w1:p1"], "w1:t1", sink, None
        )
        pane["agent_status"] = "unknown"
        last_title = bridge.publish_tab_title(
            {"w1:p1": pane}, ["w1:p1"], "w1:t1", sink, last_title
        )
        self.assertEqual(last_title, "")
        self.assertEqual(sink.titles, ["🔴 api", ""])

    def test_failed_title_delivery_is_not_cached(self):
        bridge = load_bridge()
        pane = {
            "pane_id": "w1:p1",
            "tab_id": "w1:t1",
            "label": "api",
            "agent": "codex",
            "agent_status": "working",
        }

        class RejectingSink(bridge.TitleSink):
            def set(self, _title):
                return False

        last_title = bridge.publish_tab_title(
            {"w1:p1": pane}, ["w1:p1"], "w1:t1", RejectingSink(), None
        )
        self.assertIsNone(
            last_title,
            "no_foreground_client 等未交付结果不应写入标题去重缓存",
        )

    def test_herdr_title_sink_clear_uses_clear_api(self):
        bridge = load_bridge()
        with tempfile.TemporaryDirectory() as tmp:
            socket_path = Path(tmp) / "herdr.sock"
            ready = threading.Event()
            requests = []

            def server():
                listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                listener.bind(str(socket_path))
                os.chmod(socket_path, 0o600)
                listener.listen(1)
                ready.set()
                with listener:
                    connection, _ = listener.accept()
                    with connection, connection.makefile("rb") as reader:
                        request = json.loads(reader.readline())
                        requests.append(request)
                        response = {
                            "id": request["id"],
                            "result": {
                                "type": "client_window_title",
                                "changed": True,
                                "reason": "cleared",
                            },
                        }
                        connection.sendall((json.dumps(response) + "\n").encode())

            thread = threading.Thread(target=server, daemon=True)
            thread.start()
            self.assertTrue(ready.wait(2), "fake herdr socket 未就绪")
            bridge.HerdrClientTitleSink(socket_path).clear()
            thread.join(2)
            self.assertFalse(thread.is_alive(), "fake herdr server 未正常退出")

        self.assertEqual(requests[0]["method"], "client.window_title.clear")
        self.assertEqual(requests[0]["params"], {})

    def test_herdr_title_sink_validates_delivery_reason(self):
        bridge = load_bridge()
        sink = bridge.HerdrClientTitleSink(Path("/tmp/fake-herdr.sock"))

        with mock.patch.object(
            bridge,
            "one_shot_request",
            return_value={"reason": "set", "changed": False},
        ):
            self.assertTrue(sink.set("same title"))

        with mock.patch.object(
            bridge,
            "one_shot_request",
            return_value={"reason": "cleared", "changed": False},
        ):
            self.assertTrue(sink.clear())

        with mock.patch.object(
            bridge,
            "one_shot_request",
            return_value={"reason": "no_foreground_client", "changed": False},
        ):
            self.assertFalse(sink.set("not delivered"))

        with mock.patch.object(
            bridge,
            "one_shot_request",
            return_value={"reason": "unexpected", "changed": False},
        ):
            with self.assertRaises(bridge.BridgeError):
                sink.set("bad response")

    def test_tab_subscription_watches_every_pane_status(self):
        bridge = load_bridge()
        request = bridge.tab_subscription_request(
            ["w1:p1", "w1:p2", "w1:p3"], "sub-tab"
        )
        subscriptions = request["params"]["subscriptions"]
        for pane_id in ("w1:p1", "w1:p2", "w1:p3"):
            self.assertIn(
                {"type": "pane.agent_status_changed", "pane_id": pane_id},
                subscriptions,
            )
        self.assertIn({"type": "tab.focused"}, subscriptions)
        self.assertIn({"type": "layout.updated"}, subscriptions)
        self.assertNotIn({"type": "pane.created"}, subscriptions)
        self.assertNotIn({"type": "pane.closed"}, subscriptions)
        self.assertNotIn({"type": "pane.moved"}, subscriptions)

    def test_osc_title_strips_control_characters(self):
        bridge = load_bridge()
        self.assertEqual(
            bridge.osc_title_bytes("ok\x07\x1b]2;bad\nname"),
            b"\x1b]0;ok]2;bad name\x07",
        )

    def test_json_frame_over_one_mib_is_rejected(self):
        bridge = load_bridge()
        limit = getattr(bridge, "MAX_JSON_FRAME_BYTES", 1024 * 1024)
        client = bridge.JsonLineSocket(Path("/tmp/not-connected.sock"))
        client.reader = io.BytesIO(b"x" * (limit + 1) + b"\n")

        with self.assertRaises(bridge.BridgeError) as caught:
            next(client.messages())

        self.assertIn("frame", str(caught.exception).lower())
        self.assertIn(str(limit), str(caught.exception))

    def test_ack_deadline_is_not_extended_by_unrelated_events(self):
        bridge = load_bridge()
        class FakeReader:
            def __init__(self):
                self.timeouts = []

            def get(self, timeout):
                self.timeouts.append(timeout)
                return ("message", 0.0, {"event": "layout_updated", "data": {}})

        reader = FakeReader()
        ticks = iter((100.0, 100.0, 102.0, 104.0, 105.0))
        with self.assertRaises(bridge.BridgeError) as caught:
            bridge.wait_for_subscription_ack(
                reader,
                "sub-id",
                timeout=5.0,
                clock=lambda: next(ticks),
            )

        self.assertIn("ACK", str(caught.exception))
        self.assertEqual(reader.timeouts, [5.0, 3.0, 1.0])

    def test_reader_always_enqueues_terminal_error_when_queue_is_exactly_full(self):
        bridge = load_bridge()

        class FullThenErrorClient:
            socket = None

            def messages(self):
                for index in range(bridge.EVENT_QUEUE_CAPACITY):
                    yield {"event": "layout_updated", "data": {"index": index}}
                raise bridge.BridgeError("stream ended")

        reader = bridge.SocketEventReader(FullThenErrorClient())
        reader.start()
        reader.thread.join(2)
        self.assertFalse(reader.thread.is_alive())
        queued = []
        while True:
            try:
                queued.append(reader.inbox.get_nowait())
            except bridge.queue.Empty:
                break
        self.assertTrue(
            any(kind == "error" for kind, _received_at, _value in queued),
            "queue 恰好满时 EOF/error 被丢弃，consumer 会永久阻塞",
        )

    def test_pre_ack_pending_events_are_bounded(self):
        bridge = load_bridge()

        class EndlessReader:
            def __init__(self):
                self.calls = 0

            def get(self, timeout):
                del timeout
                self.calls += 1
                if self.calls > bridge.EVENT_QUEUE_CAPACITY + 1:
                    raise AssertionError("pending 没有限制，测试将无限读取")
                return (
                    "message",
                    0.0,
                    {"event": "layout_updated", "data": {"index": self.calls}},
                )

        with self.assertRaises(bridge.BridgeError) as caught:
            bridge.wait_for_subscription_ack(
                EndlessReader(),
                "never-acked",
                timeout=5.0,
                clock=lambda: 0.0,
            )

        self.assertIn("ACK 前事件", str(caught.exception))

    def test_private_owned_unix_socket_is_accepted(self):
        bridge = load_bridge()
        with tempfile.TemporaryDirectory() as tmp:
            socket_path = Path(tmp) / "herdr.sock"
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                listener.bind(str(socket_path))
                os.chmod(socket_path, 0o600)
                metadata = bridge.validate_socket_path(socket_path)
            finally:
                listener.close()

        self.assertTrue(stat.S_ISSOCK(metadata.st_mode))

    def test_socket_rejects_symlink_regular_file_and_public_mode(self):
        bridge = load_bridge()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            regular = root / "regular"
            regular.write_text("not a socket", encoding="utf-8")
            link = root / "link.sock"
            link.symlink_to(regular)
            for candidate in (regular, link):
                with self.assertRaises(bridge.BridgeError):
                    bridge.validate_socket_path(candidate)

            socket_path = root / "public.sock"
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                listener.bind(str(socket_path))
                os.chmod(socket_path, 0o666)
                with self.assertRaises(bridge.BridgeError):
                    bridge.validate_socket_path(socket_path)
            finally:
                listener.close()

    def test_socket_rejects_foreign_owner_and_writable_parent(self):
        bridge = load_bridge()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            socket_path = root / "herdr.sock"
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                listener.bind(str(socket_path))
                os.chmod(socket_path, 0o600)
                with mock.patch.object(bridge.os, "geteuid", return_value=os.geteuid() + 1):
                    with self.assertRaises(bridge.BridgeError):
                        bridge.validate_socket_path(socket_path)

                os.chmod(root, 0o777)
                with self.assertRaises(bridge.BridgeError):
                    bridge.validate_socket_path(socket_path)
            finally:
                listener.close()

    def test_socket_connect_rejects_inode_replacement(self):
        bridge = load_bridge()
        before = mock.Mock(st_dev=1, st_ino=10)
        after = mock.Mock(st_dev=1, st_ino=11)

        class FakeSocket:
            def __init__(self):
                self.closed = False

            def settimeout(self, _timeout):
                pass

            def connect(self, _path):
                pass

            def close(self):
                self.closed = True

            def makefile(self, _mode):
                raise AssertionError("inode 改变后不应创建 reader")

        fake_socket = FakeSocket()
        with mock.patch.object(
            bridge, "validate_socket_path", side_effect=[before, after]
        ) as validate, mock.patch.object(
            bridge.socket, "socket", return_value=fake_socket
        ):
            with self.assertRaises(bridge.BridgeError):
                bridge.JsonLineSocket(Path("/tmp/herdr.sock")).__enter__()

        self.assertEqual(validate.call_count, 2)
        self.assertTrue(fake_socket.closed)

    def test_osc_sink_rejects_regular_file_without_modifying_it(self):
        bridge = load_bridge()
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "not-a-tty"
            target.write_bytes(b"sentinel")
            with self.assertRaises(bridge.BridgeError):
                bridge.OscTitleSink(str(target)).set("unsafe")
            self.assertEqual(target.read_bytes(), b"sentinel")

    def test_osc_sink_accepts_pty_and_rejects_pty_symlink(self):
        bridge = load_bridge()
        master_fd, slave_fd = pty.openpty()
        try:
            tty_path = os.ttyname(slave_fd)
            expected = bridge.osc_title_bytes("safe")
            self.assertTrue(bridge.OscTitleSink(tty_path).set("safe"))
            readable, _, _ = select.select([master_fd], [], [], 1.0)
            self.assertTrue(readable, "PTY master 没有收到 OSC title")
            self.assertEqual(os.read(master_fd, len(expected)), expected)

            with tempfile.TemporaryDirectory() as tmp:
                link = Path(tmp) / "tty-link"
                link.symlink_to(tty_path)
                with self.assertRaises(bridge.BridgeError):
                    bridge.OscTitleSink(str(link)).set("unsafe")
        finally:
            os.close(slave_fd)
            os.close(master_fd)

    def test_error_text_is_bounded_and_single_line(self):
        bridge = load_bridge()
        rendered = bridge.safe_error_text({"message": "x\nINJECT\r" + "a" * 2000})
        self.assertLessEqual(len(rendered), 512)
        self.assertNotIn("\n", rendered)
        self.assertNotIn("\r", rendered)

    def test_repo_name_uses_nearest_git_root(self):
        bridge = load_bridge()
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "sample-repo"
            nested = repo / "src" / "pkg"
            nested.mkdir(parents=True)
            (repo / ".git").mkdir()
            self.assertEqual(bridge.project_name(nested), "sample-repo")

    def test_linux_lock_directory_uses_xdg_runtime_directory(self):
        bridge = load_bridge()
        self.assertEqual(
            bridge.instance_lock_directory(
                environ={"XDG_RUNTIME_DIR": "/run/user/1000"},
                home=Path("/home/tester"),
                system="Linux",
            ),
            Path("/run/user/1000/herdr-ghostty-title-bridge"),
        )

    def test_lock_migrates_permissions_and_remains_exclusive(self):
        bridge = load_bridge()
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            lock_dir.mkdir(mode=0o755)
            lock_path = lock_dir / "1234-w1_p1.lock"
            lock_path.touch(mode=0o644)
            os.chmod(lock_dir, 0o755)
            os.chmod(lock_path, 0o644)

            with mock.patch.object(
                bridge, "instance_lock_directory", return_value=lock_dir
            ):
                first = bridge.acquire_instance_lock("1234", "w1:p1")
                try:
                    self.assertEqual(stat.S_IMODE(lock_dir.stat().st_mode), 0o700)
                    self.assertEqual(stat.S_IMODE(lock_path.stat().st_mode), 0o600)
                    with self.assertRaises(bridge.BridgeError):
                        bridge.acquire_instance_lock("1234", "w1:p1")
                finally:
                    first.close()
                third = bridge.acquire_instance_lock("1234", "w1:p1")
                third.close()

    def test_lock_rejects_symlink_without_touching_target(self):
        bridge = load_bridge()
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            lock_dir.mkdir(mode=0o700)
            target = Path(tmp) / "sentinel"
            target.write_bytes(b"unchanged")
            target_mode = stat.S_IMODE(target.stat().st_mode)
            (lock_dir / "1234-w1_p1.lock").symlink_to(target)

            with mock.patch.object(
                bridge, "instance_lock_directory", return_value=lock_dir
            ):
                with self.assertRaises(bridge.BridgeError):
                    bridge.acquire_instance_lock("1234", "w1:p1")

            self.assertEqual(target.read_bytes(), b"unchanged")
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), target_mode)

    def test_fish_log_path_and_permissions_are_hardened(self):
        config = FISH_CONFIG.read_text(encoding="utf-8")
        self.assertIn("string replace -ar '[^A-Za-z0-9_.-]' '_'", config)
        self.assertIn("umask 077", config)
        self.assertIn('chmod 700 "$bridge_log_dir"', config)
        self.assertIn('chmod 600 "$bridge_log"', config)

    def test_subscription_is_scoped_to_one_pane(self):
        bridge = load_bridge()
        request = bridge.subscription_request("w5:p1", "sub-test")
        self.assertEqual(request["method"], "events.subscribe")
        self.assertIn(
            {
                "type": "pane.agent_status_changed",
                "pane_id": "w5:p1",
            },
            request["params"]["subscriptions"],
        )
        self.assertIn(
            {"type": "pane.focused"},
            request["params"]["subscriptions"],
        )

    def test_protocol_16_session_snapshot_wrapper_is_unwrapped(self):
        bridge = load_bridge()
        result = {
            "type": "session_snapshot",
            "snapshot": {
                "protocol": 16,
                "panes": [{"pane_id": "w6:p1"}],
            },
        }
        self.assertEqual(
            bridge.snapshot_payload(result)["panes"],
            [{"pane_id": "w6:p1"}],
        )

    def test_stale_pane_id_can_be_recovered_from_shell_pid(self):
        bridge = load_bridge()
        process_infos = [
            {"pane_id": "w1:p1", "shell_pid": 4321, "foreground_processes": []},
            {
                "pane_id": "w1:p2",
                "shell_pid": 8765,
                "foreground_processes": [{"pid": 9999, "name": "codex"}],
            },
        ]
        self.assertEqual(
            bridge.pane_id_from_process_infos(process_infos, "8765"),
            "w1:p2",
        )

    def test_recover_pane_id_queries_process_info_once_per_snapshot_pane(self):
        bridge = load_bridge()
        with tempfile.TemporaryDirectory() as tmp:
            socket_path = Path(tmp) / "herdr.sock"
            ready = threading.Event()
            received_methods = []

            def server():
                listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                listener.bind(str(socket_path))
                os.chmod(socket_path, 0o600)
                listener.listen(1)
                ready.set()
                with listener:
                    connection, _ = listener.accept()
                    with connection, connection.makefile("rb") as reader:
                        request = json.loads(reader.readline())
                        received_methods.append(request["method"])
                        response = {
                            "id": request["id"],
                            "result": {
                                "type": "pane_process_info",
                                "process_info": {
                                    "pane_id": "w1:p1",
                                    "shell_pid": 8765,
                                    "foreground_processes": [],
                                },
                            },
                        }
                        connection.sendall((json.dumps(response) + "\n").encode())

            thread = threading.Thread(target=server, daemon=True)
            thread.start()
            self.assertTrue(ready.wait(2), "fake herdr socket 未就绪")
            initial = {"panes": [{"pane_id": "w1:p1"}]}
            self.assertEqual(
                bridge.recover_pane_id(socket_path, initial, "8765"),
                "w1:p1",
            )
            thread.join(2)
            self.assertEqual(received_methods, ["pane.process_info"])

    def test_tab_scope_validates_anchor_pid_before_reused_tab_id(self):
        bridge = load_bridge()

        with tempfile.TemporaryDirectory() as tmp:
            socket_path = Path(tmp) / "herdr.sock"
            ready = threading.Event()
            received_methods = []
            subscriptions = []

            def server():
                listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                listener.bind(str(socket_path))
                os.chmod(socket_path, 0o600)
                listener.listen(4)
                ready.set()
                snapshot_panes = [
                    {
                        "pane_id": "w1:p1",
                        "terminal_id": "term-wrong",
                        "tab_id": "w1:t1",
                        "label": "wrong",
                        "agent": "codex",
                        "agent_status": "blocked",
                    },
                    {
                        "pane_id": "w1:p2",
                        "terminal_id": "term-actual",
                        "tab_id": "w1:t2",
                        "label": "actual",
                        "agent": "codex",
                        "agent_status": "working",
                    },
                ]
                shell_pids = {"w1:p1": 1111, "w1:p2": 8765}
                with listener:
                    connection, _ = listener.accept()
                    with connection, connection.makefile("rb") as reader:
                        request = json.loads(reader.readline())
                        received_methods.append(request["method"])
                        response = {
                            "id": request["id"],
                            "result": {
                                "type": "session_snapshot",
                                "snapshot": {
                                    "version": "0.7.3",
                                    "protocol": 16,
                                    "focused_tab_id": "w1:t2",
                                    "panes": snapshot_panes,
                                    "tabs": [],
                                    "layouts": [],
                                    "agents": [],
                                    "workspaces": [],
                                },
                            },
                        }
                        connection.sendall((json.dumps(response) + "\n").encode())

                    while True:
                        connection, _ = listener.accept()
                        with connection, connection.makefile("rb") as reader:
                            request = json.loads(reader.readline())
                            method = request["method"]
                            received_methods.append(method)
                            if method == "pane.process_info":
                                pane_id = request["params"]["pane_id"]
                                result = {
                                    "type": "pane_process_info",
                                    "process_info": {
                                        "pane_id": pane_id,
                                        "shell_pid": shell_pids[pane_id],
                                        "foreground_processes": [],
                                    },
                                }
                            elif method == "session.snapshot":
                                result = {
                                    "type": "session_snapshot",
                                    "snapshot": {
                                        "version": "0.7.3",
                                        "protocol": 16,
                                        "focused_tab_id": "w1:t2",
                                        "panes": snapshot_panes,
                                        "tabs": [],
                                        "layouts": [],
                                        "agents": [],
                                        "workspaces": [],
                                    },
                                }
                            elif method == "events.subscribe":
                                subscriptions.extend(
                                    request["params"]["subscriptions"]
                                )
                                result = {"type": "events_subscribed"}
                            else:
                                return
                            connection.sendall(
                                (
                                    json.dumps({"id": request["id"], "result": result})
                                    + "\n"
                                ).encode()
                            )
                            if method == "events.subscribe":
                                return

            thread = threading.Thread(target=server, daemon=True)
            thread.start()
            self.assertTrue(ready.wait(2), "fake herdr socket 未就绪")
            sink = RecordingSink()
            with self.assertRaises(bridge.BridgeError):
                bridge.run_tab_subscription(
                    socket_path,
                    "w1:t1",
                    sink,
                    anchor_pane_id="w1:p1",
                    terminal_pid="8765",
                )
            thread.join(2)
            self.assertFalse(thread.is_alive(), "fake herdr server 未正常退出")

        self.assertEqual(
            received_methods,
            [
                "session.snapshot",
                "pane.process_info",
                "pane.process_info",
                "session.snapshot",
                "pane.process_info",
                "session.snapshot",
                "events.subscribe",
            ],
        )
        self.assertIn(
            {"type": "pane.agent_status_changed", "pane_id": "w1:p2"},
            subscriptions,
        )
        self.assertNotIn(
            {"type": "pane.agent_status_changed", "pane_id": "w1:p1"},
            subscriptions,
        )
        self.assertEqual(sink.titles, ["🟡 actual"])

    def test_live_tab_compaction_uses_cached_terminal_id_without_process_rpc(self):
        bridge = load_bridge()
        initial = {
            "focused_tab_id": "w1:t1",
            "panes": [
                {
                    "pane_id": "w1:p1",
                    "terminal_id": "term-api",
                    "tab_id": "w1:t1",
                    "label": "api",
                    "agent": "codex",
                    "agent_status": "working",
                }
            ],
            "layouts": [],
        }
        compacted = {
            "focused_tab_id": "w1:t2",
            "panes": [
                {
                    "pane_id": "w1:p1",
                    "terminal_id": "term-api",
                    "tab_id": "w1:t2",
                    "label": "api-renamed",
                    "agent": "codex",
                    "agent_status": "working",
                }
            ],
            "layouts": [],
        }
        layout_event = {
            "event": "layout_updated",
            "data": {
                "type": "layout_updated",
                "layout": {
                    "tab_id": "w1:t2",
                    "panes": [{"pane_id": "w1:p1"}],
                },
            },
        }

        class FakeClient:
            socket = None

            def __init__(self, *_args, **_kwargs):
                self.subscribe_id = None
                self.timeout = 5.0

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                pass

            def send(self, message):
                self.subscribe_id = message["id"]

            def messages(self):
                yield {
                    "id": self.subscribe_id,
                    "result": {"type": "events_subscribed"},
                }
                yield layout_event
                threading.Event().wait(0.1)
                raise bridge.BridgeError("socket closed")

        sink = RecordingSink()
        identity = bridge.AnchorIdentity(
            dict(initial["panes"][0]),
            "term-api",
            initial,
        )

        with mock.patch.object(
            bridge, "snapshot", side_effect=[initial, compacted]
        ) as snapshots, mock.patch.object(
            bridge, "resolve_anchor_identity", return_value=identity
        ) as resolve_anchor, mock.patch.object(
            bridge, "JsonLineSocket", FakeClient
        ), mock.patch.object(
            bridge, "one_shot_request"
        ) as process_rpc:
            with self.assertRaises(bridge.BridgeError) as caught:
                bridge.run_tab_subscription(
                    Path("/tmp/fake-herdr.sock"),
                    "w1:t1",
                    sink,
                    anchor_pane_id="w1:p1",
                    terminal_pid="8765",
                )

        self.assertNotIsInstance(caught.exception, bridge.TargetMoved)
        self.assertEqual(snapshots.call_count, 2)
        resolve_anchor.assert_called_once()
        process_rpc.assert_not_called()
        self.assertEqual(sink.titles, ["🟡 api", "🟡 api-renamed"])

    def test_focus_away_gates_status_before_debounced_reconcile(self):
        bridge = load_bridge()
        initial = {
            "focused_tab_id": "w1:t1",
            "panes": [
                {
                    "pane_id": "w1:p1",
                    "tab_id": "w1:t1",
                    "label": "api",
                    "agent": "codex",
                    "agent_status": "idle",
                }
            ],
            "layouts": [],
        }
        focused_elsewhere = dict(initial)
        focused_elsewhere["focused_tab_id"] = "w1:t2"

        class FakeClient:
            socket = None
            timeout = 5.0

            def __init__(self, *_args, **_kwargs):
                self.subscribe_id = None

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                pass

            def send(self, message):
                self.subscribe_id = message["id"]

            def messages(self):
                yield {
                    "id": self.subscribe_id,
                    "result": {"type": "events_subscribed"},
                }
                yield {
                    "event": "tab_focused",
                    "data": {"tab_id": "w1:t2", "workspace_id": "w1"},
                }
                yield {
                    "event": "pane_agent_status_changed",
                    "data": {
                        "pane_id": "w1:p1",
                        "agent_status": "working",
                        "agent": "codex",
                    },
                }
                threading.Event().wait(0.1)
                raise bridge.BridgeError("socket closed")

        sink = RecordingSink()
        with mock.patch.object(
            bridge, "snapshot", side_effect=[initial, focused_elsewhere]
        ), mock.patch.object(bridge, "JsonLineSocket", FakeClient):
            with self.assertRaises(bridge.BridgeError):
                bridge.run_tab_subscription(
                    Path("/tmp/fake-herdr.sock"),
                    "w1:t1",
                    sink,
                )

        self.assertEqual(
            sink.titles,
            ["🟢 api"],
            "focus-away 后的 status 不得在 reconcile 前覆盖前台 tab 标题",
        )

    def test_pre_ack_replay_backlog_is_covered_by_one_fresh_snapshot(self):
        bridge = load_bridge()
        initial = {
            "focused_tab_id": "w1:t1",
            "panes": [
                {
                    "pane_id": "w1:p1",
                    "tab_id": "w1:t1",
                    "label": "api",
                    "agent": "codex",
                    "agent_status": "idle",
                }
            ],
            "layouts": [],
        }

        class FakeClient:
            socket = None
            timeout = 5.0

            def __init__(self, *_args, **_kwargs):
                self.subscribe_id = None

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                pass

            def send(self, message):
                self.subscribe_id = message["id"]

            def messages(self):
                for _index in range(100):
                    yield {
                        "event": "layout_updated",
                        "data": {
                            "layout": {
                                "tab_id": "w1:t1",
                                "panes": [{"pane_id": "w1:p1"}],
                            }
                        },
                    }
                threading.Event().wait(bridge.CONTROL_MAX_SECONDS + 0.05)
                yield {
                    "id": self.subscribe_id,
                    "result": {"type": "events_subscribed"},
                }
                threading.Event().wait(0.1)
                raise bridge.BridgeError("socket closed")

        class RecordingSink(bridge.TitleSink):
            def set(self, _title):
                return True

        with mock.patch.object(
            bridge, "snapshot", return_value=initial
        ) as snapshots, mock.patch.object(bridge, "JsonLineSocket", FakeClient):
            with self.assertRaises(bridge.BridgeError):
                bridge.run_tab_subscription(
                    Path("/tmp/fake-herdr.sock"),
                    "w1:t1",
                    RecordingSink(),
                )

        self.assertEqual(
            snapshots.call_count,
            2,
            "initial + 一个 fresh reconcile 即应覆盖 ACK 前的历史 backlog",
        )

    def test_anchor_identity_fast_path_is_confirmed_against_fresh_snapshot(self):
        bridge = load_bridge()
        initial = {
            "panes": [
                {
                    "pane_id": "w1:p1",
                    "terminal_id": "term-api",
                    "tab_id": "w1:t1",
                },
                {
                    "pane_id": "w1:p2",
                    "terminal_id": "term-tests",
                    "tab_id": "w1:t1",
                },
            ]
        }
        calls = []

        def fake_request(_socket_path, method, params):
            self.assertEqual(method, "pane.process_info")
            calls.append(params["pane_id"])
            return {
                "process_info": {
                    "pane_id": params["pane_id"],
                    "shell_pid": 8765 if params["pane_id"] == "w1:p1" else 1111,
                    "foreground_processes": [],
                }
            }

        with mock.patch.object(
            bridge, "one_shot_request", side_effect=fake_request
        ), mock.patch.object(
            bridge, "snapshot", return_value=initial
        ) as fresh_snapshot:
            identity = bridge.resolve_anchor_identity(
                Path("/tmp/fake-herdr.sock"),
                initial,
                "w1:p1",
                "8765",
            )

        self.assertEqual(identity.terminal_id, "term-api")
        self.assertEqual(identity.pane["pane_id"], "w1:p1")
        self.assertEqual(calls, ["w1:p1", "w1:p1"])
        self.assertEqual(fresh_snapshot.call_count, 2)

    def test_anchor_identity_uses_fresh_snapshot_after_id_reuse(self):
        bridge = load_bridge()
        initial = {
            "panes": [
                {
                    "pane_id": "w1:p1",
                    "terminal_id": "term-old-owner",
                    "tab_id": "w1:t1",
                }
            ]
        }
        compacted = {
            "panes": [
                {
                    "pane_id": "w1:p1",
                    "terminal_id": "term-actual",
                    "tab_id": "w1:t2",
                }
            ]
        }

        with mock.patch.object(
            bridge,
            "one_shot_request",
            return_value={
                "process_info": {
                    "pane_id": "w1:p1",
                    "shell_pid": 8765,
                    "foreground_processes": [],
                }
            },
        ) as process_info, mock.patch.object(
            bridge, "snapshot", return_value=compacted
        ):
            identity = bridge.resolve_anchor_identity(
                Path("/tmp/fake-herdr.sock"),
                initial,
                "w1:p1",
                "8765",
            )

        self.assertEqual(identity.terminal_id, "term-actual")
        self.assertEqual(identity.pane["tab_id"], "w1:t2")
        self.assertEqual(process_info.call_count, 2)

    def test_anchor_identity_requires_final_snapshot_to_keep_terminal_id(self):
        bridge = load_bridge()
        initial = {
            "panes": [
                {
                    "pane_id": "w1:p1",
                    "terminal_id": "term-target",
                    "tab_id": "w1:t1",
                }
            ]
        }
        transient = {
            "panes": [
                {
                    "pane_id": "w1:p1",
                    "terminal_id": "term-transient",
                    "tab_id": "w1:t9",
                }
            ]
        }

        with mock.patch.object(
            bridge,
            "one_shot_request",
            return_value={
                "process_info": {
                    "pane_id": "w1:p1",
                    "shell_pid": 8765,
                    "foreground_processes": [],
                }
            },
        ), mock.patch.object(
            bridge,
            "snapshot",
            side_effect=[transient, initial, initial, initial],
        ):
            identity = bridge.resolve_anchor_identity(
                Path("/tmp/fake-herdr.sock"),
                initial,
                "w1:p1",
                "8765",
            )

        self.assertEqual(identity.terminal_id, "term-target")
        self.assertEqual(identity.pane["tab_id"], "w1:t1")

    def test_tab_view_follows_anchor_terminal_id_after_tab_id_compaction(self):
        bridge = load_bridge()
        compacted = {
            "focused_tab_id": "w1:t1",
            "panes": [
                {
                    "pane_id": "w1:p1",
                    "terminal_id": "term-other",
                    "tab_id": "w1:t1",
                    "label": "wrong",
                    "agent": "codex",
                    "agent_status": "blocked",
                },
                {
                    "pane_id": "w1:p2",
                    "terminal_id": "term-anchor",
                    "tab_id": "w1:t2",
                    "label": "api",
                    "agent": "codex",
                    "agent_status": "working",
                },
            ],
            "layouts": [],
        }

        view = bridge.tab_view_from_snapshot(
            compacted,
            "w1:t1",
            anchor_terminal_id="term-anchor",
        )

        self.assertEqual(view.tab_id, "w1:t2")
        self.assertEqual(set(view.panes), {"w1:p2"})
        self.assertFalse(view.active)

    def test_reconnect_delay_keeps_backoff_after_immediate_ack_drop(self):
        bridge = load_bridge()
        attempts = iter(("fail", "fail", "subscribed", "stop"))
        sleeps = []

        class DummyLock:
            def close(self):
                pass

        def fake_subscription(*_args, on_subscribed=None, **_kwargs):
            attempt = next(attempts)
            if attempt == "fail":
                raise bridge.BridgeError("startup failure")
            if attempt == "subscribed":
                self.assertIsNotNone(
                    on_subscribed,
                    "main 没有把 ACK 回调传给长期运行的订阅",
                )
                on_subscribed()
                raise bridge.BridgeError("connection lost after ACK")
            raise KeyboardInterrupt

        with mock.patch.object(
            bridge, "run_tab_subscription", fake_subscription
        ), mock.patch.object(
            bridge.time, "sleep", sleeps.append
        ), mock.patch.object(
            bridge, "acquire_instance_lock", return_value=DummyLock()
        ), mock.patch.object(
            bridge, "make_sink", return_value=object()
        ), mock.patch.object(
            bridge.LOG, "disabled", True
        ), mock.patch.object(
            bridge.time, "monotonic", side_effect=(100.0, 100.1)
        ):
            result = bridge.main(
                [
                    "--scope",
                    "tab",
                    "--tab-id",
                    "w1:t1",
                    "--pane-id",
                    "w1:p1",
                    "--terminal-pid",
                    "1234",
                    "--reconnect-min",
                    "1",
                    "--reconnect-max",
                    "30",
                ]
            )

        self.assertEqual(result, 0)
        self.assertEqual(sleeps, [1.0, 2.0, 4.0])

    def test_reconnect_delay_resets_after_stable_subscription(self):
        bridge = load_bridge()
        attempts = iter(("fail", "subscribed", "stop"))
        sleeps = []

        class DummyLock:
            def close(self):
                pass

        def fake_subscription(*_args, on_subscribed=None, **_kwargs):
            attempt = next(attempts)
            if attempt == "fail":
                raise bridge.BridgeError("startup failure")
            if attempt == "subscribed":
                self.assertIsNotNone(on_subscribed)
                on_subscribed()
                raise bridge.BridgeError("connection lost after stable run")
            raise KeyboardInterrupt

        with mock.patch.object(
            bridge, "run_tab_subscription", fake_subscription
        ), mock.patch.object(
            bridge.time, "sleep", sleeps.append
        ), mock.patch.object(
            bridge, "acquire_instance_lock", return_value=DummyLock()
        ), mock.patch.object(
            bridge, "make_sink", return_value=object()
        ), mock.patch.object(
            bridge.LOG, "disabled", True
        ), mock.patch.object(
            bridge.time, "monotonic", side_effect=(100.0, 106.0)
        ):
            result = bridge.main(
                [
                    "--scope",
                    "tab",
                    "--tab-id",
                    "w1:t1",
                    "--pane-id",
                    "w1:p1",
                    "--terminal-pid",
                    "1234",
                    "--reconnect-min",
                    "1",
                    "--reconnect-max",
                    "30",
                ]
            )

        self.assertEqual(result, 0)
        self.assertEqual(sleeps, [1.0, 1.0])

    def test_fake_socket_stream_drives_idle_blocked_then_unknown_clear(self):
        bridge = load_bridge()

        with tempfile.TemporaryDirectory() as tmp:
            socket_path = Path(tmp) / "herdr.sock"
            fake_project = Path(tmp) / "project"
            (fake_project / ".git").mkdir(parents=True)
            ready = threading.Event()

            def server():
                listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                listener.bind(str(socket_path))
                os.chmod(socket_path, 0o600)
                listener.listen(2)
                ready.set()
                with listener:
                    connection, _ = listener.accept()
                    with connection, connection.makefile("rb") as reader:
                        request = json.loads(reader.readline())
                        response = {
                            "id": request["id"],
                            "result": {
                                "type": "session_snapshot",
                                "snapshot": {
                                    "version": "0.7.3",
                                    "protocol": 16,
                                    "workspaces": [],
                                    "tabs": [],
                                    "layouts": [],
                                    "agents": [],
                                    "focused_pane_id": "w5:p1",
                                    "panes": [
                                        {
                                            "pane_id": "w5:p1",
                                            "focused": True,
                                            "agent": "codex",
                                            "agent_status": "idle",
                                            "foreground_cwd": str(fake_project),
                                        }
                                    ],
                                },
                            },
                        }
                        connection.sendall((json.dumps(response) + "\n").encode())

                    connection, _ = listener.accept()
                    with connection, connection.makefile("rb") as reader:
                        request = json.loads(reader.readline())
                        connection.sendall(
                            (
                                json.dumps(
                                    {
                                        "id": request["id"],
                                        "result": {"type": "events_subscribed"},
                                    }
                                )
                                + "\n"
                            ).encode()
                        )
                        event = {
                            "event": "pane_agent_status_changed",
                            "data": {
                                "type": "pane_agent_status_changed",
                                "pane_id": "w5:p1",
                                "workspace_id": "w5",
                                "agent_status": "blocked",
                                "agent": "codex",
                            },
                        }
                        connection.sendall((json.dumps(event) + "\n").encode())
                        unknown = {
                            "event": "pane_agent_status_changed",
                            "data": {
                                "type": "pane_agent_status_changed",
                                "pane_id": "w5:p1",
                                "workspace_id": "w5",
                                "agent_status": "unknown",
                                "agent": "codex",
                            },
                        }
                        connection.sendall((json.dumps(unknown) + "\n").encode())

            thread = threading.Thread(target=server, daemon=True)
            thread.start()
            self.assertTrue(ready.wait(2), "fake herdr socket 未就绪")
            sink = RecordingSink()
            with self.assertRaises(bridge.BridgeError):
                bridge.run_pane_subscription(socket_path, "w5:p1", sink, None)
            thread.join(2)
            self.assertEqual(
                sink.titles,
                [
                    "🟢 Codex Idle | project",
                    "🔴 Codex Blocked | project",
                    "",
                ],
            )

    def test_fake_socket_tab_stream_aggregates_and_updates_titles(self):
        bridge = load_bridge()

        with tempfile.TemporaryDirectory() as tmp:
            socket_path = Path(tmp) / "herdr.sock"
            ready = threading.Event()
            fresh_methods = []

            def server():
                listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                listener.bind(str(socket_path))
                os.chmod(socket_path, 0o600)
                listener.listen(128)
                ready.set()
                with listener:
                    connection, _ = listener.accept()
                    with connection, connection.makefile("rb") as reader:
                        request = json.loads(reader.readline())
                        snapshot = {
                            "id": request["id"],
                            "result": {
                                "type": "session_snapshot",
                                "snapshot": {
                                    "version": "0.7.3",
                                    "protocol": 16,
                                    "focused_tab_id": "w1:t1",
                                    "panes": [
                                        {
                                            "pane_id": "w1:p1",
                                            "tab_id": "w1:t1",
                                            "label": "api",
                                            "agent": "codex",
                                            "agent_status": "blocked",
                                        },
                                        {
                                            "pane_id": "w1:p2",
                                            "tab_id": "w1:t1",
                                            "label": "tests",
                                            "agent": "codex",
                                            "agent_status": "idle",
                                        },
                                    ],
                                    "tabs": [],
                                    "layouts": [],
                                    "agents": [],
                                    "workspaces": [],
                                },
                            },
                        }
                        connection.sendall((json.dumps(snapshot) + "\n").encode())

                    connection, _ = listener.accept()
                    with connection, connection.makefile("rb") as reader:
                        request = json.loads(reader.readline())
                        pre_ack_status = {
                            "event": "pane_agent_status_changed",
                            "data": {
                                "type": "pane_agent_status_changed",
                                "pane_id": "w1:p2",
                                "workspace_id": "w1",
                                "agent_status": "blocked",
                                "agent": "codex",
                            },
                        }
                        connection.sendall(
                            (json.dumps(pre_ack_status) + "\n").encode()
                        )
                        connection.sendall(
                            (
                                json.dumps(
                                    {
                                        "id": request["id"],
                                        "result": {"type": "events_subscribed"},
                                    }
                                )
                                + "\n"
                            ).encode()
                        )
                        replay = {
                            "event": "pane_created",
                            "data": {
                                "type": "pane_created",
                                "pane": {
                                    "pane_id": "w1:p9",
                                    "tab_id": "w1:t1",
                                    "label": "stale-replay",
                                    "agent_status": "unknown",
                                },
                            },
                        }
                        connection.sendall((json.dumps(replay) + "\n").encode())
                        stale_layout = {
                            "event": "layout_updated",
                            "data": {
                                "type": "layout_updated",
                                "layout": {
                                    "tab_id": "w1:t1",
                                    "panes": [
                                        {"pane_id": "w1:p1", "rect": {"x": 0, "y": 0}},
                                        {"pane_id": "w1:p9", "rect": {"x": 1, "y": 0}},
                                    ],
                                },
                            },
                        }
                        current_layout = {
                            "event": "layout_updated",
                            "data": {
                                "type": "layout_updated",
                                "layout": {
                                    "tab_id": "w1:t1",
                                    "panes": [
                                        {"pane_id": "w1:p1", "rect": {"x": 0, "y": 0}},
                                        {"pane_id": "w1:p2", "rect": {"x": 1, "y": 0}},
                                    ],
                                },
                            },
                        }
                        reversed_layout = {
                            "event": "layout_updated",
                            "data": {
                                "type": "layout_updated",
                                "layout": {
                                    "tab_id": "w1:t1",
                                    "panes": [
                                        {"pane_id": "w1:p2", "rect": {"x": 0, "y": 0}},
                                        {"pane_id": "w1:p1", "rect": {"x": 1, "y": 0}},
                                    ],
                                },
                            },
                        }
                        # 模拟 protocol 16 大量无 completion marker 的历史 replay。
                        for index in range(100):
                            replay_layout = (
                                reversed_layout
                                if index == 0
                                else current_layout
                                if index % 2 == 0
                                else stale_layout
                            )
                            connection.sendall(
                                (json.dumps(replay_layout) + "\n").encode()
                            )

                        # 统计 bridge 因整个 replay burst 实际发出的 one-shot RPC。
                        listener.settimeout(0.25)
                        while True:
                            try:
                                fresh_connection, _ = listener.accept()
                            except socket.timeout:
                                break
                            with fresh_connection, fresh_connection.makefile(
                                "rb"
                            ) as fresh_reader:
                                fresh_request = json.loads(fresh_reader.readline())
                                fresh_methods.append(fresh_request["method"])
                                fresh_snapshot = json.loads(json.dumps(snapshot))
                                fresh_snapshot["id"] = fresh_request["id"]
                                fresh_snapshot["result"]["snapshot"]["panes"][1][
                                    "agent_status"
                                ] = "blocked"
                                fresh_connection.sendall(
                                    (json.dumps(fresh_snapshot) + "\n").encode()
                                )

                        event = {
                            "event": "pane_agent_status_changed",
                            "data": {
                                "type": "pane_agent_status_changed",
                                "pane_id": "w1:p2",
                                "workspace_id": "w1",
                                "agent_status": "working",
                                "agent": "codex",
                            },
                        }
                        connection.sendall((json.dumps(event) + "\n").encode())
                        agent_changed = {
                            "event": "pane_agent_status_changed",
                            "data": {
                                "type": "pane_agent_status_changed",
                                "pane_id": "w1:p2",
                                "workspace_id": "w1",
                                "agent_status": "working",
                                "agent": "claude",
                            },
                        }
                        connection.sendall(
                            (json.dumps(agent_changed) + "\n").encode()
                        )
                        unknown = {
                            "event": "pane_agent_status_changed",
                            "data": {
                                "type": "pane_agent_status_changed",
                                "pane_id": "w1:p1",
                                "workspace_id": "w1",
                                "agent_status": "unknown",
                                "agent": "codex",
                            },
                        }
                        connection.sendall((json.dumps(unknown) + "\n").encode())

            thread = threading.Thread(target=server, daemon=True)
            thread.start()
            self.assertTrue(ready.wait(2), "fake herdr socket 未就绪")
            sink = RecordingSink()
            with self.assertRaises(bridge.BridgeError):
                bridge.run_tab_subscription(
                    socket_path,
                    "w1:t1",
                    sink,
                )
            thread.join(2)
            self.assertFalse(thread.is_alive(), "fake herdr server 未正常退出")
            self.assertEqual(
                sink.titles,
                [
                    "🔴 api | 🟢 tests",
                    "🔴 api | 🔴 tests",
                    "🔴 api | 🟡 tests",
                    "🔴 api",
                    "",
                ],
            )
            self.assertEqual(fresh_methods, ["session.snapshot"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
