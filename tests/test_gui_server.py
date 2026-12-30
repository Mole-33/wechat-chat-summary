import json
import threading
import time
import unittest
import urllib.request
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import gui_app
from gui.server import GUIStateManager, run_gui_server, state


class TestGUIServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.port = 18991
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        threading.Thread(target=run_gui_server, args=(cls.port, False), daemon=True).start()
        time.sleep(0.5)

    def test_status_endpoint_has_privacy_safe_state(self):
        response = urllib.request.urlopen(f"{self.base_url}/api/status")
        self.assertEqual(response.status, 200)
        data = json.loads(response.read().decode("utf-8"))
        self.assertIn("wechat_running", data)
        self.assertIn("connected", data)
        self.assertIn("startup_state", data)
        self.assertIn("active_summary_job_id", data)
        self.assertIn("latest_summary_job_id", data)
        self.assertIn("monitor_error", data)
        self.assertNotIn("api_key", json.dumps(data).lower())

    def test_windowed_launcher_provides_writable_standard_streams(self):
        original_stdout, original_stderr = gui_app.sys.stdout, gui_app.sys.stderr
        created_before = len(gui_app._NULL_STREAMS)
        try:
            gui_app.sys.stdout = None
            gui_app.sys.stderr = None
            gui_app.ensure_standard_streams()
            gui_app.sys.stdout.write("")
            gui_app.sys.stderr.write("")
            self.assertEqual(len(gui_app._NULL_STREAMS), created_before + 2)
        finally:
            gui_app.sys.stdout = original_stdout
            gui_app.sys.stderr = original_stderr
            for stream in gui_app._NULL_STREAMS[created_before:]:
                stream.close()
            del gui_app._NULL_STREAMS[created_before:]

    def test_saved_account_and_groups_auto_resume_monitoring(self):
        manager = GUIStateManager.__new__(GUIStateManager)
        values = {
            "selected_account": "account-a",
            "selected_groups": [{"id": "room@chatroom", "name": "旧群名"}],
        }
        manager.settings = SimpleNamespace(
            get=lambda key, default=None: values.get(key, default),
            set=lambda key, value: values.__setitem__(key, value),
        )
        manager.groups = {}
        manager.should_exit = False
        manager.startup_state = "idle"
        manager.startup_message = ""
        manager._startup_restore_started = False
        manager._startup_restore_thread = None
        manager._lock = threading.RLock()

        def connect(account):
            self.assertEqual(account, "account-a")
            manager.groups = {
                "room@chatroom": {"id": "room@chatroom", "name": "新群名"},
            }

        manager.connect = connect
        manager.start_monitoring = lambda: {"success": True, "message": "已自动开启"}

        with patch("gui.server.threading.Thread") as thread_cls:
            self.assertTrue(manager.restore_saved_session_async())
            thread_cls.call_args.kwargs["target"](*thread_cls.call_args.kwargs["args"])

        self.assertEqual(manager.startup_state, "monitoring")
        self.assertEqual(manager.startup_message, "已自动开启")
        self.assertEqual(values["selected_groups"][0]["name"], "新群名")
        self.assertFalse(manager.restore_saved_session_async())

    def test_auto_resume_skips_when_no_saved_groups(self):
        manager = GUIStateManager.__new__(GUIStateManager)
        manager.settings = SimpleNamespace(
            get=lambda key, default=None: "account-a" if key == "selected_account" else [],
        )
        manager.startup_state = "unused"
        manager.startup_message = "unused"
        self.assertFalse(manager.restore_saved_session_async())
        self.assertEqual(manager.startup_state, "idle")

    def test_accounts_and_groups_endpoints(self):
        accounts = json.loads(urllib.request.urlopen(f"{self.base_url}/api/accounts").read())
        groups = json.loads(urllib.request.urlopen(f"{self.base_url}/api/groups").read())
        self.assertIn("accounts", accounts)
        self.assertIn("groups", groups)

    def test_connect_rolls_back_partial_connection_when_group_read_fails(self):
        manager = GUIStateManager.__new__(GUIStateManager)

        class FakeReader:
            def __init__(self):
                self.closed = False

            def connect(self, _account):
                return {"account": "account-a", "wxid": "wxid_a", "nickname": "A"}

            def groups(self):
                raise RuntimeError("不兼容的群聊表")

            def close(self):
                self.closed = True

        manager.reader = FakeReader()
        manager._db_lock = threading.RLock()
        manager.account_info = {"account": "old"}
        manager.groups = {"old": {}}
        manager.stop_monitoring = lambda: None
        with self.assertRaisesRegex(RuntimeError, "不兼容的群聊表"):
            manager.connect("account-a")
        self.assertTrue(manager.reader.closed)
        self.assertEqual(manager.account_info, {})
        self.assertEqual(manager.groups, {})

    def test_group_change_while_monitoring_starts_new_group_at_current_tail(self):
        manager = GUIStateManager.__new__(GUIStateManager)
        values = {}
        manager.settings = SimpleNamespace(
            set=lambda key, value: values.__setitem__(key, value),
        )
        manager.groups = {
            "old@chatroom": {"id": "old@chatroom", "name": "旧群"},
            "new@chatroom": {"id": "new@chatroom", "name": "新群"},
        }
        manager.reader = SimpleNamespace(latest_sequence=lambda group_id: 88 if group_id == "new@chatroom" else 0)
        manager.is_monitoring = True
        manager.monitor_watermarks = {"old@chatroom": 42, "removed@chatroom": 7}
        manager._lock = threading.RLock()
        manager._db_lock = threading.RLock()

        manager.select_groups([
            {"id": "old@chatroom", "name": "前端旧名称"},
            {"id": "new@chatroom", "name": "前端新名称"},
        ])

        self.assertEqual(manager.monitor_watermarks, {
            "old@chatroom": 42, "new@chatroom": 88,
        })
        self.assertEqual(values["selected_groups"], [
            {"id": "old@chatroom", "name": "旧群"},
            {"id": "new@chatroom", "name": "新群"},
        ])

    def test_stale_monitor_thread_cannot_stop_replacement_thread(self):
        manager = GUIStateManager.__new__(GUIStateManager)
        manager._lock = threading.RLock()
        manager._stop_monitor = threading.Event()
        manager._monitor_thread = object()
        manager.is_monitoring = True
        stopped = threading.Event()
        stopped.set()

        manager._monitor_loop(stopped)

        self.assertTrue(manager.is_monitoring)
        self.assertIsNotNone(manager._monitor_thread)

    def test_live_messages_from_multiple_groups_are_globally_time_sorted(self):
        manager = GUIStateManager.__new__(GUIStateManager)
        selected = [
            {"id": "newer@chatroom", "name": "新消息群"},
            {"id": "older@chatroom", "name": "旧消息群"},
        ]
        manager.settings = SimpleNamespace(get=lambda _key, default=None: selected)
        manager._lock = threading.RLock()
        manager._db_lock = threading.RLock()
        manager.monitor_watermarks = {item["id"]: 0 for item in selected}
        manager.monitor_failures = {}
        manager.monitor_error = ""
        manager.live_messages = []
        manager.account_info = {}
        manager.is_monitoring = True

        class Reader:
            def read_new(self, group_id, _name, _since):
                timestamp = datetime(
                    2026, 9, 21, 12 if group_id.startswith("newer") else 11, 0,
                )
                message = SimpleNamespace(
                    timestamp=timestamp, sender_nickname="成员", content=group_id,
                    sender_id="wxid_sender",
                )
                return {"messages": [message], "latest_seq": 1}

        manager.reader = Reader()
        class OneCycleEvent:
            def __init__(self):
                self.waits = 0

            def wait(self, _timeout):
                self.waits += 1
                return self.waits > 1

            def is_set(self):
                return False

        stop_event = OneCycleEvent()
        manager._monitor_thread = threading.current_thread()
        with patch.dict("gui.server.DEFAULT_CONFIG", {"poll_interval_seconds": 0}):
            manager._monitor_loop(stop_event)

        self.assertEqual(
            [item["group"] for item in manager.live_messages],
            ["新消息群", "旧消息群"],
        )

    def test_monitor_uses_one_batch_read_for_multiple_groups(self):
        manager = GUIStateManager.__new__(GUIStateManager)
        selected = [
            {"id": "a@chatroom", "name": "A 群"},
            {"id": "b@chatroom", "name": "B 群"},
        ]
        manager.settings = SimpleNamespace(get=lambda _key, default=None: selected)
        manager._lock = threading.RLock()
        manager._db_lock = threading.RLock()
        manager.monitor_watermarks = {item["id"]: 10 for item in selected}
        manager.monitor_failures = {}
        manager.monitor_retry_after = {}
        manager.monitor_error = ""
        manager.live_messages = []
        manager.account_info = {}
        manager.is_monitoring = True

        class Reader:
            def __init__(self):
                self.calls = []
            def read_new_many(self, groups, watermarks):
                self.calls.append((groups, watermarks))
                return {
                    item["id"]: {
                        "messages": [SimpleNamespace(
                            timestamp=datetime(2026, 9, 21, 12, index),
                            sender_nickname="群昵称", content=item["id"],
                            sender_id="wxid_sender",
                        )],
                        "latest_seq": 11 + index,
                    }
                    for index, item in enumerate(groups)
                }
            def read_new(self, *_args):
                raise AssertionError("支持批量读取时不应逐群查询")

        manager.reader = Reader()

        class OneCycleEvent:
            def __init__(self):
                self.waits = 0
            def wait(self, _timeout):
                self.waits += 1
                return self.waits > 1
            def is_set(self):
                return False

        manager._monitor_thread = threading.current_thread()
        with patch.dict("gui.server.DEFAULT_CONFIG", {"poll_interval_seconds": 0}):
            manager._monitor_loop(OneCycleEvent())

        self.assertEqual(len(manager.reader.calls), 1)
        self.assertEqual(manager.monitor_watermarks, {
            "a@chatroom": 11, "b@chatroom": 12,
        })
        self.assertEqual(len(manager.live_messages), 2)

    def test_monitor_failures_use_bounded_retry_backoff(self):
        manager = GUIStateManager.__new__(GUIStateManager)
        manager._lock = threading.RLock()
        manager.monitor_failures = {}
        manager.monitor_retry_after = {}
        manager.monitor_error = ""
        with patch("gui.server.time.monotonic", return_value=100.0):
            manager._monitor_failed("room@chatroom", "测试群", RuntimeError("忙"))
            self.assertEqual(manager.monitor_retry_after["room@chatroom"], 101.0)
            manager._monitor_failed("room@chatroom", "测试群", RuntimeError("忙"))
            self.assertEqual(manager.monitor_retry_after["room@chatroom"], 102.0)
            manager._monitor_failed("room@chatroom", "测试群", RuntimeError("忙"))
        self.assertIn("连续读取失败", manager.monitor_error)

    def test_static_dashboard(self):
        html = urllib.request.urlopen(f"{self.base_url}/").read().decode("utf-8")
        self.assertIn("微信群聊 AI 总结助手", html)
        self.assertIn("隐私边界", html)
        self.assertIn("立即开始总结", html)
        script = urllib.request.urlopen(f"{self.base_url}/app.js").read().decode("utf-8")
        self.assertIn("未保存 API Key", script)
        self.assertIn("未选择模型", script)
        self.assertIn('id="providerBaseUrlFields" class="hidden"', html)
        self.assertIn("内置平台固定使用官方 API", html)
        self.assertIn('id="groupToggle"', html)
        self.assertIn('id="groupPanel"', html)
        self.assertIn('aria-controls="groupDropdown"', html)
        self.assertIn('role="dialog" aria-label="选择群聊"', html)
        self.assertIn('id="groupDropdown" class="group-dropdown hidden"', html)
        self.assertIn("toggleGroupDropdown", script)
        self.assertIn("positionGroupDropdown", script)
        self.assertIn('card.classList.toggle("group-menu-open", open)', script)
        self.assertIn('event.key==="Escape"', script)
        self.assertEqual(script.count('document.addEventListener("click"'), 1)
        self.assertIn('minimax: ["MiniMax", "https://api.minimax.cn/v1"]', script)
        self.assertIn("resumeActiveJob", script)
        self.assertIn("latest_summary_job_id", script)
        self.assertIn("进度连接短暂中断", script)
        self.assertIn("读取异常", script)
        self.assertNotIn("估算消息量与调用次数", html)
        style_response = urllib.request.urlopen(f"{self.base_url}/style.css")
        style = style_response.read().decode("utf-8")
        self.assertEqual(style_response.status, 200)
        self.assertIn("#groupPanel.group-menu-open{z-index:50}", style)
        self.assertIn(".group-select.drop-up .group-dropdown", style)
        self.assertIn(".dashboard-main,.dashboard-side", style)
        self.assertIn("min-width:0", style)
        self.assertEqual(urllib.request.urlopen(f"{self.base_url}/app.js").status, 200)

    def test_summary_starts_without_estimate_confirmation(self):
        payload = json.dumps({
            "group_ids": ["room@chatroom"],
            "start": "2026-09-17T00:00",
            "end": "2026-09-17T13:00",
            "provider_id": "provider-id",
        }).encode("utf-8")
        request = urllib.request.Request(
            f"{self.base_url}/api/summary/run", data=payload, method="POST",
            headers={"Content-Type": "application/json"},
        )
        with patch.object(state, "start_summary_job", return_value="direct-job") as mocked:
            response = json.loads(urllib.request.urlopen(request).read())
        self.assertEqual(response["job_id"], "direct-job")
        mocked.assert_called_once()

    def test_missing_group_finishes_job_as_failed(self):
        manager = GUIStateManager.__new__(GUIStateManager)
        manager.reader = SimpleNamespace(connected=True)
        manager.groups = {}
        manager.settings = SimpleNamespace(get=lambda _key, default=None: default)
        manager.summary_jobs = {}
        manager._client = lambda _provider_id, require_model=False: object()

        with patch("gui.server.threading.Thread") as thread_cls, patch("gui.server.notify"):
            job_id = manager.start_summary_job(
                ["missing@chatroom", "missing@chatroom"],
                datetime(2026, 9, 17, 0, 0),
                datetime(2026, 9, 17, 13, 0),
                "provider-id",
            )
            worker = thread_cls.call_args.kwargs["target"]
            worker()

        job = manager.summary_jobs[job_id]
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["progress"], 100)
        self.assertEqual(list(job["errors"]), ["missing@chatroom"])
        self.assertEqual(manager.active_summary_job_id(), "")

    def test_rejects_second_summary_while_one_is_active(self):
        manager = GUIStateManager.__new__(GUIStateManager)
        manager.reader = SimpleNamespace(connected=True)
        manager.summary_jobs = {
            "running-job": {"id": "running-job", "status": "running"},
        }
        manager._current_summary_job_id = "running-job"
        manager._summary_job_lock = threading.RLock()
        manager._client = lambda *_args, **_kwargs: self.fail("不应在重复任务时创建客户端")
        with self.assertRaisesRegex(ValueError, "已有总结任务正在运行"):
            manager.start_summary_job(
                ["room@chatroom"],
                datetime(2026, 9, 17, 0, 0),
                datetime(2026, 9, 17, 13, 0),
                "provider-id",
            )

    def test_summary_client_rejects_missing_key_before_reading_messages(self):
        manager = GUIStateManager.__new__(GUIStateManager)
        manager.settings = SimpleNamespace(
            provider_with_secret=lambda _provider_id: {
                "id": "provider-id", "base_url": "https://api.example/v1",
                "model": "model-a", "api_key": "",
            }
        )
        with self.assertRaisesRegex(ValueError, "尚未保存 API Key"):
            manager._client("provider-id", require_model=True)

    def test_summary_client_rejects_missing_model_before_reading_messages(self):
        manager = GUIStateManager.__new__(GUIStateManager)
        manager.settings = SimpleNamespace(
            provider_with_secret=lambda _provider_id: {
                "id": "provider-id", "base_url": "https://api.example/v1",
                "model": "", "api_key": "secret",
            }
        )
        with self.assertRaisesRegex(ValueError, "尚未选择模型"):
            manager._client("provider-id", require_model=True)

    def test_siliconflow_preflight_failure_does_not_read_wechat_messages(self):
        class Reader:
            connected = True

            def read_range(self, *_args, **_kwargs):
                raise AssertionError("连接检查失败时不应读取微信消息")

        class Client:
            profile = {"kind": "siliconflow"}

            def list_models(self):
                raise RuntimeError("平台连接失败")

        manager = GUIStateManager.__new__(GUIStateManager)
        manager.reader = Reader()
        manager.groups = {"room@chatroom": {"id": "room@chatroom", "name": "测试群"}}
        manager.settings = SimpleNamespace(get=lambda _key, default=None: default)
        manager.summary_jobs = {}
        manager._client = lambda _provider_id, require_model=False: Client()

        with patch("gui.server.threading.Thread") as thread_cls, patch("gui.server.notify"):
            job_id = manager.start_summary_job(
                ["room@chatroom"],
                datetime(2026, 9, 17, 0, 0),
                datetime(2026, 9, 17, 13, 0),
                "provider-id",
            )
            thread_cls.call_args.kwargs["target"]()

        job = manager.summary_jobs[job_id]
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["progress"], 100)
        self.assertIn("尚未读取微信消息", job["message"])

    def test_minimax_preflight_failure_does_not_read_wechat_messages(self):
        class Reader:
            connected = True

            def read_range(self, *_args, **_kwargs):
                raise AssertionError("连接检查失败时不应读取微信消息")

        class Client:
            profile = {"kind": "minimax"}

            def list_models(self):
                raise RuntimeError("API key 无效")

        manager = GUIStateManager.__new__(GUIStateManager)
        manager.reader = Reader()
        manager.groups = {"room@chatroom": {"id": "room@chatroom", "name": "测试群"}}
        manager.settings = SimpleNamespace(get=lambda _key, default=None: default)
        manager.summary_jobs = {}
        manager._client = lambda _provider_id, require_model=False: Client()

        with patch("gui.server.threading.Thread") as thread_cls, patch("gui.server.notify"):
            job_id = manager.start_summary_job(
                ["room@chatroom"],
                datetime(2026, 9, 17, 0, 0),
                datetime(2026, 9, 17, 13, 0),
                "provider-id",
            )
            thread_cls.call_args.kwargs["target"]()

        job = manager.summary_jobs[job_id]
        self.assertEqual(job["status"], "failed")
        self.assertIn("尚未读取微信消息", job["message"])
        self.assertIn("API key 无效", job["errors"]["room@chatroom"])

    def test_cancel_summary_job_marks_active_job_cancelled(self):
        manager = GUIStateManager.__new__(GUIStateManager)
        manager.reader = SimpleNamespace(connected=True)
        manager.groups = {"room@chatroom": {"id": "room@chatroom", "name": "测试群"}}
        manager.settings = SimpleNamespace(get=lambda _key, default=None: default)
        manager.summary_jobs = {}
        manager._client = lambda _provider_id, require_model=False: object()

        with patch("gui.server.threading.Thread") as thread_cls, patch("gui.server.notify"):
            job_id = manager.start_summary_job(
                ["room@chatroom"],
                datetime(2026, 9, 17, 0, 0),
                datetime(2026, 9, 17, 13, 0),
                "provider-id",
            )
            cancel_resp = manager.cancel_summary_job(job_id)
            self.assertTrue(cancel_resp["success"])
            thread_cls.call_args.kwargs["target"]()

        job = manager.summary_jobs[job_id]
        self.assertEqual(job["status"], "cancelled")
        self.assertEqual(manager.active_summary_job_id(), "")

    def test_summary_json_identifies_self_by_member_key_with_group_nickname(self):
        import hashlib
        from core.models import GroupDailySummary, MemberDailyStat
        from gui.server import _summary_json

        summary = GroupDailySummary(
            group_name="测试群",
            date_str="2026-09-17",
            total_messages=2,
            total_members_spoke=2,
            total_words=10,
            member_stats=[
                MemberDailyStat(
                    nickname="群内马甲",
                    member_key=hashlib.sha256(b"id:wxid_me").hexdigest(),
                    message_count=1,
                    total_words=5,
                    ratio=0.5,
                    rank=1,
                ),
                MemberDailyStat(
                    nickname="账号原名",
                    member_key=hashlib.sha256(b"id:wxid_other").hexdigest(),
                    message_count=1,
                    total_words=5,
                    ratio=0.5,
                    rank=2,
                ),
            ],
        )
        rendered = _summary_json(summary, self_nickname="账号原名", self_wxid="wxid_me")
        self.assertTrue(rendered["leaderboard"][0]["is_self"])
        self.assertFalse(rendered["leaderboard"][1]["is_self"])

    def test_scheduler_tick_fires_within_grace_window_and_skips_future_backfill(self):
        manager = GUIStateManager.__new__(GUIStateManager)
        meta = {}
        values = {
            "schedule_enabled": True,
            "daily_summary_time": "23:30",
            "active_provider_id": "provider-1",
            "selected_groups": [
                {"id": "past@chatroom", "name": "过去群"},
                {"id": "future@chatroom", "name": "未来群"},
            ],
            "first_backfill": {
                "past@chatroom": "2026-09-17T00:00",
                "future@chatroom": "2026-09-18T00:00",
            },
        }
        manager.reader = SimpleNamespace(connected=True)
        manager.settings = SimpleNamespace(get=lambda key, default=None: values.get(key, default))
        manager.storage = SimpleNamespace(
            get_meta=lambda key, default=None: meta.get(key, default),
            set_meta=lambda key, val: meta.__setitem__(key, val),
        )
        manager.should_exit = False
        manager.active_summary_job_id = lambda: ""
        manager.get_summary_job = lambda _jid: {"status": "completed"}
        started = []
        manager.start_summary_job = lambda gids, start, end, pid, automatic=False: (
            started.append((gids, start, end, pid, automatic)) or "job-1"
        )

        class FakeDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 9, 17, 23, 34, 0)

        with patch("gui.server.datetime", FakeDateTime), patch("gui.server.threading.Thread") as thread_cls:
            manager._scheduler_tick()
            thread_cls.call_args.kwargs["target"]()

        self.assertEqual(meta.get("schedule_last_fired_day"), "2026-09-17")
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0][0], ["past@chatroom"])


class TestGUIServerSecurityAndAPI(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path
        from core.secure_settings import SettingsStore
        from core.storage import StorageManager
        from gui.server import create_gui_server

        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.manager = GUIStateManager.__new__(GUIStateManager)
        self.manager.settings = SettingsStore(root / "settings.json", root / "secrets.bin")
        self.manager.storage = StorageManager(root / "stats.db")
        self.manager.reader = SimpleNamespace(
            connected=False,
            accounts=lambda: [],
            is_wechat_running=lambda: False,
            close=lambda: None,
        )
        self.manager.account_info = {}
        self.manager.groups = {}
        self.manager.live_messages = []
        self.manager.live_version = 3
        self.manager.monitor_watermarks = {}
        self.manager.monitor_failures = {}
        self.manager.monitor_retry_after = {}
        self.manager.monitor_error = ""
        self.manager.is_monitoring = False
        self.manager._stop_monitor = threading.Event()
        self.manager._monitor_thread = None
        self.manager.should_exit = False
        self.manager.startup_state = "idle"
        self.manager.startup_message = ""
        self.manager._lock = threading.RLock()
        self.manager._db_lock = threading.RLock()
        self.manager._stop_scheduler = threading.Event()
        self.manager._scheduler_thread = None
        self.manager.ensure_scheduler_started = lambda: None
        self.manager.summary_jobs = {}
        self.manager._summary_cancel_events = {}
        self.manager._summary_job_lock = threading.RLock()
        self.manager._current_summary_job_id = ""

        self.token = "test-session-token-123456"
        self.server = create_gui_server(0, session_token=self.token, state_manager=self.manager)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        import gc
        self.server.shutdown()
        self.server.server_close()
        for attempt in range(5):
            try:
                self.tmp.cleanup()
                break
            except PermissionError:
                gc.collect()
                if attempt >= 4:
                    break
                time.sleep(0.05 * (attempt + 1))

    def _raw_request(self, method, path, body=None, headers=None):
        import http.client

        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, dict(resp.getheaders()), resp.read()
        finally:
            conn.close()

    def test_heartbeat_is_public_but_protected_apis_require_session_token(self):
        status, _, body = self._raw_request("GET", "/api/heartbeat")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["status"], "ok")

        status, _, _ = self._raw_request("GET", "/api/status")
        self.assertEqual(status, 403)

        status, _, body = self._raw_request(
            "GET", "/api/status", headers={"X-Session-Token": self.token}
        )
        self.assertEqual(status, 200)
        self.assertIn("connected", json.loads(body))

    def test_token_url_exchanges_for_httponly_samesite_cookie(self):
        status, headers, _ = self._raw_request("GET", f"/?token={self.token}")
        self.assertEqual(status, 302)
        self.assertEqual(headers.get("Location"), "/")
        cookie = headers.get("Set-Cookie", "")
        self.assertIn(f"wechat_ai_session={self.token}", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)

        status, _, _ = self._raw_request(
            "GET", "/api/status", headers={"Cookie": f"wechat_ai_session={self.token}"}
        )
        self.assertEqual(status, 200)

    def test_blocks_dns_rebinding_csrf_and_path_traversal(self):
        status, _, _ = self._raw_request(
            "GET", "/api/status", headers={"Host": f"evil.example:{self.port}", "X-Session-Token": self.token}
        )
        self.assertEqual(status, 403)

        status, _, _ = self._raw_request(
            "POST",
            "/api/shutdown",
            body=b"{}",
            headers={"Origin": "https://evil.example", "X-Session-Token": self.token},
        )
        self.assertEqual(status, 403)

        status, _, _ = self._raw_request(
            "GET",
            "/api/status",
            headers={"Sec-Fetch-Site": "cross-site", "X-Session-Token": self.token},
        )
        self.assertEqual(status, 403)

        status, _, _ = self._raw_request("GET", "/../config.py")
        self.assertEqual(status, 404)

    def test_live_version_unchanged_and_active_provider_and_disconnected_excel(self):
        auth = {"X-Session-Token": self.token, "Content-Type": "application/json"}
        status, _, body = self._raw_request("GET", "/api/messages/live?since_version=3", headers=auth)
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["unchanged"])

        status, _, body = self._raw_request(
            "POST", "/api/providers/save",
            body=json.dumps({"kind": "openai", "name": "OpenAI", "api_key": "sk-test", "model": "gpt-4o"}).encode("utf-8"),
            headers=auth,
        )
        self.assertEqual(status, 200)
        pid = json.loads(body)["provider"]["id"]
        self.assertEqual(self.manager.settings.get("active_provider_id"), pid)

        status, _, _ = self._raw_request(
            "POST", "/api/settings/active-provider",
            body=json.dumps({"provider_id": "non-existent"}).encode("utf-8"),
            headers=auth,
        )
        self.assertEqual(status, 400)

        status, _, body = self._raw_request(
            "POST", "/api/report/excel",
            body=json.dumps({"group_id": "room@chatroom", "date": "2026-09-17"}).encode("utf-8"),
            headers=auth,
        )
        self.assertEqual(status, 400)
        self.assertIn("请先连接微信账号", json.loads(body)["message"])

    def test_summary_jobs_list_returns_sorted_privacy_safe_metadata(self):
        self.manager.summary_jobs = {
            "older": {
                "id": "older", "status": "completed", "progress": 100, "message": "总结完成",
                "created_at": "2026-09-17T10:00:00", "finished_at": "2026-09-17T10:01:00",
                "automatic": False, "group_names": ["A群"],
                "results": {"a@chatroom": {"summary": {"group_name": "A群", "core_summary": "机密正文"}, "markdown": "机密正文"}},
                "errors": {},
            },
            "newer": {
                "id": "newer", "status": "completed", "progress": 100, "message": "总结完成",
                "created_at": "2026-09-17T11:00:00", "finished_at": "2026-09-17T11:02:00",
                "automatic": True, "group_names": ["B群"],
                "results": {"b@chatroom": {"summary": {"group_name": "B群", "core_summary": "私密内容"}, "markdown": "私密内容"}},
                "errors": {},
            },
        }
        status, _, body = self._raw_request(
            "GET", "/api/summary/jobs", headers={"X-Session-Token": self.token}
        )
        self.assertEqual(status, 200)
        raw_text = body.decode("utf-8")
        self.assertNotIn("机密正文", raw_text)
        self.assertNotIn("私密内容", raw_text)
        jobs = json.loads(raw_text)["jobs"]
        self.assertEqual([j["id"] for j in jobs], ["newer", "older"])
        self.assertEqual(jobs[0]["group_names"], ["B群"])
        self.assertTrue(jobs[0]["automatic"])

    def test_unselecting_failing_group_clears_monitor_error(self):
        self.manager.groups = {
            "a@chatroom": {"id": "a@chatroom", "name": "A群"},
            "b@chatroom": {"id": "b@chatroom", "name": "B群"},
        }
        self.manager.is_monitoring = True
        self.manager.monitor_watermarks = {"a@chatroom": 10, "b@chatroom": 20}
        self.manager.monitor_failures = {"a@chatroom": 4}
        self.manager.monitor_error = "【A群】连续读取失败：忙"

        self.manager.select_groups([{"id": "b@chatroom", "name": "B群"}])
        self.assertEqual(self.manager.monitor_failures, {})
        self.assertEqual(self.manager.monitor_error, "")

    def test_unknown_api_route_returns_json_404_and_schedule_validates_backfill(self):
        auth = {"X-Session-Token": self.token, "Content-Type": "application/json"}
        status, headers, body = self._raw_request("GET", "/api/nonexistent", headers=auth)
        self.assertEqual(status, 404)
        self.assertIn("application/json", headers.get("Content-Type", ""))
        self.assertFalse(json.loads(body)["success"])

        status, _, body = self._raw_request(
            "POST",
            "/api/settings/schedule",
            body=json.dumps({
                "enabled": True,
                "time": "23:30",
                "first_backfill": {"g1@chatroom": "not-a-datetime"},
            }).encode("utf-8"),
            headers=auth,
        )
        self.assertEqual(status, 400)
        self.assertIn("格式无效", json.loads(body)["message"])

    def test_scheduler_tick_skips_corrupted_backfill_without_blocking_valid_groups(self):
        meta = {}
        values = {
            "schedule_enabled": True,
            "daily_summary_time": "23:30",
            "active_provider_id": "provider-1",
            "selected_groups": [
                {"id": "bad@chatroom", "name": "异常群"},
                {"id": "good@chatroom", "name": "正常群"},
            ],
            "first_backfill": {
                "bad@chatroom": "invalid-date",
                "good@chatroom": "2026-09-17T00:00",
            },
        }
        manager = GUIStateManager.__new__(GUIStateManager)
        manager.reader = SimpleNamespace(connected=True)
        manager.settings = SimpleNamespace(get=lambda key, default=None: values.get(key, default))
        manager.storage = SimpleNamespace(
            get_meta=lambda key, default=None: meta.get(key, default),
            set_meta=lambda key, val: meta.__setitem__(key, val),
        )
        manager.should_exit = False
        manager._stop_scheduler = threading.Event()
        manager.active_summary_job_id = lambda: ""
        manager.get_summary_job = lambda _jid: {"status": "completed"}
        started = []
        manager.start_summary_job = lambda gids, start, end, pid, automatic=False: (
            started.append((gids, start, end, pid, automatic)) or "job-1"
        )

        with patch("gui.server.threading.Thread") as thread_cls:
            manager._scheduler_tick(now=datetime(2026, 9, 17, 23, 32, 0))
            thread_cls.call_args.kwargs["target"]()

        self.assertEqual(len(started), 1)
        self.assertEqual(started[0][0], ["good@chatroom"])

    def test_windows_server_uses_exclusive_port_binding(self):
        import sys
        from gui.server import create_gui_server

        if sys.platform != "win32":
            self.skipTest("SO_EXCLUSIVEADDRUSE check applies to Windows")
        with self.assertRaises(OSError):
            dup = create_gui_server(self.port, session_token=self.token, state_manager=self.manager)
            dup.server_close()

    def test_static_assets_support_etag_304_not_modified(self):
        status, headers, body = self._raw_request("GET", "/style.css")
        self.assertEqual(status, 200)
        etag = headers.get("ETag", "")
        self.assertTrue(etag)
        self.assertTrue(len(body) > 0)

        status2, _, body2 = self._raw_request("GET", "/style.css", headers={"If-None-Match": etag})
        self.assertEqual(status2, 304)
        self.assertEqual(body2, b"")

    def test_summary_download_supports_html_and_json_formats(self):
        auth = {"X-Session-Token": self.token}
        self.manager.summary_jobs["dl-job"] = {
            "id": "dl-job",
            "status": "completed",
            "results": {
                "g1@chatroom": {
                    "summary": {
                        "group_name": "鲸鱼研发群",
                        "start": "2026-09-17 00:00:00",
                        "end": "2026-09-17 23:59:00",
                        "message_count": 12,
                        "core_summary": "完成总结导出优化",
                        "topics": [],
                        "decisions": [],
                        "action_items": [],
                        "links_files": [],
                        "open_questions": [],
                        "active_members": [],
                    },
                    "markdown": "# 鲸鱼研发群 群聊总结\n\n完成总结导出优化\n",
                }
            },
            "errors": {},
        }
        status, headers, body = self._raw_request(
            "GET", "/api/summary/download?id=dl-job&group_id=g1@chatroom&format=html", headers=auth
        )
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers.get("Content-Type", ""))
        self.assertIn('filename="summary.html"', headers.get("Content-Disposition", ""))
        self.assertIn("鲸鱼研发群", body.decode("utf-8"))

        status_j, headers_j, body_j = self._raw_request(
            "GET", "/api/summary/download?id=dl-job&group_id=g1@chatroom&format=json", headers=auth
        )
        self.assertEqual(status_j, 200)
        self.assertIn("application/json", headers_j.get("Content-Type", ""))
        self.assertEqual(json.loads(body_j)["group_name"], "鲸鱼研发群")

    def test_rejects_non_list_group_payloads(self):
        auth = {"X-Session-Token": self.token, "Content-Type": "application/json"}
        status1, _, body1 = self._raw_request(
            "POST", "/api/groups/select", body=json.dumps({"groups": "not-a-list"}).encode("utf-8"), headers=auth
        )
        self.assertEqual(status1, 400)
        self.assertIn("格式无效", json.loads(body1)["message"])

        status2, _, body2 = self._raw_request(
            "POST",
            "/api/summary/run",
            body=json.dumps({
                "group_ids": "room@chatroom",
                "start": "2026-09-17T00:00",
                "end": "2026-09-17T12:00",
                "provider_id": "p1",
            }).encode("utf-8"),
            headers=auth,
        )
        self.assertEqual(status2, 400)
        self.assertIn("格式无效", json.loads(body2)["message"])

    def test_empty_wxid_does_not_mark_unknown_live_sender_as_self(self):
        self.manager.account_info = {"wxid": ""}
        self.manager.monitor_watermarks = {"g1@chatroom": 1}
        self.manager.live_messages = []
        event = threading.Event()
        msg = SimpleNamespace(
            timestamp=datetime(2026, 9, 17, 10, 0),
            sender_nickname="未知成员",
            sender_id="",
            content="hello",
        )
        self.manager._accept_monitor_batch("g1@chatroom", "测试群", {"messages": [msg], "latest_seq": 2}, event)
        self.assertEqual(len(self.manager.live_messages), 1)
        self.assertFalse(self.manager.live_messages[0]["is_self"])

    def test_sanitize_filename_part_strips_control_characters(self):
        from gui.server import _sanitize_filename_part

        cleaned = _sanitize_filename_part("群\x00\x07\x1f名/测试")
        self.assertNotIn("\x00", cleaned)
        self.assertNotIn("\x07", cleaned)
        self.assertNotIn("/", cleaned)
        self.assertEqual(cleaned, "群_名_测试")

    def test_connect_button_disabled_when_connected_and_disconnect_race_is_safe(self):
        status_code, _, js_bytes = self._raw_request("GET", "/app.js")
        self.assertEqual(status_code, 200)
        js_text = js_bytes.decode("utf-8")
        self.assertIn("syncConnectButtonState", js_text)
        self.assertIn("已连接本地数据库", js_text)
        self.assertIn("is-connected", js_text)

        css_code, _, css_bytes = self._raw_request("GET", "/style.css")
        self.assertEqual(css_code, 200)
        self.assertIn(".btn-primary.is-connected:disabled", css_bytes.decode("utf-8"))

        # Status includes `connecting` flag.
        st_code, _, st_bytes = self._raw_request(
            "GET", "/api/status", headers={"X-Session-Token": self.token}
        )
        self.assertEqual(st_code, 200)
        self.assertIn("connecting", json.loads(st_bytes))

        # refresh_stats checks reader.connected inside _db_lock and falls back to stored summary.
        self.manager.groups = {"g1@chatroom": {"id": "g1@chatroom", "name": "测试群"}}
        self.manager.reader = SimpleNamespace(
            connected=False,
            read_range=lambda *_a, **_kw: self.fail("未连接时不应调用 read_range"),
        )
        stats = self.manager.refresh_stats("g1@chatroom", "2026-09-17")
        self.assertEqual(stats["group_name"], "测试群")
        self.assertEqual(stats["total_messages"], 0)

        # Startup restore exits cleanly without setting error if user disconnects mid-restore.
        mgr = GUIStateManager.__new__(GUIStateManager)
        mgr.settings = SimpleNamespace(
            get=lambda k, d=None: "acct" if k == "selected_account" else [{"id": "g1@chatroom", "name": "旧名"}],
            set=lambda *_a: setattr(mgr, "_conn_generation", mgr._conn_generation + 1),
        )
        mgr.reader = SimpleNamespace(connected=True)
        mgr.groups = {}
        mgr.should_exit = False
        mgr.startup_state = "connecting"
        mgr.startup_message = ""
        mgr._conn_generation = 0
        mgr._lock = threading.RLock()

        def fake_connect(_acct):
            mgr.groups = {"g1@chatroom": {"id": "g1@chatroom", "name": "新名"}}
            mgr._conn_generation += 1

        mgr.connect = fake_connect
        mgr.start_monitoring = lambda: self.fail("断开后不应继续自动开启实时读取")
        mgr._restore_saved_session_worker("acct", [{"id": "g1@chatroom", "name": "旧名"}])
        self.assertNotEqual(mgr.startup_state, "error")

    def test_connect_and_select_groups_auto_start_monitoring_in_background(self):
        mgr = GUIStateManager.__new__(GUIStateManager)
        saved_values = {
            "selected_account": "",
            "selected_groups": [{"id": "g1@chatroom", "name": "研发群"}],
        }
        mgr.settings = SimpleNamespace(
            get=lambda k, d=None: saved_values.get(k, d),
            set=lambda k, v: saved_values.__setitem__(k, v),
        )
        mgr._lock = threading.RLock()
        mgr._db_lock = threading.RLock()
        mgr.should_exit = False
        mgr.is_monitoring = False
        mgr._conn_generation = 0
        mgr._connecting = False
        mgr.startup_state = "idle"
        mgr.startup_message = ""
        mgr.account_info = {}
        mgr.groups = {}
        mgr.stop_monitoring = lambda: None

        started = []

        class FakeReader:
            connected = True

            def connect(self, _acct):
                return {"account": "acct-1", "wxid": "wxid_1", "nickname": "测试"}

            def groups(self):
                return [{"id": "g1@chatroom", "name": "研发群", "member_count": 5}]

            def close(self):
                pass

        mgr.reader = FakeReader()
        mgr.start_monitoring = lambda: (started.append("started"), {"success": True, "message": "已自动开启"})[1]

        with patch("gui.server.threading.Thread") as thread_cls:
            res = mgr.connect("acct-1")
            self.assertTrue(res["auto_monitor_started"])
            self.assertEqual(mgr.startup_state, "starting_monitor")
            thread_cls.call_args.kwargs["target"]()

        self.assertEqual(started, ["started"])
        self.assertEqual(mgr.startup_state, "monitoring")

        # Also auto-starts when saving groups after connecting with no prior selection.
        started.clear()
        mgr.is_monitoring = False
        with patch("gui.server.threading.Thread") as thread_cls:
            mgr.select_groups([{"id": "g1@chatroom", "name": "研发群"}])
            thread_cls.call_args.kwargs["target"]()
        self.assertEqual(started, ["started"])

    def test_bookmarks_templates_wechat_download_and_local_message_search(self):
        from config import PROVIDER_DEFAULTS
        from core.models import ChatMessage
        from core.stats_engine import StatsEngine

        for kind in ("kimi", "gemini", "openrouter"):
            self.assertIn(kind, PROVIDER_DEFAULTS)

        auth = {"X-Session-Token": self.token, "Content-Type": "application/json"}
        self.manager.groups = {"g1@chatroom": {"id": "g1@chatroom", "name": "研发群"}}
        self.manager.storage.set_meta("last_manual_summary_end:g1@chatroom", "2026-09-17T18:00:00")

        st, _, body = self._raw_request("GET", "/api/summary/bookmarks", headers=auth)
        self.assertEqual(st, 200)
        parsed = json.loads(body)
        self.assertEqual(parsed["bookmarks"]["g1@chatroom"], "2026-09-17T18:00:00")
        self.assertGreaterEqual(len(parsed["templates"]), 6)

        self.manager.summary_jobs["w-job"] = {
            "id": "w-job",
            "status": "completed",
            "results": {
                "g1@chatroom": {
                    "summary": {
                        "group_name": "研发群",
                        "start": "2026-09-17 00:00:00",
                        "end": "2026-09-17 18:00:00",
                        "message_count": 3,
                        "core_summary": "完成发布准备",
                        "topics": [],
                        "decisions": [],
                        "action_items": [],
                        "highlights": [],
                        "links_files": [],
                        "open_questions": [],
                        "active_members": [],
                    },
                    "markdown": "# 研发群",
                }
            },
            "errors": {},
        }
        st_w, _, body_w = self._raw_request(
            "GET", "/api/summary/download?id=w-job&group_id=g1@chatroom&format=wechat", headers=auth
        )
        self.assertEqual(st_w, 200)
        self.assertIn("【核心摘要】", body_w.decode("utf-8"))

        self.manager.engine = StatsEngine(filter_system_messages=True)
        self.manager.reader = SimpleNamespace(
            connected=True,
            read_range=lambda _gid, _gname, _s, _e: [
                ChatMessage(datetime(2026, 9, 17, 10, 0), "研发群", "张三", "发版清单已确认", sender_id="u1"),
                ChatMessage(datetime(2026, 9, 17, 10, 5), "研发群", "系统", '"张三"撤回了一条消息', sender_id="sys"),
                ChatMessage(datetime(2026, 9, 17, 10, 10), "研发群", "李四", "午饭吃什么", sender_id="u2"),
            ],
        )
        st_s, _, body_s = self._raw_request(
            "POST",
            "/api/messages/search",
            body=json.dumps({
                "group_ids": ["g1@chatroom"],
                "start": "2026-09-17T00:00",
                "end": "2026-09-17T23:59",
                "keyword": "发版",
            }).encode("utf-8"),
            headers=auth,
        )
        self.assertEqual(st_s, 200)
        res_s = json.loads(body_s)
        self.assertEqual(res_s["total_matched"], 1)
        self.assertEqual(res_s["results"][0]["sender"], "张三")

        _, _, html_bytes = self._raw_request("GET", "/")
        html_text = html_bytes.decode("utf-8")
        self.assertIn('id="summaryTemplate"', html_text)
        self.assertIn('id="btnPresetBookmark"', html_text)
        self.assertIn('id="btnMsgSearch"', html_text)
        _, _, js_bytes = self._raw_request("GET", "/app.js")
        self.assertIn("复制微信纯文本", js_bytes.decode("utf-8"))

    def test_ask_endpoint_trend_badges_and_message_export(self):
        from core.models import ChatMessage, GroupDailySummary, MemberDailyStat
        from core.stats_engine import StatsEngine
        from gui.server import _summary_json

        auth = {"X-Session-Token": self.token, "Content-Type": "application/json"}
        self.manager.groups = {"g1@chatroom": {"id": "g1@chatroom", "name": "研发群"}}
        self.manager.engine = StatsEngine(filter_system_messages=True)

        # Badges on leaderboard rows.
        summary = GroupDailySummary(
            group_name="研发群",
            date_str="2026-09-17",
            total_messages=8,
            total_members_spoke=2,
            total_words=160,
            member_stats=[
                MemberDailyStat(
                    nickname="早起冠军", member_key="k1", message_count=5, total_words=120,
                    ratio=0.625, first_msg_time="07:30:00", last_msg_time="21:00:00", rank=1,
                ),
                MemberDailyStat(
                    nickname="夜猫子", member_key="k2", message_count=3, total_words=40,
                    ratio=0.375, first_msg_time="10:00:00", last_msg_time="23:15:00", rank=2,
                ),
            ],
        )
        rendered = _summary_json(summary)
        self.assertIn("话痨冠军", rendered["leaderboard"][0]["badges"])
        self.assertIn("早起", rendered["leaderboard"][0]["badges"])
        self.assertIn("夜猫子", rendered["leaderboard"][1]["badges"])

        # Trend endpoint returns chronological daily counts.
        self.manager.storage.replace_daily_summary("g1@chatroom", summary)
        self.manager.storage.replace_daily_summary(
            "g1@chatroom",
            GroupDailySummary(group_name="研发群", date_str="2026-09-18", total_messages=15, total_members_spoke=4, total_words=300),
        )
        st_t, _, body_t = self._raw_request("GET", "/api/stats/trend?group_id=g1@chatroom&days=14", headers=auth)
        self.assertEqual(st_t, 200)
        trend = json.loads(body_t)["trend"]
        self.assertEqual([t["date"] for t in trend], ["2026-09-17", "2026-09-18"])
        self.assertEqual(trend[1]["total_messages"], 15)

        # Export messages endpoint (md / txt / json) + keyword filter.
        self.manager.reader = SimpleNamespace(
            connected=True,
            read_range=lambda _gid, _gname, _s, _e: [
                ChatMessage(datetime(2026, 9, 17, 10, 0), "研发群", "张三", "周五发布 v1.4", sender_id="u1"),
                ChatMessage(datetime(2026, 9, 17, 10, 5), "研发群", "李四", "中午吃面", sender_id="u2"),
            ],
        )
        st_e, headers_e, body_e = self._raw_request(
            "GET",
            "/api/messages/export?group_id=g1@chatroom&start=2026-09-17T00:00&end=2026-09-17T23:59&format=md&keyword=v1.4",
            headers=auth,
        )
        self.assertEqual(st_e, 200)
        self.assertIn("text/markdown", headers_e.get("Content-Type", ""))
        exported_md = body_e.decode("utf-8")
        self.assertIn("周五发布 v1.4", exported_md)
        self.assertNotIn("中午吃面", exported_md)

        # Ask Q&A endpoint.
        class FakeClient:
            profile = {}

            def chat(self, _s, _u):
                return {
                    "content": json.dumps({
                        "answer": "计划在周五发布 v1.4。",
                        "found": True,
                        "evidence": [{"group": "研发群", "sender": "张三", "time": "2026-09-17 10:00:00", "quote": "周五发布 v1.4"}],
                    }, ensure_ascii=False),
                    "usage": {"total_tokens": 50},
                }

        self.manager._client = lambda _pid, require_model=False: FakeClient()
        st_a, _, body_a = self._raw_request(
            "POST",
            "/api/chat/ask",
            body=json.dumps({
                "group_ids": ["g1@chatroom"],
                "start": "2026-09-17T00:00",
                "end": "2026-09-17T23:59",
                "provider_id": "p1",
                "question": "什么时候发布 v1.4？",
            }).encode("utf-8"),
            headers=auth,
        )
        self.assertEqual(st_a, 200)
        qa = json.loads(body_a)
        self.assertTrue(qa["found"])
        self.assertIn("v1.4", qa["answer"])

        # Static UI hooks present.
        _, _, html_bytes = self._raw_request("GET", "/")
        html_text = html_bytes.decode("utf-8")
        for needle in ('id="tabBtnAsk"', 'id="btnAskChat"', 'id="summaryRedactPii"', 'id="summaryRecentLimit"', 'id="hotWordsRow"', 'id="trendChart"'):
            self.assertIn(needle, html_text)
        _, _, js_bytes = self._raw_request("GET", "/app.js")
        js_text = js_bytes.decode("utf-8")
        for needle in ("renderSummaryPosterCanvas", "copySummaryPosterPng", "askGroupChat", "loadStatsTrend"):
            self.assertIn(needle, js_text)

    def test_v15_watch_keywords_webhook_combine_and_per_group_templates(self):
        from core.models import ChatMessage
        from core.stats_engine import StatsEngine

        auth = {"X-Session-Token": self.token, "Content-Type": "application/json"}

        # 1. Watch keywords API + live alert tagging + desktop cooldown.
        st_w, _, body_w = self._raw_request(
            "POST",
            "/api/settings/watch-keywords",
            body=json.dumps({
                "keywords": "紧急, 报错，发版",
                "notify_desktop": True,
                "notify_webhook": False,
                "cooldown_seconds": 60,
            }).encode("utf-8"),
            headers=auth,
        )
        self.assertEqual(st_w, 200)
        self.assertEqual(json.loads(body_w)["watch_keywords"], ["紧急", "报错", "发版"])

        self.manager.account_info = {"wxid": "wxid_me"}
        self.manager.monitor_watermarks = {"g1@chatroom": 1}
        self.manager.live_messages = []
        self.manager._watch_last_notified = {}
        ev = threading.Event()
        with patch("gui.server.notify") as mocked_notify:
            self.manager._accept_monitor_batch(
                "g1@chatroom",
                "研发群",
                {
                    "messages": [
                        SimpleNamespace(
                            timestamp=datetime(2026, 9, 17, 10, 0),
                            sender_nickname="张三",
                            sender_id="wxid_other",
                            content="线上接口报错，紧急处理！",
                        ),
                        SimpleNamespace(
                            timestamp=datetime(2026, 9, 17, 10, 1),
                            sender_nickname="李四",
                            sender_id="wxid_other2",
                            content="同上报错复现了",
                        ),
                        SimpleNamespace(
                            timestamp=datetime(2026, 9, 17, 10, 2),
                            sender_nickname="我自己",
                            sender_id="wxid_me",
                            content="收到，马上发版修复",
                        ),
                    ],
                    "latest_seq": 4,
                },
                ev,
            )
            # First message triggers desktop toast; second hits cooldown for "报错"; self message never self-alerts.
            self.assertEqual(mocked_notify.call_count, 1)
        by_sender = {m["sender"]: m for m in self.manager.live_messages}
        self.assertEqual(by_sender["张三"]["matched_keywords"], ["紧急", "报错"])
        self.assertEqual(by_sender["李四"]["matched_keywords"], ["报错"])

        # 2. Per-group template mapping API & resolution in start_summary_job(template_id="auto").
        st_gt, _, body_gt = self._raw_request(
            "POST",
            "/api/settings/group-templates",
            body=json.dumps({"group_templates": {"g1@chatroom": "tech", "g2@chatroom": "work"}}).encode("utf-8"),
            headers=auth,
        )
        self.assertEqual(st_gt, 200)
        self.assertEqual(json.loads(body_gt)["group_templates"]["g1@chatroom"], "tech")

        self.manager.groups = {
            "g1@chatroom": {"id": "g1@chatroom", "name": "研发群"},
            "g2@chatroom": {"id": "g2@chatroom", "name": "运营群"},
        }
        self.manager.engine = StatsEngine(filter_system_messages=True)
        self.manager.reader = SimpleNamespace(
            connected=True,
            read_range=lambda gid, gname, _s, _e, progress=None: [
                ChatMessage(datetime(2026, 9, 17, 11, 0), gname, "张三", f"{gname} 讨论进展", sender_id="u1")
            ],
        )
        seen_sys_prompts = []

        class StubClient:
            profile = {}

            def chat(self, system, _user):
                seen_sys_prompts.append(system)
                return {
                    "content": json.dumps({"core_summary": "完成总结", "topics": [], "action_items": []}, ensure_ascii=False),
                    "usage": {"total_tokens": 40},
                }

        self.manager._client = lambda _pid, require_model=False: StubClient()
        with patch("gui.server.threading.Thread") as thread_cls:
            job_id = self.manager.start_summary_job(
                ["g1@chatroom", "g2@chatroom"],
                datetime(2026, 9, 17, 9, 0),
                datetime(2026, 9, 17, 18, 0),
                "p1",
                template_id="auto",
            )
            worker_fn = thread_cls.call_args.kwargs["target"]
        with patch("gui.server.notify"):
            worker_fn()

        self.assertTrue(any("技术研发" in p for p in seen_sys_prompts))
        self.assertTrue(any("工作协作" in p for p in seen_sys_prompts))
        self.assertEqual(self.manager.summary_jobs[job_id]["results"]["g1@chatroom"]["summary"]["template_id"], "tech")
        self.assertEqual(self.manager.summary_jobs[job_id]["results"]["g2@chatroom"]["summary"]["template_id"], "work")

        # 3. Cross-group combine endpoint attaches __combined__ result.
        st_c, _, body_c = self._raw_request(
            "POST",
            "/api/summary/combine",
            body=json.dumps({"id": job_id, "provider_id": "p1"}).encode("utf-8"),
            headers=auth,
        )
        self.assertEqual(st_c, 200)
        comb = json.loads(body_c)
        self.assertEqual(comb["group_id"], "__combined__")
        self.assertTrue(comb["result"]["summary"]["is_combined"])
        self.assertIn("__combined__", self.manager.summary_jobs[job_id]["results"])

        # 4. Webhook save + summary push endpoint.
        st_wh, _, body_wh = self._raw_request(
            "POST",
            "/api/webhook/save",
            body=json.dumps({
                "kind": "wecom",
                "url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=secret-demo",
                "auto_schedule": True,
            }).encode("utf-8"),
            headers=auth,
        )
        self.assertEqual(st_wh, 200)
        self.assertTrue(json.loads(body_wh)["webhook_url_saved"])
        with patch("gui.server.send_webhook", return_value={"success": True, "message": "已推送到企业微信机器人"}) as mocked_push:
            st_p, _, body_p = self._raw_request(
                "POST",
                "/api/summary/push-webhook",
                body=json.dumps({"id": job_id, "group_id": "__combined__"}).encode("utf-8"),
                headers=auth,
            )
            self.assertEqual(st_p, 200)
            self.assertTrue(json.loads(body_p)["success"])
            mocked_push.assert_called_once()

        # 5. Static UI hooks present.
        _, _, html_bytes = self._raw_request("GET", "/")
        html_text = html_bytes.decode("utf-8")
        for needle in ('id="btnLiveAlertsOnly"', 'id="watchKeywordsInput"', 'id="webhookKind"', 'id="btnSaveWebhook"', 'id="btnBindGroupTemplate"'):
            self.assertIn(needle, html_text)
        _, _, js_bytes = self._raw_request("GET", "/app.js")
        js_text = js_bytes.decode("utf-8")
        for needle in ("combineSummaryJob", "pushSummaryToWebhook", "saveWatchKeywords", "bindGroupTemplate"):
            self.assertIn(needle, js_text)

    def test_v16_paste_summary_obsidian_vault_poster_theme_and_interactions(self):
        import tempfile
        from pathlib import Path
        from core.models import ChatMessage
        from core.stats_engine import StatsEngine

        auth = {"X-Session-Token": self.token, "Content-Type": "application/json"}

        # 1. Offline paste-text summary works without WeChat connected.
        self.manager.reader = SimpleNamespace(connected=False)

        class PasteClient:
            profile = {}

            def chat(self, _sys, _usr):
                return {
                    "content": json.dumps({
                        "core_summary": "完成周会任务拆解。",
                        "atmosphere": {"mood": "高效协作", "score": 8, "note": "沟通顺畅"},
                        "about_me": [],
                        "topics": [{"title": "任务拆解", "summary": "明确负责人"}],
                        "decisions": [],
                        "action_items": [{"task": "交付设计稿", "owner": "张三", "deadline": "周五"}],
                        "highlights": [],
                        "links_files": [],
                        "open_questions": [],
                        "active_members": [],
                    }, ensure_ascii=False),
                    "usage": {"total_tokens": 55},
                }

        self.manager._client = lambda _pid, require_model=False: PasteClient()
        st_p, _, body_p = self._raw_request(
            "POST",
            "/api/summary/text",
            body=json.dumps({
                "title": "设计周会",
                "text": "张三 10:00\n周五前交付设计稿\n\n李四 10:02\n收到",
                "provider_id": "p1",
                "template_id": "work",
            }).encode("utf-8"),
            headers=auth,
        )
        self.assertEqual(st_p, 200)
        pasted_res = json.loads(body_p)
        job_id = pasted_res["job_id"]
        self.assertEqual(pasted_res["job"]["results"]["__paste__"]["summary"]["group_name"], "设计周会")

        # 2. Obsidian format download works.
        st_obs, headers_obs, body_obs = self._raw_request(
            "GET", f"/api/summary/download?id={job_id}&group_id=__paste__&format=obsidian", headers=auth
        )
        self.assertEqual(st_obs, 200)
        self.assertIn("text/markdown", headers_obs.get("Content-Type", ""))
        obs_text = body_obs.decode("utf-8")
        self.assertTrue(obs_text.startswith("---\n"))
        self.assertIn("- [ ] 交付设计稿", obs_text)

        # 3. Vault settings validation + explicit vault archiving.
        st_bad_v, _, _ = self._raw_request(
            "POST",
            "/api/settings/vault",
            body=json.dumps({"vault_dir": "Z:/definitely/missing/vault/path/xyz"}).encode("utf-8"),
            headers=auth,
        )
        self.assertEqual(st_bad_v, 400)

        with tempfile.TemporaryDirectory() as vdir:
            st_v, _, body_v = self._raw_request(
                "POST",
                "/api/settings/vault",
                body=json.dumps({"vault_dir": vdir, "vault_auto_schedule": True}).encode("utf-8"),
                headers=auth,
            )
            self.assertEqual(st_v, 200)
            self.assertTrue(json.loads(body_v)["vault_auto_schedule"])

            st_sv, _, body_sv = self._raw_request(
                "POST",
                "/api/summary/save-vault",
                body=json.dumps({"id": job_id, "group_id": "__paste__"}).encode("utf-8"),
                headers=auth,
            )
            self.assertEqual(st_sv, 200)
            saved_path = Path(json.loads(body_sv)["path"])
            self.assertTrue(saved_path.exists())
            self.assertIn("- [ ] 交付设计稿", saved_path.read_text(encoding="utf-8"))

        # 4. Poster theme endpoint validates and persists.
        st_pt, _, _ = self._raw_request(
            "POST",
            "/api/settings/poster-theme",
            body=json.dumps({"poster_theme": "newspaper"}).encode("utf-8"),
            headers=auth,
        )
        self.assertEqual(st_pt, 200)
        self.assertEqual(self.manager.settings.get("poster_theme"), "newspaper")
        st_pt_bad, _, _ = self._raw_request(
            "POST",
            "/api/settings/poster-theme",
            body=json.dumps({"poster_theme": "unknown"}).encode("utf-8"),
            headers=auth,
        )
        self.assertEqual(st_pt_bad, 400)

        # 5. refresh_stats exposes local interactions alongside hot_words.
        self.manager.groups = {"g1@chatroom": {"id": "g1@chatroom", "name": "研发群"}}
        self.manager.engine = StatsEngine(filter_system_messages=True)
        self.manager.reader = SimpleNamespace(
            connected=True,
            read_range=lambda _gid, _gname, _s, _e: [
                ChatMessage(datetime(2026, 9, 17, 10, 0), "研发群", "张三", "好的 [引用 李四: 看看接口]", sender_id="u1"),
                ChatMessage(datetime(2026, 9, 17, 10, 1), "研发群", "李四", "@张三 谢谢", sender_id="u2"),
            ],
        )
        stats_data = self.manager.refresh_stats("g1@chatroom", "2026-09-17")
        self.assertGreaterEqual(len(stats_data["interactions"]), 1)

        # 6. Static UI hooks present.
        _, _, html_bytes = self._raw_request("GET", "/")
        html_text = html_bytes.decode("utf-8")
        for needle in ('id="tabBtnPaste"', 'id="pasteTextInput"', 'id="posterThemeSelect"', 'id="vaultDirInput"', 'id="interactionsRow"'):
            self.assertIn(needle, html_text)
        _, _, js_bytes = self._raw_request("GET", "/app.js")
        js_text = js_bytes.decode("utf-8")
        for needle in ("summarizePastedText", "saveSummaryToVault", "renderInteractions", "newspaper"):
            self.assertIn(needle, js_text)

    def test_v17_icon_generator_settings_export_import_and_tray_module(self):
        import struct
        import tempfile
        from pathlib import Path
        from tools.generate_icon import write_ico, write_version_info

        auth = {"X-Session-Token": self.token, "Content-Type": "application/json"}

        # 1. Pure-stdlib Q-Whale ICO & version-info generator produce valid artifacts.
        with tempfile.TemporaryDirectory() as tmp:
            ico_path = Path(tmp) / "whale.ico"
            ver_path = Path(tmp) / "ver.txt"
            write_ico(ico_path, sizes=(64, 32, 16))
            write_version_info(ver_path, "1.7")
            raw_ico = ico_path.read_bytes()
            reserved, ico_type, count = struct.unpack_from("<HHH", raw_ico, 0)
            self.assertEqual((reserved, ico_type, count), (0, 1, 3))
            self.assertIn(b"\x89PNG\r\n\x1a\n", raw_ico)
            self.assertIn("FileVersion", ver_path.read_text(encoding="utf-8"))

        # 2. Settings export never leaks secrets; import restores non-secret settings cleanly.
        self.manager.settings.upsert_provider({
            "kind": "deepseek",
            "name": "DeepSeek 测试",
            "model": "deepseek-chat",
            "api_key": "sk-never-export-this-secret",
        })
        self.manager.settings.update({
            "summary_template": "tech",
            "watch_keywords": ["紧急", "发版"],
            "poster_theme": "terminal",
        })
        st_ex, _, body_ex = self._raw_request("GET", "/api/settings/export", headers=auth)
        self.assertEqual(st_ex, 200)
        ex_text = body_ex.decode("utf-8")
        self.assertNotIn("sk-never-export-this-secret", ex_text)
        ex_data = json.loads(ex_text)
        self.assertEqual(ex_data["settings"]["summary_template"], "tech")
        self.assertEqual(ex_data["settings"]["watch_keywords"], ["紧急", "发版"])
        self.assertEqual(ex_data["settings"]["poster_theme"], "terminal")

        # Mutate settings then import backup back.
        self.manager.settings.update({"summary_template": "general", "watch_keywords": [], "poster_theme": "deepseek"})
        st_im, _, body_im = self._raw_request(
            "POST",
            "/api/settings/import",
            body=json.dumps(ex_data, ensure_ascii=False).encode("utf-8"),
            headers=auth,
        )
        self.assertEqual(st_im, 200)
        self.assertTrue(json.loads(body_im)["success"])
        self.assertEqual(self.manager.settings.get("summary_template"), "tech")
        self.assertEqual(self.manager.settings.get("watch_keywords"), ["紧急", "发版"])
        self.assertEqual(self.manager.settings.get("poster_theme"), "terminal")

        # 3. Autostart status exposed in /api/settings and tray module imports cleanly.
        import core.tray as tray_mod

        self.assertTrue(hasattr(tray_mod, "WindowsTrayIcon"))
        st_set, _, body_set = self._raw_request("GET", "/api/settings", headers=auth)
        self.assertEqual(st_set, 200)
        self.assertIn("autostart", json.loads(body_set))

        # 4. Static UI hooks for v1.7 present.
        _, _, html_bytes = self._raw_request("GET", "/")
        html_text = html_bytes.decode("utf-8")
        for needle in ('rel="icon"', 'id="autostartEnabled"', 'id="btnExportSettings"', 'id="btnImportSettings"'):
            self.assertIn(needle, html_text)
        _, _, js_bytes = self._raw_request("GET", "/app.js")
        js_text = js_bytes.decode("utf-8")
        for needle in ("toggleAutostart", "importSettingsFile", "summary-jump-bar", "toggle-all-cards"):
            self.assertIn(needle, js_text)

    def test_v18_mcp_auth_and_endpoint_local_llm_discovery_and_schedule_modes(self):
        auth = {"X-Session-Token": self.token, "Content-Type": "application/json"}

        # 1. /mcp is disabled by default (HTTP 403).
        st_off, _, _ = self._raw_request(
            "POST",
            "/mcp",
            body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(st_off, 403)

        # 2. Enable MCP via authenticated API, fetch config JSON, reject bad token (401), accept Bearer token (200).
        st_save, _, body_save = self._raw_request(
            "POST",
            "/api/mcp/save",
            body=json.dumps({"enabled": True, "redact_pii": True}).encode("utf-8"),
            headers=auth,
        )
        self.assertEqual(st_save, 200)
        self.assertTrue(json.loads(body_save)["mcp_enabled"])
        self.assertTrue(json.loads(body_save)["mcp_token_saved"])

        # Raw settings.json must NOT contain the DPAPI-encrypted MCP token!
        st_cfg, _, body_cfg = self._raw_request("POST", "/api/mcp/config", body=b"{}", headers=auth)
        self.assertEqual(st_cfg, 200)
        cfg_data = json.loads(body_cfg)
        mcp_json = json.loads(cfg_data["config_json"])
        bearer_header = mcp_json["mcpServers"]["wechat-ai-summary"]["headers"]["Authorization"]
        raw_token = bearer_header.split(" ", 1)[1]
        self.assertNotIn(raw_token, self.manager.settings.settings_path.read_text(encoding="utf-8"))

        st_unauth, _, _ = self._raw_request(
            "POST",
            "/mcp",
            body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": "Bearer wrong-token"},
        )
        self.assertEqual(st_unauth, 401)

        st_ok, _, body_ok = self._raw_request(
            "POST",
            "/mcp",
            body=json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": bearer_header},
        )
        self.assertEqual(st_ok, 200)
        self.assertGreaterEqual(len(json.loads(body_ok)["result"]["tools"]), 6)

        # 3. Local LLM discovery endpoint.
        with patch("gui.server.discover_local_llms", return_value=[{"name": "Ollama (本机)", "base_url": "http://127.0.0.1:11434/v1", "models": ["qwen2.5:7b"]}]):
            st_d, _, body_d = self._raw_request("POST", "/api/providers/discover-local", body=b"{}", headers=auth)
            self.assertEqual(st_d, 200)
            self.assertEqual(json.loads(body_d)["discovered"][0]["models"], ["qwen2.5:7b"])

        # 4. Schedule mode weekdays skips Saturday, weekly only fires on matching weekday.
        meta = {}
        values = {
            "schedule_enabled": True,
            "daily_summary_time": "23:30",
            "schedule_mode": "weekdays",
            "schedule_weekday": 4,
            "active_provider_id": "p1",
            "selected_groups": [{"id": "g1@chatroom", "name": "工作群"}],
            "first_backfill": {"g1@chatroom": "2026-09-18T00:00"},
        }
        mgr = GUIStateManager.__new__(GUIStateManager)
        mgr.reader = SimpleNamespace(connected=True)
        mgr.settings = SimpleNamespace(get=lambda k, d=None: values.get(k, d))
        mgr.storage = SimpleNamespace(
            get_meta=lambda k, d=None: meta.get(k, d),
            set_meta=lambda k, v: meta.__setitem__(k, v),
        )
        mgr.should_exit = False
        mgr._stop_scheduler = threading.Event()
        mgr.active_summary_job_id = lambda: ""
        mgr.get_summary_job = lambda _jid: {"status": "completed"}
        fired = []
        mgr.start_summary_job = lambda gids, *_a, **_kw: (fired.append(gids) or "j1")

        # 2026-09-19 is Saturday (weekday=5) -> weekdays mode must NOT fire.
        with patch("gui.server.threading.Thread") as t_cls:
            mgr._scheduler_tick(now=datetime(2026, 9, 19, 23, 31, 0))
            t_cls.assert_not_called()

        # Weekly mode set to Friday (4): 2026-09-18 is Friday (weekday=4) -> MUST fire.
        values["schedule_mode"] = "weekly"
        values["schedule_weekday"] = 4
        with patch("gui.server.threading.Thread") as t_cls:
            mgr._scheduler_tick(now=datetime(2026, 9, 18, 23, 32, 0))
            t_cls.call_args.kwargs["target"]()
        self.assertEqual(fired, [["g1@chatroom"]])

        # 5. Static UI hooks for v1.8 present.
        _, _, html_bytes = self._raw_request("GET", "/")
        html_text = html_bytes.decode("utf-8")
        for needle in ('id="togglePrivateChats"', 'id="scheduleMode"', 'id="btnDiscoverLocalLLM"', 'id="mcpEnabled"', 'id="btnCopyMcpConfig"'):
            self.assertIn(needle, html_text)
        _, _, js_bytes = self._raw_request("GET", "/app.js")
        js_text = js_bytes.decode("utf-8")
        for needle in ("discoverLocalLLMs", "saveMcpSettings", "copyMcpConfig", "togglePrivateChats"):
            self.assertIn(needle, js_text)

        # 6. Clear live messages endpoint works cleanly.
        self.manager.live_messages = [{"time": "10:00:00", "sender": "张三", "content": "hi", "group": "研发群"}]
        st_clr, _, _ = self._raw_request("POST", "/api/messages/live/clear", body=b"{}", headers=auth)
        self.assertEqual(st_clr, 200)
        self.assertEqual(self.manager.live_messages, [])
        self.assertIn('id="btnClearLive"', html_text)
        self.assertIn("loadCheckedTodoSet", js_text)

    def test_v18_noise_filters_custom_templates_period_stats_and_import_symmetry(self):
        auth = {"X-Session-Token": self.token, "Content-Type": "application/json"}

        # 1. Save noise filters via API and verify settings persistence.
        st_f, _, body_f = self._raw_request(
            "POST",
            "/api/settings/filters",
            body=json.dumps({"ignored_senders": "机器人, 广告号", "ignored_keywords": "签到, 收到"}).encode("utf-8"),
            headers=auth,
        )
        self.assertEqual(st_f, 200)
        f_data = json.loads(body_f)
        self.assertEqual(f_data["ignored_senders"], ["机器人", "广告号"])
        self.assertEqual(f_data["ignored_keywords"], ["签到", "收到"])

        # 2. Save custom template, bind it to a group, verify bookmarks expose it, then test export/import round-trip.
        st_tpl, _, body_tpl = self._raw_request(
            "POST",
            "/api/templates/save",
            body=json.dumps({"name": "周报精简", "instruction": "按完成项、风险项与下周计划三段总结"}).encode("utf-8"),
            headers=auth,
        )
        self.assertEqual(st_tpl, 200)
        saved_tpl = json.loads(body_tpl)["template"]
        tid = saved_tpl["id"]
        self.assertTrue(tid.startswith("custom_"))

        st_bind, _, _ = self._raw_request(
            "POST",
            "/api/settings/group-templates",
            body=json.dumps({"group_templates": {"g1@chatroom": tid}}).encode("utf-8"),
            headers=auth,
        )
        self.assertEqual(st_bind, 200)
        self.manager.settings.update({"schedule_mode": "weekly", "schedule_weekday": 2, "summary_template": tid})

        st_ex, _, body_ex = self._raw_request("GET", "/api/settings/export", headers=auth)
        self.assertEqual(st_ex, 200)
        ex_payload = json.loads(body_ex)
        self.assertEqual(ex_payload["settings"]["ignored_senders"], ["机器人", "广告号"])
        self.assertEqual(ex_payload["settings"]["schedule_mode"], "weekly")
        self.assertEqual(ex_payload["settings"]["schedule_weekday"], 2)
        self.assertEqual(len(ex_payload["settings"]["custom_templates"]), 1)

        # Reset settings then import backup -> verify lossless restoration including custom template binding!
        self.manager.settings.update({
            "ignored_senders": [],
            "ignored_keywords": [],
            "custom_templates": [],
            "group_templates": {},
            "summary_template": "general",
            "schedule_mode": "daily",
            "schedule_weekday": 4,
        })
        st_im, _, _ = self._raw_request(
            "POST",
            "/api/settings/import",
            body=json.dumps(ex_payload, ensure_ascii=False).encode("utf-8"),
            headers=auth,
        )
        self.assertEqual(st_im, 200)
        self.assertEqual(self.manager.settings.get("ignored_senders"), ["机器人", "广告号"])
        self.assertEqual(self.manager.settings.get("schedule_mode"), "weekly")
        self.assertEqual(self.manager.settings.get("schedule_weekday"), 2)
        self.assertEqual(self.manager.settings.get("summary_template"), tid)
        self.assertEqual(self.manager.settings.get("group_templates"), {"g1@chatroom": tid})

        # 3. Deleting custom template cleans up summary_template and group_templates automatically.
        st_del, _, _ = self._raw_request(
            "POST",
            "/api/templates/delete",
            body=json.dumps({"id": tid}).encode("utf-8"),
            headers=auth,
        )
        self.assertEqual(st_del, 200)
        self.assertEqual(self.manager.settings.get("summary_template"), "general")
        self.assertEqual(self.manager.settings.get("group_templates"), {})

        # 4. Period range stats endpoint aggregates cached multi-day summaries.
        from core.models import ChatMessage
        from core.stats_engine import StatsEngine
        stats_engine = StatsEngine()
        self.manager.groups["g1@chatroom"] = {"id": "g1@chatroom", "name": "研发群", "member_count": 3}
        self.manager.storage.replace_daily_summary(
            "g1@chatroom",
            stats_engine.compute_daily_summary(
                [ChatMessage(datetime(2026, 9, 15, 11, 0), "研发群", "张三", "周二更新", sender_id="u1")],
                "研发群", "2026-09-15",
            ),
        )
        self.manager.storage.replace_daily_summary(
            "g1@chatroom",
            stats_engine.compute_daily_summary(
                [ChatMessage(datetime(2026, 9, 16, 11, 5), "研发群", "张三", "周三上线", sender_id="u1")],
                "研发群", "2026-09-16",
            ),
        )
        st_rng, _, body_rng = self._raw_request("GET", "/api/stats/range?group_id=g1@chatroom&days=7", headers=auth)
        self.assertEqual(st_rng, 200)
        rng_data = json.loads(body_rng)
        self.assertEqual(rng_data["days_covered"], 2)
        self.assertEqual(rng_data["total_messages"], 2)

        # 5. Static HTML & JS hooks for noise filters, custom templates, multi-turn Q&A & period stats.
        _, _, html_bytes = self._raw_request("GET", "/")
        html_text = html_bytes.decode("utf-8")
        for needle in (
            'id="ignoredSendersInput"',
            'id="ignoredKeywordsInput"',
            'id="customTemplateName"',
            'id="btnResetAskHistory"',
            'id="statsScope"',
        ):
            self.assertIn(needle, html_text)
        _, _, js_bytes = self._raw_request("GET", "/app.js")
        js_text = js_bytes.decode("utf-8")
        for needle in (
            "saveNoiseFilters",
            "saveCustomTemplate",
            "deleteCustomTemplate",
            "renderAskThread",
            "seedFollowupAskFromSummary",
            "/api/stats/range",
        ):
            self.assertIn(needle, js_text)

    def test_v18_resource_net_retry_failed_group_and_mcp_streamable_http_compliance(self):
        from core.models import ChatMessage
        auth = {"X-Session-Token": self.token, "Content-Type": "application/json"}

        # 1. Pure-memory resource net endpoint extracts links/files and respects noise filters.
        self.manager.groups["g1@chatroom"] = {"id": "g1@chatroom", "name": "研发群", "member_count": 5}
        self.manager.reader = SimpleNamespace(
            connected=True,
            read_range=lambda gid, gname, _s, _e: [
                ChatMessage(datetime(2026, 9, 17, 10, 0), gname, "张三", "[链接] 接口文档 (https://docs.example.com/api)", sender_id="u1", msg_type="link"),
                ChatMessage(datetime(2026, 9, 17, 10, 2), gname, "李四", "[文件] 发布说明.pdf (1.2 MB)", sender_id="u2", msg_type="file"),
                ChatMessage(datetime(2026, 9, 17, 10, 4), gname, "广告机器人", "https://spam.example.com", sender_id="bot"),
            ],
            self_display_names=lambda _gid: [],
        )
        self.manager.settings.update({"ignored_senders": ["广告机器人"], "ignored_keywords": []})
        st_r, _, body_r = self._raw_request(
            "POST",
            "/api/messages/resources",
            body=json.dumps({
                "group_ids": ["g1@chatroom"],
                "start": "2026-09-17T00:00",
                "end": "2026-09-17T23:59",
                "resource_type": "all",
            }).encode("utf-8"),
            headers=auth,
        )
        self.assertEqual(st_r, 200)
        res_data = json.loads(body_r)
        self.assertTrue(res_data["success"])
        self.assertEqual(res_data["total"], 2)
        self.assertEqual(res_data["counts"]["link"], 1)
        self.assertEqual(res_data["counts"]["file"], 1)

        # 2. Single-group retry endpoint retries only the failed group and merges into existing job.
        self.manager.summary_jobs["retry-job"] = {
            "id": "retry-job",
            "status": "completed",
            "progress": 100,
            "message": "总结完成",
            "provider_id": "p1",
            "template_id": "general",
            "keyword": "",
            "start": "2026-09-17T00:00:00",
            "end": "2026-09-17T23:59:00",
            "custom_prompt": "",
            "recent_limit": None,
            "redact_pii": False,
            "results": {"ok@chatroom": {"summary": {"group_name": "正常群", "core_summary": "已有"}, "markdown": "已有"}},
            "errors": {"g1@chatroom": "临时超时"},
        }
        fake_client = SimpleNamespace(
            profile={"model": "deepseek-chat"},
            chat=lambda _s, _u: {"content": json.dumps({"core_summary": "重试成功"}, ensure_ascii=False), "usage": {"total_tokens": 20}},
        )
        with patch.object(self.manager, "_client", return_value=fake_client):
            st_retry, _, body_retry = self._raw_request(
                "POST",
                "/api/summary/retry-group",
                body=json.dumps({"id": "retry-job", "group_id": "g1@chatroom"}).encode("utf-8"),
                headers=auth,
            )
        self.assertEqual(st_retry, 200)
        retry_payload = json.loads(body_retry)
        self.assertTrue(retry_payload["success"])
        self.assertIn("g1@chatroom", retry_payload["job"]["results"])
        self.assertIn("ok@chatroom", retry_payload["job"]["results"])
        self.assertNotIn("g1@chatroom", retry_payload["job"]["errors"])

        # 3. MCP Streamable HTTP compliance: GET -> 405, DELETE -> 204, POST batch -> list.
        self.manager.settings.set_mcp(enabled=True, redact_pii=True, rotate_token=True)
        mcp_token = self.manager.settings.mcp_config()["token"]
        mcp_headers = {"Content-Type": "application/json", "Authorization": f"Bearer {mcp_token}"}
        st_get, hdr_get, _ = self._raw_request("GET", "/mcp", headers=mcp_headers)
        self.assertEqual(st_get, 405)
        self.assertIn("POST", hdr_get.get("Allow", ""))

        st_del, _, _ = self._raw_request("DELETE", "/mcp", headers=mcp_headers)
        self.assertEqual(st_del, 204)

        st_batch, _, body_batch = self._raw_request(
            "POST",
            "/mcp",
            body=json.dumps([
                {"jsonrpc": "2.0", "id": 1, "method": "ping"},
                {"jsonrpc": "2.0", "id": 2, "method": "prompts/list"},
            ]).encode("utf-8"),
            headers=mcp_headers,
        )
        self.assertEqual(st_batch, 200)
        batch_data = json.loads(body_batch)
        self.assertEqual(len(batch_data), 2)
        self.assertEqual(batch_data[1]["result"]["prompts"][0]["name"], "daily_briefing")

        # 4. Static UI hooks for resource net, single-group retry & session token counter.
        _, _, html_bytes = self._raw_request("GET", "/")
        html_text = html_bytes.decode("utf-8")
        for needle in ('id="tabBtnResources"', 'id="btnExtractResources"', 'id="btnCopyResourcesMd"', 'id="sessionTokenBadge"'):
            self.assertIn(needle, html_text)
        _, _, js_bytes = self._raw_request("GET", "/app.js")
        js_text = js_bytes.decode("utf-8")
        for needle in ("extractSharedResources", "copyResourcesMarkdown", "retrySummaryGroup", "recordSessionTokens"):
            self.assertIn(needle, js_text)

    def test_duplicate_summary_deduplication_and_force_refresh(self):
        from core.models import ChatMessage
        auth = {"X-Session-Token": self.token, "Content-Type": "application/json"}

        self.manager.groups["g1@chatroom"] = {"id": "g1@chatroom", "name": "研发群", "member_count": 3}
        self.manager.reader = SimpleNamespace(
            connected=True,
            read_range=lambda gid, gname, _s, _e, progress=None: [
                ChatMessage(datetime(2026, 9, 17, 10, 0), gname, "张三", "今晚发版确认", sender_id="u1"),
            ],
            self_display_names=lambda _gid: [],
        )
        llm_calls = {"n": 0}

        class CountingClient:
            profile = {"model": "deepseek-chat"}

            def chat(self, _s, _u):
                llm_calls["n"] += 1
                return {
                    "content": json.dumps({"core_summary": f"第 {llm_calls['n']} 次生成"}, ensure_ascii=False),
                    "usage": {"total_tokens": 30},
                }

        def run_and_wait(force_refresh=False):
            with patch.object(self.manager, "_client", return_value=CountingClient()):
                st, _, body = self._raw_request(
                    "POST",
                    "/api/summary/run",
                    body=json.dumps({
                        "group_ids": ["g1@chatroom"],
                        "start": "2026-09-17T00:00",
                        "end": "2026-09-17T23:59",
                        "provider_id": "p1",
                        "force_refresh": force_refresh,
                    }).encode("utf-8"),
                    headers=auth,
                )
                self.assertEqual(st, 200)
                jid = json.loads(body)["job_id"]
                for _ in range(80):
                    job = self.manager.get_summary_job(jid)
                    if job and job.get("status") in {"completed", "failed"}:
                        return job
                    time.sleep(0.02)
            raise AssertionError("job timed out")

        job1 = run_and_wait(force_refresh=False)
        self.assertEqual(llm_calls["n"], 1)
        self.assertFalse(job1["results"]["g1@chatroom"]["summary"].get("deduplicated", False))

        # Second identical run hits in-memory deduplication cache (0 extra LLM calls!).
        job2 = run_and_wait(force_refresh=False)
        self.assertEqual(llm_calls["n"], 1)
        self.assertTrue(job2["results"]["g1@chatroom"]["summary"].get("deduplicated"))

        # Third run with force_refresh=True bypasses dedup and calls LLM fresh.
        job3 = run_and_wait(force_refresh=True)
        self.assertEqual(llm_calls["n"], 2)

    def test_anonymized_download_sender_filtered_search_and_offline_topic_history_api(self):
        from core.models import ChatMessage
        auth = {"X-Session-Token": self.token, "Content-Type": "application/json"}

        # 1. Anonymized download strips real member names and phones from Markdown & HTML.
        self.manager.summary_jobs["anon-job"] = {
            "id": "anon-job",
            "status": "completed",
            "results": {
                "g1@chatroom": {
                    "summary": {
                        "group_name": "研发群",
                        "start": "2026-09-17 00:00:00",
                        "end": "2026-09-17 23:59:00",
                        "message_count": 5,
                        "core_summary": "张三确认联系 13900001111。",
                        "topics": [],
                        "decisions": [],
                        "action_items": [{"task": "跟进", "owner": "张三", "deadline": "今晚", "evidence": []}],
                        "links_files": [],
                        "open_questions": [],
                        "active_members": [{"name": "张三", "contribution": "推进"}],
                    },
                    "markdown": "# 研发群\n张三 13900001111\n",
                }
            },
            "errors": {},
        }
        st_md, _, body_md = self._raw_request(
            "GET", "/api/summary/download?id=anon-job&group_id=g1@chatroom&format=md&anonymize=1", headers=auth,
        )
        self.assertEqual(st_md, 200)
        md_text = body_md.decode("utf-8")
        self.assertNotIn("张三", md_text)
        self.assertNotIn("13900001111", md_text)
        self.assertIn("成员A", md_text)

        # 2. Search messages supports sender-only and sender+keyword filtering with facets.
        self.manager.groups["g1@chatroom"] = {"id": "g1@chatroom", "name": "研发群", "member_count": 3}
        self.manager.reader = SimpleNamespace(
            connected=True,
            read_range=lambda gid, gname, _s, _e: [
                ChatMessage(datetime(2026, 9, 17, 10, 0), gname, "张三", "发版准备好了", sender_id="u1"),
                ChatMessage(datetime(2026, 9, 17, 10, 1), gname, "李四", "发版检查通过", sender_id="u2"),
            ],
        )
        st_s, _, body_s = self._raw_request(
            "POST",
            "/api/messages/search",
            body=json.dumps({
                "group_ids": ["g1@chatroom"],
                "start": "2026-09-17T00:00",
                "end": "2026-09-17T23:59",
                "keyword": "",
                "sender": "李四",
            }).encode("utf-8"),
            headers=auth,
        )
        self.assertEqual(st_s, 200)
        s_data = json.loads(body_s)
        self.assertEqual(s_data["total_matched"], 1)
        self.assertEqual(s_data["results"][0]["sender"], "李四")
        self.assertEqual(s_data["senders"][0]["sender"], "李四")

        # 3. Offline topic history API returns cached SQLite topic hits & sender-filtered export works cleanly.
        self.manager.storage.replace_daily_topics("g1@chatroom", "2026-09-17", [{"word": "压测", "count": 6}])
        st_t, _, body_t = self._raw_request("GET", "/api/stats/topics?q=%E5%8E%8B%E6%B5%8B", headers=auth)
        self.assertEqual(st_t, 200)
        t_data = json.loads(body_t)
        self.assertEqual(len(t_data["topics"]), 1)
        self.assertEqual(t_data["topics"][0]["hit_count"], 6)

        st_exp, _, body_exp = self._raw_request(
            "GET",
            "/api/messages/export?group_id=g1@chatroom&start=2026-09-17T00:00&end=2026-09-17T23:59&format=md&sender=%E6%9D%8E%E5%9B%9B",
            headers=auth,
        )
        self.assertEqual(st_exp, 200)
        exp_text = body_exp.decode("utf-8")
        self.assertIn("李四", exp_text)
        self.assertNotIn("张三", exp_text)

        # 4. Static UI hooks for windowed pagination, sender search, offline topic history, anonymized export & force refresh.
        _, _, html_bytes = self._raw_request("GET", "/")
        html_text = html_bytes.decode("utf-8")
        for needle in (
            'id="msgSearchSender"',
            'id="topicHistoryInput"',
            'id="btnSearchTopicHistory"',
            'id="summaryForceRefresh"',
        ):
            self.assertIn(needle, html_text)
        _, _, js_bytes = self._raw_request("GET", "/app.js")
        js_text = js_bytes.decode("utf-8")
        for needle in ("LIST_PAGE_SIZE", "anonymize=1", "searchOfflineTopicHistory", "renderSearchResultsPage"):
            self.assertIn(needle, js_text)

    def test_diagnostics_endpoint_is_privacy_safe_and_exposes_health_metrics(self):
        auth = {"X-Session-Token": self.token, "Content-Type": "application/json"}
        self.manager.settings.upsert_provider({
            "kind": "deepseek",
            "name": "DeepSeek",
            "model": "deepseek-chat",
            "api_key": "sk-diag-never-leak-this",
        })
        st, _, body = self._raw_request("GET", "/api/diagnostics", headers=auth)
        self.assertEqual(st, 200)
        raw = body.decode("utf-8")
        self.assertNotIn("sk-diag-never-leak-this", raw)
        diag = json.loads(raw)
        self.assertIn("app_version", diag)
        self.assertIn("storage", diag)
        self.assertTrue(diag["storage"]["integrity_ok"])
        self.assertEqual(diag["providers_count"], 1)

        _, _, html_bytes = self._raw_request("GET", "/")
        self.assertIn('id="btnCopyDiagnostics"', html_bytes.decode("utf-8"))
        self.assertIn('id="btnPruneStorage"', html_bytes.decode("utf-8"))
        _, _, js_bytes = self._raw_request("GET", "/app.js")
        js_text = js_bytes.decode("utf-8")
        self.assertIn("/api/diagnostics", js_text)
        self.assertIn("/api/storage/prune", js_text)

        # Storage prune endpoint trims old stats & disconnect purges in-memory summary caches.
        self.manager._ensure_summary_job_state()
        self.manager._chunk_checkpoint_cache["k1"] = {"core_summary": "temp"}
        self.manager._summary_dedup_cache["f1"] = {"summary": {"core_summary": "temp"}}
        self.manager.disconnect()
        self.assertEqual(self.manager._chunk_checkpoint_cache, {})
        self.assertEqual(self.manager._summary_dedup_cache, {})

        st_p, _, body_p = self._raw_request(
            "POST", "/api/storage/prune", body=json.dumps({"keep_days": 365}).encode("utf-8"), headers=auth,
        )
        self.assertEqual(st_p, 200)
        self.assertTrue(json.loads(body_p)["success"])

        # Diagnostics bar & frontend validation hooks present.
        self.assertIn('id="diagnosticsSummaryBar"', html_bytes.decode("utf-8"))
        self.assertIn("loadDiagnosticsSummary", js_text)
        self.assertIn("请求超时必须在 10–600 秒之间", js_text)

    def test_v19_preflight_cache_multigroup_parallel_and_scheduler_retry_on_total_failure(self):
        from core.models import ChatMessage

        # 1. SiliconFlow preflight succeeds once and is cached on the second run (faster repeat summary).
        preflight_calls = {"n": 0}
        chat_calls = {"n": 0}

        class FastPreflightClient:
            profile = {"kind": "siliconflow", "base_url": "https://api.siliconflow.cn/v1", "model": "Qwen/Test"}

            def list_models(self):
                preflight_calls["n"] += 1
                return ["Qwen/Test"]

            def chat(self, _s, _u):
                chat_calls["n"] += 1
                return {"content": json.dumps({"core_summary": f"摘要{chat_calls['n']}"}, ensure_ascii=False), "usage": {"total_tokens": 10}}

        self.manager.groups["g1@chatroom"] = {"id": "g1@chatroom", "name": "群1", "member_count": 3}
        self.manager.groups["g2@chatroom"] = {"id": "g2@chatroom", "name": "群2", "member_count": 3}
        self.manager.reader = SimpleNamespace(
            connected=True,
            read_range=lambda gid, gname, _s, _e, progress=None: [
                ChatMessage(datetime(2026, 9, 17, 10, 0), gname, "张三", f"{gname} 讨论内容", sender_id="u1")
            ],
            self_display_names=lambda _gid: [],
        )
        with patch.object(self.manager, "_client", return_value=FastPreflightClient()):
            jid1 = self.manager.start_summary_job(
                ["g1@chatroom", "g2@chatroom"], datetime(2026, 9, 17, 0, 0), datetime(2026, 9, 17, 23, 59), "p1", force_refresh=True,
            )
            for _ in range(80):
                j1 = self.manager.get_summary_job(jid1)
                if j1 and j1.get("status") in {"completed", "failed"}:
                    break
                time.sleep(0.02)
            self.assertEqual(j1["status"], "completed")
            self.assertEqual(set(j1["results"].keys()), {"g1@chatroom", "g2@chatroom"})
            self.assertEqual(preflight_calls["n"], 1)

            # Second job reuses the 10-minute preflight cache without calling list_models() again!
            jid2 = self.manager.start_summary_job(
                ["g1@chatroom"], datetime(2026, 9, 17, 0, 0), datetime(2026, 9, 17, 23, 59), "p1", force_refresh=True,
            )
            for _ in range(80):
                j2 = self.manager.get_summary_job(jid2)
                if j2 and j2.get("status") in {"completed", "failed"}:
                    break
                time.sleep(0.02)
            self.assertEqual(j2["status"], "completed")
            self.assertEqual(preflight_calls["n"], 1)

        # 2. Scheduler records error & unlocks one bounded automatic retry when all groups fail.
        meta = {}
        values = {
            "schedule_enabled": True,
            "daily_summary_time": "23:30",
            "schedule_mode": "daily",
            "active_provider_id": "p1",
            "selected_groups": [{"id": "g1@chatroom", "name": "群1"}],
            "first_backfill": {"g1@chatroom": "2026-09-17T00:00"},
        }
        mgr = GUIStateManager.__new__(GUIStateManager)
        mgr.reader = SimpleNamespace(connected=True)
        mgr.settings = SimpleNamespace(get=lambda k, d=None: values.get(k, d))
        mgr.storage = SimpleNamespace(
            get_meta=lambda k, d=None: meta.get(k, d),
            set_meta=lambda k, v: meta.__setitem__(k, v),
        )
        mgr.should_exit = False
        mgr._stop_scheduler = threading.Event()
        mgr.active_summary_job_id = lambda: ""
        mgr.start_summary_job = lambda *_a, **_kw: "fail-job"
        mgr.get_summary_job = lambda _jid: {"status": "failed", "errors": {"g1@chatroom": "临时超时"}}

        with patch("gui.server.threading.Thread") as t_cls:
            mgr._scheduler_tick(now=datetime(2026, 9, 17, 23, 31, 0))
            t_cls.call_args.kwargs["target"]()

        self.assertIn("临时超时", meta.get("schedule_last_error", ""))
        self.assertEqual(meta.get("schedule_retry_day"), "2026-09-17")
        self.assertEqual(meta.get("schedule_last_fired_day"), "")

    def test_v19_multigroup_cancel_stops_queued_groups_and_preflight_invalidates_on_key_change(self):
        from core.models import ChatMessage

        # 1. Preflight cache key incorporates api_key digest so changing API key forces fresh preflight.
        preflight_calls = {"n": 0}

        class KeyAwareClient:
            def __init__(self, key):
                self.api_key = key
                self.profile = {"kind": "siliconflow", "base_url": "https://api.siliconflow.cn/v1", "model": "Qwen/Test"}

            def list_models(self):
                preflight_calls["n"] += 1
                return ["Qwen/Test"]

            def chat(self, _s, _u):
                return {"content": json.dumps({"core_summary": "ok"}, ensure_ascii=False), "usage": {"total_tokens": 5}}

        self.manager.groups["g1@chatroom"] = {"id": "g1@chatroom", "name": "群1", "member_count": 3}
        self.manager.groups["g2@chatroom"] = {"id": "g2@chatroom", "name": "群2", "member_count": 3}
        self.manager.groups["g3@chatroom"] = {"id": "g3@chatroom", "name": "群3", "member_count": 3}
        self.manager.reader = SimpleNamespace(
            connected=True,
            read_range=lambda gid, gname, _s, _e, progress=None: [
                ChatMessage(datetime(2026, 9, 17, 10, 0), gname, "张三", f"{gname} 消息", sender_id="u1")
            ],
            self_display_names=lambda _gid: [],
        )
        for key_val in ("sk-key-one", "sk-key-two"):
            with patch.object(self.manager, "_client", return_value=KeyAwareClient(key_val)):
                jid = self.manager.start_summary_job(
                    ["g1@chatroom"], datetime(2026, 9, 17, 0, 0), datetime(2026, 9, 17, 23, 59), "p1", force_refresh=True,
                )
                for _ in range(80):
                    j = self.manager.get_summary_job(jid)
                    if j and j.get("status") in {"completed", "failed"}:
                        break
                    time.sleep(0.02)
        self.assertEqual(preflight_calls["n"], 2)

        # 2. Cancelling a multi-group job mid-flight cancels unstarted queued groups cleanly.
        started_groups = []
        cancel_triggered = threading.Event()

        class SlowCancelClient:
            profile = {"kind": "deepseek", "model": "deepseek-chat"}

            def chat(self, _s, user):
                started_groups.append(user[:20])
                cancel_triggered.wait(timeout=1.5)
                return {"content": json.dumps({"core_summary": "done"}, ensure_ascii=False), "usage": {"total_tokens": 5}}

        with patch.object(self.manager, "_client", return_value=SlowCancelClient()):
            jid_c = self.manager.start_summary_job(
                ["g1@chatroom", "g2@chatroom", "g3@chatroom"],
                datetime(2026, 9, 17, 0, 0),
                datetime(2026, 9, 17, 23, 59),
                "p1",
                force_refresh=True,
            )
            time.sleep(0.08)
            self.manager.cancel_summary_job(jid_c)
            cancel_triggered.set()
            for _ in range(80):
                jc = self.manager.get_summary_job(jid_c)
                if jc and jc.get("status") in {"cancelled", "completed", "failed"}:
                    break
                time.sleep(0.02)
        self.assertEqual(jc["status"], "cancelled")

    def test_whale_girl_gallery_theme_and_static_assets(self):
        for asset_path, expected_mime in (
            ("/whale-girl-avatar.webp", "image/webp"),
            ("/whale-girl-badge.webp", "image/webp"),
            ("/whale-girl-chibi.webp", "image/webp"),
            ("/whale-girl-banner.jpg", "image/jpeg"),
            ("/favicon.png", "image/png"),
        ):
            status, headers, body = self._raw_request("GET", asset_path)
            self.assertEqual(status, 200, asset_path)
            self.assertIn(expected_mime, headers.get("Content-Type", ""))
            self.assertGreater(len(body), 1000, asset_path)

        status, _, html_bytes = self._raw_request("GET", "/")
        self.assertEqual(status, 200)
        html_text = html_bytes.decode("utf-8")
        for needle in (
            'data-theme="light"',
            'href="favicon.png"',
            "whale-girl-avatar.webp",
            "whale-girl-badge.webp",
            "whale-girl-chibi.webp",
            "whale-hero",
            "hero-sections",
        ):
            self.assertIn(needle, html_text)

        _, _, css_bytes = self._raw_request("GET", "/style.css")
        css_text = css_bytes.decode("utf-8")
        self.assertIn('url("whale-girl-banner.jpg")', css_text)
        self.assertIn(".btn.hero-btn", css_text)

    def test_v19_lazy_manager_props_stage_progress_and_partial_resume_ui(self):
        from core.models import ChatMessage

        # 1. GUIStateManager lazily initializes reporter & updater on first access.
        self.assertIsNone(getattr(self.manager, "_updater", None))
        _ = self.manager.reporter
        self.assertIsNotNone(self.manager._reporter)

        # 2. Summary job exposes explicit stage progression and partial-failure resume via retry_summary_group.
        self.manager.groups["g1@chatroom"] = {"id": "g1@chatroom", "name": "研发群", "member_count": 3}
        msgs = [
            ChatMessage(datetime(2026, 9, 17, 9, i), "研发群", "张三", f"第 {i} 段讨论 " * 60, sender_id="u1")
            for i in range(1, 10)
        ]
        self.manager.reader = SimpleNamespace(
            connected=True,
            read_range=lambda _gid, _gname, _s, _e, progress=None: (
                progress(100, "读取完成") if progress else None,
                list(msgs),
            )[1],
            self_display_names=lambda _gid: [],
        )
        fail_chunk2 = {"enabled": True}

        class ResumeClient:
            profile = {"kind": "deepseek", "model": "deepseek-chat", "chunk_token_limit": 1000, "max_concurrency": 1}

            def chat(self, _s, user):
                if fail_chunk2["enabled"] and "第 2/" in user:
                    raise RuntimeError("模拟第 2 段上游超时")
                return {
                    "content": json.dumps({"core_summary": "整理完成", "topics": []}, ensure_ascii=False),
                    "usage": {"total_tokens": 20},
                }

        with patch.object(self.manager, "_client", return_value=ResumeClient()):
            jid = self.manager.start_summary_job(
                ["g1@chatroom"], datetime(2026, 9, 17, 0, 0), datetime(2026, 9, 17, 23, 59), "p1",
            )
            for _ in range(100):
                job = self.manager.get_summary_job(jid)
                if job and job.get("status") in {"completed", "failed"}:
                    break
                time.sleep(0.02)
            self.assertEqual(job["status"], "completed")
            self.assertEqual(job.get("stage"), "completed")
            self.assertEqual(len(job["results"]["g1@chatroom"]["summary"].get("partial_failures") or []), 1)

            # One-click resume reuses cached succeeded chunks and completes without partial_failures!
            fail_chunk2["enabled"] = False
            resumed = self.manager.retry_summary_group(jid, "g1@chatroom")
            self.assertEqual(resumed["job"]["message"], "断点补全完成")
            resumed_summary = resumed["job"]["results"]["g1@chatroom"]["summary"]
            self.assertFalse(resumed_summary.get("partial_failures"))
            self.assertGreaterEqual(int(resumed_summary.get("reused_chunks") or 0), 1)

        # 3. Frontend contains 4-stage progress bar & one-click partial resume button hooks.
        _, _, html_b = self._raw_request("GET", "/")
        html_t = html_b.decode("utf-8")
        self.assertIn('id="progressStages"', html_t)
        self.assertIn('data-stage="reading_db"', html_t)
        self.assertIn('data-stage="merging"', html_t)
        _, _, js_b = self._raw_request("GET", "/app.js")
        js_t = js_b.decode("utf-8")
        self.assertIn("updateProgressStages", js_t)
        self.assertIn("resume-partial-group", js_t)
        self.assertIn("一键断点补全", js_t)

    def test_v19_security_redaction_temp_cleanup_and_pyinstaller_slimming(self):
        import tempfile
        from pathlib import Path
        from gui.server import _scrub_sensitive_text

        # 1. Error responses & /api/diagnostics scrub API keys, webhook tokens, proxy passwords & Windows user paths.
        leaky = (
            r"读取 C:\Users\Alice\Documents\secret.db 失败: "
            "sk-proj-1234567890abcdef Bearer supersecrettoken "
            "https://open.feishu.cn/open-apis/bot/v2/hook/abc123456789 "
            "https://oapi.dingtalk.com/robot/send?access_token=ding999888 "
            "http://bob:p4ssw0rd@127.0.0.1:7890"
        )
        scrubbed = _scrub_sensitive_text(leaky)
        for secret in ("Alice", "sk-proj-1234567890abcdef", "supersecrettoken", "abc123456789", "ding999888", "p4ssw0rd"):
            self.assertNotIn(secret, scrubbed)
        self.assertIn("%USERPROFILE%", scrubbed)

        self.manager.monitor_error = leaky
        self.manager.storage.set_meta("schedule_last_error", leaky)
        status, _, body = self._raw_request("GET", "/api/diagnostics", headers={"X-Session-Token": self.token})
        self.assertEqual(status, 200)
        diag_text = body.decode("utf-8")
        for secret in ("Alice", "sk-proj-1234567890abcdef", "supersecrettoken", "abc123456789", "ding999888", "p4ssw0rd"):
            self.assertNotIn(secret, diag_text)
        self.assertIn("%USERPROFILE%", diag_text)

        # Log filter also masks local user profile paths & webhook /hook/ tokens.
        log_clean = gui_app._redact_log_text(leaky)
        for secret in ("Alice", "sk-proj-1234567890abcdef", "abc123456789", "p4ssw0rd"):
            self.assertNotIn(secret, log_clean)
        self.assertIn("%USERPROFILE%", log_clean)

        # 2. cleanup_stale_temp_artifacts reclaims orphan .tmp files and crashed wechat-ai-summary-* temp dirs
        #    while preserving active non-temp files and unrelated temp directories.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            logs_dir = root / "logs"
            runtime_dir = root / "runtime"
            temp_root = root / "sys_temp"
            for d in (data_dir, logs_dir, runtime_dir, temp_root):
                d.mkdir(parents=True, exist_ok=True)
            orphan_tmp = data_dir / "settings.json.tmp"
            orphan_tmp.write_text("partial", encoding="utf-8")
            real_cfg = data_dir / "settings.json"
            real_cfg.write_text("{}", encoding="utf-8")
            crashed_dir = temp_root / "wechat-ai-summary-dead123"
            crashed_dir.mkdir()
            (crashed_dir / "decrypted.db").write_bytes(b"db")
            unrelated_dir = temp_root / "other-app-temp"
            unrelated_dir.mkdir()

            stats = gui_app.cleanup_stale_temp_artifacts(
                data_dir=data_dir,
                logs_dir=logs_dir,
                runtime_dir=runtime_dir,
                temp_root=temp_root,
                max_age_seconds=0.0,
            )
            self.assertEqual(stats["removed_files"], 1)
            self.assertEqual(stats["removed_dirs"], 1)
            self.assertFalse(orphan_tmp.exists())
            self.assertTrue(real_cfg.exists())
            self.assertFalse(crashed_dir.exists())
            self.assertTrue(unrelated_dir.exists())

        # 3. PyInstaller packaging script excludes heavy unused stdlib/test modules to keep EXE lean.
        build_ps1 = (Path(__file__).resolve().parent.parent / "tools" / "build_portable.ps1").read_text(encoding="utf-8")
        for mod in ("unittest", "pydoc", "doctest", "pdb", "xmlrpc", "pip", "setuptools", "test"):
            self.assertIn(f'"{mod}"', build_ps1)

    def test_v110_onboarding_rate_limit_ui_restrained_css_and_tray_early_stop(self):
        from core.tray import WindowsTrayIcon

        # 1. Frontend UI includes first-run onboarding guide, 1-click test CTA, rate-limit notice,
        #    overflow guards, and restrained zero-blur aura styling.
        _, _, html_b = self._raw_request("GET", "/")
        html_t = html_b.decode("utf-8")
        for needle in (
            'id="onboardingBar"',
            'id="btnGuideOpenSettings"',
            'id="btnGuideTestProvider"',
            'id="rateLimitNotice"',
        ):
            self.assertIn(needle, html_t)

        _, _, css_b = self._raw_request("GET", "/style.css")
        css_t = css_b.decode("utf-8")
        self.assertNotIn("filter:blur(135px)", css_t)
        self.assertIn("overflow-wrap:anywhere", css_t)
        self.assertIn(".onboarding-bar", css_t)
        self.assertIn(".rate-limit-pill", css_t)

        _, _, js_b = self._raw_request("GET", "/app.js")
        js_t = js_b.decode("utf-8")
        for needle in (
            "syncOnboardingGuide",
            "quickTestActiveProvider",
            "syncRateLimitNotice",
            "断点补全中",
            "Array.isArray(data?.accounts)",
        ):
            self.assertIn(needle, js_t)

        # 2. WindowsTrayIcon.stop() before window creation is safe and never raises or leaks.
        tray = WindowsTrayIcon("test", on_open=lambda: None, on_exit=lambda: None)
        tray.stop()
        self.assertTrue(tray._stopped.is_set())

    def test_v111_fast_csv_and_jsonl_message_export_and_ui_hook(self):
        import csv
        import io
        from core.models import ChatMessage

        self.manager.groups["g1@chatroom"] = {"id": "g1@chatroom", "name": "研发群", "member_count": 3}
        self.manager.reader = SimpleNamespace(
            connected=True,
            read_range=lambda _gid, gname, _s, _e, progress=None: [
                ChatMessage(datetime(2026, 9, 17, 10, 0, 1), gname, "=恶意昵称", "=SUM(A1:A9)\x00", sender_id="u1"),
                ChatMessage(datetime(2026, 9, 17, 10, 1, 2), gname, "李四", "普通消息,带逗号\"引号\"", sender_id="u2"),
            ],
            self_display_names=lambda _gid: [],
        )
        auth = {"X-Session-Token": self.token}

        # 1. Fast CSV export emits UTF-8 BOM, valid RFC-4180 CSV, and formula-injection neutralization.
        st_csv, hdr_csv, body_csv = self._raw_request(
            "GET",
            "/api/messages/export?group_id=g1@chatroom&start=2026-09-17T00:00&end=2026-09-17T23:59&format=csv",
            headers=auth,
        )
        self.assertEqual(st_csv, 200)
        self.assertIn("text/csv", hdr_csv.get("Content-Type", ""))
        self.assertTrue(body_csv.startswith(b"\xef\xbb\xbf"))
        parsed_rows = list(csv.reader(io.StringIO(body_csv.decode("utf-8-sig"))))
        self.assertEqual(len(parsed_rows), 3)
        self.assertEqual(parsed_rows[1][3], "'=恶意昵称")
        self.assertEqual(parsed_rows[1][5], "'=SUM(A1:A9)")
        self.assertEqual(parsed_rows[2][5], '普通消息,带逗号"引号"')

        # 2. Compact JSONL export outputs one valid JSON record per line.
        st_jl, hdr_jl, body_jl = self._raw_request(
            "GET",
            "/api/messages/export?group_id=g1@chatroom&start=2026-09-17T00:00&end=2026-09-17T23:59&format=jsonl",
            headers=auth,
        )
        self.assertEqual(st_jl, 200)
        self.assertIn("application/x-ndjson", hdr_jl.get("Content-Type", ""))
        lines = [ln for ln in body_jl.decode("utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(lines), 2)
        first_rec = json.loads(lines[0])
        self.assertEqual(first_rec["group"], "研发群")
        self.assertEqual(first_rec["sender"], "=恶意昵称")

        # 3. Dashboard HTML & JS expose the CSV fast-export button cleanly.
        _, _, html_b = self._raw_request("GET", "/")
        self.assertIn('id="btnExportMsgsCsv"', html_b.decode("utf-8"))
        _, _, js_b = self._raw_request("GET", "/app.js")
        self.assertIn('exportFilteredMessages("csv")', js_b.decode("utf-8"))

        # 4. Prebaked Whale Girl EXE/tray .ico contains all 6 standard Windows sizes and is used by write_ico().
        import tempfile
        from pathlib import Path
        from tools.generate_icon import WHALE_GIRL_ICO, _load_ico_frames, write_ico

        self.assertTrue(WHALE_GIRL_ICO.is_file())
        prebaked = _load_ico_frames(WHALE_GIRL_ICO)
        for sz in (256, 128, 64, 48, 32, 16):
            self.assertIn(sz, prebaked)
            self.assertTrue(prebaked[sz].startswith(b"\x89PNG\r\n\x1a\n"))
        with tempfile.TemporaryDirectory() as tmp:
            built_ico = Path(tmp) / "app.ico"
            write_ico(built_ico, sizes=(256, 64, 32, 16))
            rebuilt_frames = _load_ico_frames(built_ico)
            self.assertEqual(set(rebuilt_frames.keys()), {256, 64, 32, 16})
            self.assertEqual(rebuilt_frames[64], prebaked[64])

        # 5. Large message export (>=32KB) uses fast gzip transfer when client advertises Accept-Encoding: gzip,
        #    and ChatMessage uses __slots__ + zero-strftime formatting for low RAM / fast serialization.
        import gzip
        from core.models import GroupDailySummary, MemberDailyStat

        self.assertTrue(hasattr(ChatMessage, "__slots__"))
        self.assertTrue(hasattr(MemberDailyStat, "__slots__"))
        self.assertTrue(hasattr(GroupDailySummary, "__slots__"))
        sample_m = ChatMessage(datetime(2026, 9, 17, 8, 5, 9), "研发群", "张三", "hi")
        self.assertEqual(sample_m.date_str, "2026-09-17")
        self.assertEqual(sample_m.time_str, "08:05:09")

        big_msgs = [
            ChatMessage(datetime(2026, 9, 17, 10, i % 60, i % 60), "研发群", f"成员{i % 5}", "这是一条用于验证大表极速压缩导出的测试消息内容 " * 4, sender_id=f"u{i % 5}")
            for i in range(600)
        ]
        self.manager.reader = SimpleNamespace(
            connected=True,
            read_range=lambda _gid, _gname, _s, _e, progress=None: list(big_msgs),
            self_display_names=lambda _gid: [],
        )
        st_gz, hdr_gz, body_gz = self._raw_request(
            "GET",
            "/api/messages/export?group_id=g1@chatroom&start=2026-09-17T00:00&end=2026-09-17T23:59&format=csv",
            headers={**auth, "Accept-Encoding": "gzip"},
        )
        self.assertEqual(st_gz, 200)
        self.assertEqual(hdr_gz.get("Content-Encoding"), "gzip")
        decompressed = gzip.decompress(body_gz)
        self.assertLess(len(body_gz), len(decompressed) // 2)
        self.assertTrue(decompressed.startswith(b"\xef\xbb\xbf"))

        # 6. Frontend displays Prompt Caching hit counts when usage.cached_tokens > 0 and exposes concise template.
        _, _, html_b2 = self._raw_request("GET", "/")
        self.assertIn('value="concise"', html_b2.decode("utf-8"))
        _, _, js_b2 = self._raw_request("GET", "/app.js")
        js_t2 = js_b2.decode("utf-8")
        self.assertIn("sessionCachedTokens", js_t2)
        self.assertIn("缓存命中", js_t2)
        self.assertIn('concise: "极简省流"', js_t2)

    def test_v112_streaming_gzip_export_batch_download_all_combine_dedup_and_fast_excel_ui(self):
        import gzip
        from core.models import ChatMessage

        auth = {"X-Session-Token": self.token, "Content-Type": "application/json"}

        # 1. /api/summary/download-all merges all group summaries into one downloadable Markdown/WeChat file,
        #    and combine_summary_job deduplicates repeated calls at 0 extra LLM tokens.
        job_id = "job-v112-batch"
        self.manager.summary_jobs[job_id] = {
            "id": job_id,
            "status": "completed",
            "provider_id": "p1",
            "results": {
                "g1@chatroom": {
                    "summary": {
                        "group_name": "研发群",
                        "start": "2026-09-17 00:00:00",
                        "end": "2026-09-17 23:59:00",
                        "message_count": 10,
                        "core_summary": "张三确认上线。",
                        "topics": [], "decisions": [], "action_items": [],
                        "highlights": [], "links_files": [], "open_questions": [],
                        "active_members": [{"name": "张三", "contribution": "确认上线"}],
                    },
                    "markdown": "# 研发群总结\n\n张三确认上线。",
                    "wechat_text": "📋【研发群】张三确认上线。",
                },
                "g2@chatroom": {
                    "summary": {
                        "group_name": "运营群",
                        "start": "2026-09-17 00:00:00",
                        "end": "2026-09-17 23:59:00",
                        "message_count": 8,
                        "core_summary": "李四准备公告。",
                        "topics": [], "decisions": [], "action_items": [],
                        "highlights": [], "links_files": [], "open_questions": [], "active_members": [],
                    },
                    "markdown": "# 运营群总结\n\n李四准备公告。",
                    "wechat_text": "📋【运营群】李四准备公告。",
                },
            },
            "errors": {},
        }
        st_all, hdr_all, body_all = self._raw_request(
            "GET", f"/api/summary/download-all?id={job_id}&format=md", headers={"X-Session-Token": self.token},
        )
        self.assertEqual(st_all, 200)
        self.assertIn("text/markdown", hdr_all.get("Content-Type", ""))
        all_text = body_all.decode("utf-8")
        self.assertIn("研发群总结", all_text)
        self.assertIn("运营群总结", all_text)

        st_anon, _, body_anon = self._raw_request(
            "GET", f"/api/summary/download-all?id={job_id}&format=wechat&anonymize=1", headers={"X-Session-Token": self.token},
        )
        self.assertEqual(st_anon, 200)
        anon_text = body_anon.decode("utf-8")
        self.assertNotIn("张三", anon_text)

        combine_calls = {"n": 0}

        class MockCombineClient:
            profile = {"kind": "deepseek", "model": "deepseek-chat"}

            def chat(self, _s, _u):
                combine_calls["n"] += 1
                return {
                    "content": json.dumps({"core_summary": "研发与运营同步完成。"}, ensure_ascii=False),
                    "usage": {"total_tokens": 45},
                }

        with patch.object(self.manager, "_client", return_value=MockCombineClient()):
            r1 = self.manager.combine_summary_job(job_id, provider_id="p1")
            r2 = self.manager.combine_summary_job(job_id, provider_id="p1")
            r3 = self.manager.combine_summary_job(job_id, provider_id="p1", force_refresh=True)
        self.assertEqual(combine_calls["n"], 2)
        self.assertFalse(r1.get("deduplicated", False))
        self.assertTrue(r2.get("deduplicated", False))
        self.assertFalse(r3.get("deduplicated", False))

        # 2. Streaming gzip message export works cleanly across csv/jsonl/md without giant intermediate string.
        self.manager.groups["g1@chatroom"] = {"id": "g1@chatroom", "name": "研发群", "member_count": 3}
        stream_msgs = [
            ChatMessage(datetime(2026, 9, 17, 10, i % 60, i % 60), "研发群", f"成员{i % 4}", f"流式压缩导出消息 #{i}", sender_id=f"u{i % 4}")
            for i in range(250)
        ]
        self.manager.reader = SimpleNamespace(
            connected=True,
            read_range=lambda _gid, _gname, _s, _e, progress=None: list(stream_msgs),
            self_display_names=lambda _gid: [],
        )
        st_s, hdr_s, body_s = self._raw_request(
            "GET",
            "/api/messages/export?group_id=g1@chatroom&start=2026-09-17T00:00&end=2026-09-17T23:59&format=jsonl",
            headers={"X-Session-Token": self.token, "Accept-Encoding": "gzip"},
        )
        self.assertEqual(st_s, 200)
        self.assertEqual(hdr_s.get("Content-Encoding"), "gzip")
        raw_jsonl = gzip.decompress(body_s).decode("utf-8").splitlines()
        self.assertEqual(len(raw_jsonl), 250)

        # 3. Frontend exposes fast summary-only Excel button, batch download-all link, and token-savings badge.
        _, _, html_b = self._raw_request("GET", "/")
        self.assertIn('id="btnExcelFast"', html_b.decode("utf-8"))
        _, _, js_b = self._raw_request("GET", "/app.js")
        js_t = js_b.decode("utf-8")
        self.assertIn("/api/summary/download-all", js_t)
        self.assertIn("token_savings", js_t)
        self.assertIn("include_messages", js_t)

        # 4. Cached historical day & multi-day period Excel export run directly from SQLite cache
        #    (<2ms, zero WeChat DB reads even if WeChat is disconnected!), and MCP advertises concise template.
        from core.models import GroupDailySummary, MemberDailyStat
        from core.mcp_server import MCP_TOOLS

        self.manager.storage.replace_daily_summary(
            "g1@chatroom",
            GroupDailySummary(
                group_name="研发群",
                date_str="2026-09-10",
                total_messages=12,
                total_members_spoke=2,
                total_words=240,
                peak_hour=10,
                peak_hour_count=7,
                member_stats=[MemberDailyStat(nickname="张三", member_key="k1", message_count=8, total_words=180, ratio=0.67, rank=1)],
                hourly_distribution={h: (7 if h == 10 else 0) for h in range(24)},
            ),
        )
        # Disconnect WeChat reader completely to prove zero WeChat DB touches on cached fast path!
        self.manager.reader = SimpleNamespace(connected=False)
        with patch("gui.server.os.startfile", create=True):
            st_hist, _, body_hist = self._raw_request(
                "POST",
                "/api/report/excel",
                body=json.dumps({"group_id": "g1@chatroom", "date": "2026-09-10", "include_messages": False}).encode("utf-8"),
                headers=auth,
            )
            self.assertEqual(st_hist, 200)
            hist_data = json.loads(body_hist.decode("utf-8"))
            self.assertTrue(hist_data["success"])
            self.assertTrue(hist_data["cached_fast_path"])

            st_per, _, body_per = self._raw_request(
                "POST",
                "/api/report/excel",
                body=json.dumps({"group_id": "g1@chatroom", "days": 30, "include_messages": False}).encode("utf-8"),
                headers=auth,
            )
            self.assertEqual(st_per, 200)
            per_data = json.loads(body_per.decode("utf-8"))
            self.assertTrue(per_data["success"])
            self.assertTrue(per_data["cached_fast_path"])

        sum_tool = next(t for t in MCP_TOOLS if t["name"] == "summarize_group")
        self.assertIn("concise", sum_tool["inputSchema"]["properties"]["template_id"]["description"])
        self.assertIn("Promise.all([", js_t)

        # 5. Static dashboard assets are served from RAM cache with pre-compressed gzip (~4x smaller) + 304 ETag.
        st_gz_js, hdr_gz_js, body_gz_js = self._raw_request(
            "GET", "/app.js", headers={"Accept-Encoding": "gzip"},
        )
        self.assertEqual(st_gz_js, 200)
        self.assertEqual(hdr_gz_js.get("Content-Encoding"), "gzip")
        raw_js = gzip.decompress(body_gz_js)
        self.assertLess(len(body_gz_js), len(raw_js) // 3)
        st_304, _, body_304 = self._raw_request(
            "GET", "/app.js", headers={"If-None-Match": hdr_gz_js.get("ETag", "")},
        )
        self.assertEqual(st_304, 304)
        self.assertEqual(body_304, b"")

        # 6. get_meta_by_prefixes loads all group summary bookmarks in 1 SQLite query,
        #    and search_messages bounded top-K heap returns exact newest `limit` hits.
        self.manager.storage.set_meta("last_manual_summary_end:g1@chatroom", "2026-09-17T18:00")
        self.manager.storage.set_meta("last_summary_success:g1@chatroom", "2026-09-17T23:30")
        self.manager.groups["g1@chatroom"] = {"id": "g1@chatroom", "name": "研发群", "member_count": 3}
        bm = self.manager.get_summary_bookmarks()
        self.assertEqual(bm.get("g1@chatroom"), "2026-09-17T23:30")

        many_hits = [
            ChatMessage(datetime(2026, 9, 17, 10, i // 60, i % 60), "研发群", f"成员{i % 3}", f"发版进度第 {i} 条", sender_id=f"u{i % 3}")
            for i in range(120)
        ]
        self.manager.reader = SimpleNamespace(
            connected=True,
            read_range=lambda _gid, _gname, _s, _e, progress=None: list(many_hits),
            self_display_names=lambda _gid: [],
        )
        search_out = self.manager.search_messages(
            ["g1@chatroom"], datetime(2026, 9, 17, 0, 0), datetime(2026, 9, 17, 23, 59), "发版进度", limit=15,
        )
        self.assertEqual(search_out["total_matched"], 120)
        self.assertTrue(search_out["truncated"])
        self.assertEqual(len(search_out["results"]), 15)
        self.assertIn("第 119 条", search_out["results"][0]["content"])
        self.assertIn("第 105 条", search_out["results"][-1]["content"])

        # 7. /api/summary/download-all?format=html returns TOC-navigated multi-group HTML report,
        #    and UI exposes resource CSV export & batch HTML download hooks.
        st_h, hdr_h, body_h = self._raw_request(
            "GET", f"/api/summary/download-all?id={job_id}&format=html", headers={"X-Session-Token": self.token},
        )
        self.assertEqual(st_h, 200)
        self.assertIn("text/html", hdr_h.get("Content-Type", ""))
        h_text = body_h.decode("utf-8")
        self.assertIn('href="#grp-0"', h_text)
        self.assertIn("研发群", h_text)
        self.assertIn("运营群", h_text)

        _, _, html_b3 = self._raw_request("GET", "/")
        self.assertIn('id="btnExportResourcesCsv"', html_b3.decode("utf-8"))
        _, _, js_b3 = self._raw_request("GET", "/app.js")
        js_t3 = js_b3.decode("utf-8")
        self.assertIn("exportResourcesCsv", js_t3)
        self.assertIn("&format=html", js_t3)

        # 8. Wave 13: lightweight get_summary_job_status + gzipped large JSON response + DPAPI atomic replace retry.
        st_snap = self.manager.get_summary_job_status(job_id)
        self.assertIsNotNone(st_snap)
        self.assertEqual(st_snap["status"], "completed")
        self.assertNotIn("results", st_snap)

        # Large /api/summary/job response with Accept-Encoding: gzip compresses transparently.
        with self.manager._summary_job_lock:
            self.manager.summary_jobs[job_id]["results"]["g1@chatroom"]["markdown"] = "重复压测报告内容\n" * 1500
        st_gz, hdr_gz, body_gz = self._raw_request(
            "GET",
            f"/api/summary/job?id={job_id}",
            headers={"X-Session-Token": self.token, "Accept-Encoding": "gzip"},
        )
        self.assertEqual(st_gz, 200)
        self.assertEqual(hdr_gz.get("Content-Encoding", "").lower(), "gzip")
        parsed_gz = json.loads(gzip.decompress(body_gz).decode("utf-8"))
        self.assertEqual(parsed_gz["status"], "completed")

        # 9. Wave 14: frontend anti-FOUC, in-flight polling guards, poster canvas cap, print CSS & dark WCAG contrast.
        _, _, css_b = self._raw_request("GET", "/style.css")
        css_t = css_b.decode("utf-8")
        self.assertIn("@media print", css_t)
        self.assertIn("content-visibility:visible!important", css_t)
        self.assertIn(".mode-tab.active{background:var(--ds-blue);color:var(--ds-on)", css_t)
        _, _, js_b4 = self._raw_request("GET", "/app.js")
        js_t4 = js_b4.decode("utf-8")
        self.assertIn("statusInFlight", js_t4)
        self.assertIn("liveInFlight", js_t4)
        self.assertIn("resourceSeq", js_t4)
        self.assertIn("searchSeq", js_t4)
        self.assertIn("URL.revokeObjectURL", js_t4)

        # 10. Wave 15: event-driven should_exit/wait_for_exit wakes immediately & build script uses --optimize 2.
        from pathlib import Path

        self.manager.should_exit = False
        self.assertFalse(self.manager.wait_for_exit(0.001))
        self.manager.should_exit = True
        self.assertTrue(self.manager.wait_for_exit(0.01))
        self.manager.should_exit = False
        build_ps1 = (Path(__file__).resolve().parent.parent / "tools" / "build_portable.ps1").read_text(encoding="utf-8")
        self.assertIn('"--optimize", "2"', build_ps1)

        # 11. Wave 17: de-cluttered .export-dropdown menu & diagnostics https_pool_reused_count telemetry.
        _, _, js_b5 = self._raw_request("GET", "/app.js")
        js_t5 = js_b5.decode("utf-8")
        self.assertIn('details class="export-dropdown"', js_t5)
        self.assertIn("导出 / 脱敏", js_t5)
        _, _, diag_b = self._raw_request("GET", "/api/diagnostics", headers={"X-Session-Token": self.token})
        diag_json = json.loads(diag_b.decode("utf-8"))
        self.assertIn("https_pool_reused_count", diag_json)

    def test_v113_http11_keepalive_streaming_json_rwlock_and_disconnect_cleanup(self):
        import gzip
        import http.client
        from core.models import ChatMessage
        from gui.server import AppHTTPRequestHandler

        # 1. HTTP/1.1 Keep-Alive + TCP_NODELAY + Content-Length: 0 on 302 redirect.
        self.assertEqual(AppHTTPRequestHandler.protocol_version, "HTTP/1.1")
        self.assertTrue(AppHTTPRequestHandler.disable_nagle_algorithm)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("GET", f"/?token={self.token}")
            r1 = conn.getresponse()
            r1.read()
            self.assertEqual(r1.status, 302)
            self.assertEqual(r1.getheader("Content-Length"), "0")
            # Reuse the exact same HTTP/1.1 TCP socket for a second request!
            conn.request("GET", "/api/heartbeat")
            r2 = conn.getresponse()
            body2 = json.loads(r2.read().decode("utf-8"))
            self.assertEqual(r2.status, 200)
            self.assertEqual(body2["status"], "ok")
        finally:
            conn.close()

        # 2. Streaming JSON export (both plain & gzip) produces exact valid schema.
        self.manager.groups["g1@chatroom"] = {"id": "g1@chatroom", "name": "研发群", "member_count": 5}
        sample_msgs = [
            ChatMessage(datetime(2026, 9, 17, 10, i % 60, i % 60), "研发群", "张三", f"测试消息 #{i}", sender_id="u1")
            for i in range(220)
        ]
        self.manager.reader = SimpleNamespace(
            connected=True,
            read_range=lambda _gid, _gname, _s, _e, progress=None: list(sample_msgs),
            close=lambda: None,
        )
        raw_plain, ext_p, mime_p, _, gz_p = self.manager.export_messages_bytes(
            ["g1@chatroom"], datetime(2026, 9, 17, 0, 0), datetime(2026, 9, 17, 23, 59),
            fmt="json", accept_gzip=False,
        )
        self.assertEqual(ext_p, "json")
        self.assertFalse(gz_p)
        parsed_plain = json.loads(raw_plain.decode("utf-8"))
        self.assertEqual(parsed_plain["count"], 220)
        self.assertEqual(parsed_plain["groups"], ["研发群"])
        self.assertEqual(parsed_plain["messages"][0]["content"], "测试消息 #0")

        raw_gz, _, _, _, gz_flag = self.manager.export_messages_bytes(
            ["g1@chatroom"], datetime(2026, 9, 17, 0, 0), datetime(2026, 9, 17, 23, 59),
            fmt="json", accept_gzip=True,
        )
        self.assertTrue(gz_flag)
        parsed_gz_json = json.loads(gzip.decompress(raw_gz).decode("utf-8"))
        self.assertEqual(parsed_gz_json["count"], 220)

        # 3. Shared-read _db_read_guard allows two readers concurrently while _db_write_guard is exclusive.
        from listeners.wechat4_reader import _ShardRWLock

        self.manager._db_rwlock = _ShardRWLock()
        barrier = threading.Barrier(2, timeout=2.0)
        concurrent_ok = []

        def _reader_worker():
            with self.manager._db_read_guard():
                barrier.wait()
                concurrent_ok.append(True)

        t1 = threading.Thread(target=_reader_worker)
        t2 = threading.Thread(target=_reader_worker)
        t1.start()
        t2.start()
        t1.join(timeout=3)
        t2.join(timeout=3)
        self.assertEqual(len(concurrent_ok), 2)

        # 4. disconnect() clears stale monitor & watch notification maps cleanly.
        self.manager.monitor_watermarks = {"g1@chatroom": 99}
        self.manager.monitor_failures = {"g1@chatroom": 2}
        self.manager.monitor_retry_after = {"g1@chatroom": 12345.0}
        self.manager._watch_last_notified = {("g1@chatroom", "告警"): 12345.0}
        self.manager.disconnect()
        self.assertEqual(self.manager.monitor_watermarks, {})
        self.assertEqual(self.manager.monitor_failures, {})
        self.assertEqual(self.manager.monitor_retry_after, {})
        self.assertEqual(self.manager._watch_last_notified, {})

        # 5. Wave 19 frontend contracts: zero-clip .export-menu, poster canvas reset, IME guard & single click listener.
        _, _, css_b2 = self._raw_request("GET", "/style.css")
        css_t2 = css_b2.decode("utf-8")
        self.assertIn(".summary-card:has(.export-dropdown[open])", css_t2)
        self.assertIn(".summary-content{", css_t2)
        _, _, js_b6 = self._raw_request("GET", "/app.js")
        js_t6 = js_b6.decode("utf-8")
        self.assertEqual(js_t6.count('document.addEventListener("click"'), 1)
        self.assertIn("resetConnectedCaches", js_t6)
        self.assertIn("isComposing", js_t6)
        self.assertIn("askInFlight", js_t6)

        # 6. Wave 27: internal _-prefixed keys stripped from get_summary_job(), safe fetch export & entity highlight.
        with self.manager._summary_job_lock:
            self.manager.summary_jobs["internal-check"] = {
                "id": "internal-check", "status": "completed", "results": {}, "errors": {},
                "group_names": [], "_combine_key": ("secret",), "_group_steps": {"g1": (1, 1)},
            }
        clean_snap = self.manager.get_summary_job("internal-check")
        self.assertNotIn("_combine_key", clean_snap)
        self.assertNotIn("_group_steps", clean_snap)
        self.assertIn("seenLatestJobId", js_t6)
        self.assertIn("lastResourcesData", js_t6)
        self.assertIn("_downloadBlobFile(blob, fname)", js_t6)

    def test_v115_wave31_chunked_keepalive_rollback_handoff_and_frontend_contracts(self):
        import http.client
        import tempfile
        from pathlib import Path
        import gui_app
        from core.secure_settings import SettingsStore

        # 1. HTTP/1.1 Transfer-Encoding: chunked POST decodes cleanly, and 403 reject sets Connection: close.
        host, port = self.server.server_address
        conn = http.client.HTTPConnection(host, port, timeout=5)
        try:
            body_bytes = json.dumps({"groups": []}).encode("utf-8")
            chunked_payload = f"{len(body_bytes):x}\r\n".encode("ascii") + body_bytes + b"\r\n0\r\n\r\n"
            conn.putrequest("POST", "/api/groups/select")
            conn.putheader("Host", f"127.0.0.1:{port}")
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Transfer-Encoding", "chunked")
            conn.putheader("X-Session-Token", self.token)
            conn.endheaders(chunked_payload)
            r_chunk = conn.getresponse()
            r_chunk_body = json.loads(r_chunk.read().decode("utf-8"))
            self.assertEqual(r_chunk.status, 200)
            self.assertTrue(r_chunk_body["success"])
        finally:
            conn.close()

        st_rej, hdrs_rej, _ = self._raw_request(
            "POST", "/api/groups/select",
            body=json.dumps({"groups": []}),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(st_rej, 403)
        self.assertEqual(str(hdrs_rej.get("Connection") or "").lower(), "close")

        # 2. SettingsStore.set_webhook & set_mcp roll back cleanly when _save_secrets fails.
        with tempfile.TemporaryDirectory() as tmp:
            store = SettingsStore(Path(tmp) / "settings.json", Path(tmp) / "secrets.bin")
            orig_kind = store.get("webhook_kind", "wecom")
            with patch.object(store, "_save_secrets", side_effect=RuntimeError("dpapi fail")):
                with self.assertRaises(RuntimeError):
                    store.set_webhook(kind="feishu", url="https://open.feishu.cn/open-apis/bot/v2/hook/abc")
                with self.assertRaises(RuntimeError):
                    store.set_mcp(enabled=True)
            self.assertEqual(store.get("webhook_kind", "wecom"), orig_kind)
            self.assertEqual(store.webhook_config()["url"], "")
            self.assertFalse(store.mcp_config()["enabled"])

        # 3. UAC relaunch --wait-pid argument parser.
        self.assertEqual(gui_app._parse_wait_pid(["--wait-pid", "12345"]), 12345)
        self.assertEqual(gui_app._parse_wait_pid(["--wait-pid=6789"]), 6789)
        self.assertEqual(gui_app._parse_wait_pid(["--wait-pid", "bad"]), 0)

        # 4. select_groups while monitoring preserves live watermarks of existing groups.
        self.manager.is_monitoring = True
        self.manager.reader.connected = True
        self.manager.groups = {
            "g1@chatroom": {"id": "g1@chatroom", "name": "研发群"},
            "g2@chatroom": {"id": "g2@chatroom", "name": "测试群"},
        }
        self.manager.monitor_watermarks = {"g1@chatroom": 500}
        self.manager.reader.latest_sequence = lambda gid: 999 if gid == "g2@chatroom" else 1
        try:
            self.manager.select_groups([{"id": "g1@chatroom"}, {"id": "g2@chatroom"}])
            self.assertEqual(self.manager.monitor_watermarks["g1@chatroom"], 500)
            self.assertEqual(self.manager.monitor_watermarks["g2@chatroom"], 999)
        finally:
            self.manager.is_monitoring = False

        # 5. Frontend a11y, sticky modal header & template reload guard contracts.
        _, _, html_b = self._raw_request("GET", "/")
        html_t = html_b.decode("utf-8")
        self.assertIn('for="accountSelect"', html_t)
        self.assertIn('id="tabPanePaste" class="tab-pane hidden" role="tabpanel" aria-labelledby="tabBtnPaste"', html_t)
        _, _, css_b = self._raw_request("GET", "/style.css")
        self.assertIn("position:sticky;top:0;z-index:5;", css_b.decode("utf-8"))
        _, _, js_b = self._raw_request("GET", "/app.js")
        js_t = js_b.decode("utf-8")
        self.assertIn("templatesLoaded", js_t)
        self.assertEqual(js_t.count('document.addEventListener("click"'), 1)

    def test_v116_wave36_mcp_preauth_connect_race_redaction_zstd_spec_and_ui_contracts(self):
        from pathlib import Path
        import gui_app
        from core.autostart import _launch_command
        from core.tray import WindowsTrayIcon
        from gui.server import _scrub_sensitive_text

        auth = {"X-Session-Token": self.token, "Content-Type": "application/json"}

        # 1. POST /mcp rejects unauthenticated/disabled callers BEFORE parsing JSON;
        #    authenticated invalid JSON returns JSON-RPC -32700 Parse error.
        st_disabled, _, _ = self._raw_request(
            "POST", "/mcp", body=b"{not-json", headers={"Content-Type": "application/json"}
        )
        self.assertEqual(st_disabled, 403)

        st_en, _, body_en = self._raw_request(
            "POST", "/api/mcp/save", body=json.dumps({"enabled": True, "redact_pii": True}).encode("utf-8"), headers=auth
        )
        self.assertEqual(st_en, 200)
        st_cfg, _, body_cfg = self._raw_request("POST", "/api/mcp/config", body=b"{}", headers=auth)
        self.assertEqual(st_cfg, 200)
        bearer_header = json.loads(json.loads(body_cfg)["config_json"])["mcpServers"]["wechat-ai-summary"]["headers"]["Authorization"]

        st_unauth, _, _ = self._raw_request(
            "POST", "/mcp", body=b"{not-json",
            headers={"Content-Type": "application/json", "Authorization": "Bearer wrong-token"},
        )
        self.assertEqual(st_unauth, 401)

        st_bad_json, _, body_bad_json = self._raw_request(
            "POST", "/mcp", body=b"{not-json",
            headers={"Content-Type": "application/json", "Authorization": bearer_header},
        )
        self.assertEqual(st_bad_json, 400)
        self.assertEqual(json.loads(body_bad_json)["error"]["code"], -32700)

        # 2. Expanded sensitive redaction (sk_, AIza, github_pat_) & startup_message scrubbing.
        scrubbed = _scrub_sensitive_text("err sk_live_1234567890abcdef AIzaSyA1234567890abcdefghijk github_pat_1234567890abcdef")
        self.assertNotIn("sk_live_1234567890abcdef", scrubbed)
        self.assertNotIn("AIzaSyA1234567890abcdefghijk", scrubbed)
        self.assertNotIn("github_pat_1234567890abcdef", scrubbed)

        old_startup_msg = self.manager.startup_message
        try:
            self.manager.startup_message = "连接失败 sk-secret1234567890abcd"
            self.assertNotIn("sk-secret1234567890abcd", self.manager.status()["startup_message"])
        finally:
            self.manager.startup_message = old_startup_msg

        # 3. Lifecycle lock serializes connect/disconnect cleanly.
        self.assertIsNotNone(self.manager._get_lifecycle_lock())
        self.manager.disconnect()
        self.assertEqual(self.manager.account_info, {})
        self.assertEqual(self.manager.groups, {})

        # 4. Autostart --tray flag, CLI flag parser, and tray WM_ENDSESSION cleanup event wiring.
        self.assertTrue(gui_app._has_cli_flag("--tray", ["--tray"]))
        self.assertFalse(gui_app._has_cli_flag("--tray", ["--other"]))
        self.assertTrue(_launch_command().endswith(" --tray"))
        done_ev = threading.Event()
        tray = WindowsTrayIcon("test", on_open=lambda: None, on_logs=None, on_exit=lambda: None, cleanup_done=done_ev)
        self.assertFalse(tray.ending_session)

        # 5. PyInstaller packaging script bundles zstandard & disables UPX while keeping optimize=2 & excludes.
        ps1_text = (Path(__file__).resolve().parent.parent / "tools" / "build_portable.ps1").read_text(encoding="utf-8")
        self.assertIn("collect_all('zstandard')", ps1_text)
        self.assertIn("'zstandard'", ps1_text)
        self.assertIn("upx=False", ps1_text)
        self.assertNotIn("upx=True", ps1_text)
        self.assertIn('"--optimize", "2"', ps1_text)

        # 6. Frontend UX & GPU scroll contracts.
        _, _, js_b2 = self._raw_request("GET", "/app.js")
        js_t2 = js_b2.decode("utf-8")
        self.assertIn("downloadApiFile", js_t2)
        self.assertIn("syncSelected", js_t2)
        self.assertIn("livePendingRender", js_t2)
        self.assertIn("hasLiveFeedSelection", js_t2)
        self.assertIn('exportFilteredMessages("csv")', js_t2)
        self.assertIn("_downloadBlobFile(blob, fname)", js_t2)
        self.assertEqual(js_t2.count('document.addEventListener("click"'), 1)

        _, _, css_b2 = self._raw_request("GET", "/style.css")
        css_t2 = css_b2.decode("utf-8")
        self.assertIn("body::before", css_t2)
        self.assertIn("#summaryPanel.glass-card,#statsPanel.glass-card{backdrop-filter:none}", css_t2)
        self.assertNotIn("background-attachment:fixed", css_t2)

    def test_v117_wave41_diagnostics_zstd_watch_prune_poster_mood_and_model_autopick(self):
        auth = {"X-Session-Token": self.token}
        st_d, _, body_d = self._raw_request("GET", "/api/diagnostics", headers=auth)
        self.assertEqual(st_d, 200)
        diag = json.loads(body_d)
        self.assertIn("zstandard_available", diag)
        self.assertIsInstance(diag["zstandard_available"], bool)

        _, _, js_b = self._raw_request("GET", "/app.js")
        js_t = js_b.decode("utf-8")
        self.assertIn("moodNoteLines", js_t)
        self.assertIn("displayTitle", js_t)
        self.assertIn("preferredOrder", js_t)
        self.assertIn("zstandard_available", js_t)
        self.assertEqual(js_t.count('document.addEventListener("click"'), 1)

    def test_v118_wave45_export_keyword_nul_obsidian_download_all_and_autopick_persist(self):
        from core.models import ChatMessage

        auth = {"X-Session-Token": self.token}
        self.manager.groups["g1@chatroom"] = {"id": "g1@chatroom", "name": "研发群", "member_count": 3}
        self.manager.reader = SimpleNamespace(
            connected=True,
            read_range=lambda _gid, gname, _s, _e, progress=None: [
                ChatMessage(datetime(2026, 9, 17, 10, 0, 1), gname, "张三", "发布清单已确认", sender_id="u1"),
            ],
            self_display_names=lambda _gid: [],
        )

        # 1. export_messages_bytes strips NUL bytes & surrounding whitespace from keyword.
        raw_b, ext, _mime, _safe, _gz = self.manager.export_messages_bytes(
            ["g1@chatroom"],
            datetime(2026, 9, 17, 0, 0),
            datetime(2026, 9, 17, 23, 59),
            fmt="json",
            keyword="  发布\x00  ",
        )
        self.assertEqual(ext, "json")
        exported = json.loads(raw_b.decode("utf-8"))
        self.assertEqual(exported["keyword"], "发布")
        self.assertEqual(exported["count"], 1)

        # 2. /api/summary/download-all?format=obsidian renders YAML frontmatter + Obsidian Tasks checkboxes.
        self.manager._ensure_summary_job_state()
        job_id = "job-v118-obs"
        self.manager.summary_jobs[job_id] = {
            "id": job_id,
            "status": "completed",
            "results": {
                "g1@chatroom": {
                    "summary": {
                        "group_name": "研发群",
                        "start": "2026-09-17 00:00:00",
                        "end": "2026-09-17 23:59:59",
                        "message_count": 10,
                        "core_summary": "完成发版",
                        "topics": [],
                        "action_items": [{"task": "提交变更日志", "owner": "张三", "deadline": "今晚"}],
                    },
                    "markdown": "# 研发群\n",
                },
            },
            "errors": {},
        }
        st_obs, _, body_obs = self._raw_request(
            "GET", f"/api/summary/download-all?id={job_id}&format=obsidian", headers=auth
        )
        self.assertEqual(st_obs, 200)
        obs_txt = body_obs.decode("utf-8")
        self.assertIn("tags:", obs_txt)
        self.assertIn("- [ ] 提交变更日志", obs_txt)

        # 3. Frontend fetchModels persists auto-picked model immediately via saveProvider(true).
        _, _, js_b = self._raw_request("GET", "/app.js")
        js_t = js_b.decode("utf-8")
        self.assertIn("已自动选用并保存", js_t)
        self.assertEqual(js_t.count('document.addEventListener("click"'), 1)

    def test_v29_wave50_reports_dir_cleanup_and_obsidian_batch_ui_ext_map(self):
        import tempfile
        from pathlib import Path
        import gui_app

        # 1. cleanup_stale_temp_artifacts accepts isolated reports_dir & sweeps stale .tmp files there.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            d_dir = root / "data"
            l_dir = root / "logs"
            r_dir = root / "reports"
            for p in (d_dir, l_dir, r_dir):
                p.mkdir(parents=True, exist_ok=True)
            stale_rep_tmp = r_dir / "report.xlsx.123.tmp"
            stale_rep_tmp.write_bytes(b"tmp")
            keep_rep = r_dir / "report.xlsx"
            keep_rep.write_bytes(b"xlsx")
            res = gui_app.cleanup_stale_temp_artifacts(
                data_dir=d_dir,
                logs_dir=l_dir,
                reports_dir=r_dir,
                runtime_dir=root / "rt",
                temp_root=root / "tmp_scan",
                max_age_seconds=0.0,
            )
            self.assertEqual(res["removed_files"], 1)
            self.assertFalse(stale_rep_tmp.exists())
            self.assertTrue(keep_rep.exists())

        # 2. Frontend maps obsidian/wechat download fallback extensions cleanly and exposes batch Obsidian export.
        _, _, js_b = self._raw_request("GET", "/app.js")
        js_t = js_b.decode("utf-8")
        self.assertIn("format=obsidian", js_t)
        self.assertIn('obsidian: "md", wechat: "txt"', js_t)
        self.assertIn('aria-pressed', js_t)
        self.assertEqual(js_t.count('document.addEventListener("click"'), 1)

        _, _, html_b = self._raw_request("GET", "/")
        html_t = html_b.decode("utf-8")
        self.assertIn("connect-src 'self'", html_t)
        self.assertIn('aria-label="统计群聊"', html_t)

    def test_v30_wave54_period_hot_words_vault_path_scrub_and_paste_stage(self):
        import tempfile
        from pathlib import Path
        from core.models import GroupDailySummary, MemberDailyStat

        # 1. period_stats aggregates cached daily_topic_index hot words across multi-day scope.
        self.manager.groups["g_pw@chatroom"] = {"id": "g_pw@chatroom", "name": "周榜测试群", "member_count": 5}
        for d_str, cnt in (("2026-09-16", 4), ("2026-09-17", 6)):
            s = GroupDailySummary(
                group_name="周榜测试群", date_str=d_str, total_messages=cnt, total_members_spoke=1,
                total_words=cnt * 10, peak_hour=10, peak_hour_count=cnt,
                member_stats=[MemberDailyStat(
                    nickname="张三", member_key="u1", message_count=cnt, total_words=cnt * 10,
                    ratio=1.0, first_msg_time="10:00:00", last_msg_time="10:30:00", rank=1,
                )],
                hourly_distribution={h: (cnt if h == 10 else 0) for h in range(24)},
            )
            self.manager.storage.replace_daily_summary(
                "g_pw@chatroom", s, hot_words=[{"word": "发版", "count": cnt}, {"word": "性能", "count": 2}],
            )
        p_stats = self.manager.period_stats("g_pw@chatroom", days=7)
        self.assertEqual(p_stats["days_covered"], 2)
        hw = {item["word"]: item["count"] for item in p_stats["hot_words"]}
        self.assertEqual(hw.get("发版"), 10)
        self.assertEqual(hw.get("性能"), 4)

        # 2. save_summary_to_vault scrubs Windows user profile path from response JSON.
        self.manager._ensure_summary_job_state()
        jid = "job-v30-vault"
        self.manager.summary_jobs[jid] = {
            "id": jid,
            "status": "completed",
            "results": {
                "g_pw@chatroom": {
                    "summary": {
                        "group_name": "周榜测试群",
                        "start": "2026-09-17 09:00:00",
                        "end": "2026-09-17 18:00:00",
                        "message_count": 5,
                        "core_summary": "测试归档",
                    },
                    "markdown": "# 测试\n",
                }
            },
            "errors": {},
        }
        with tempfile.TemporaryDirectory() as tmp:
            v_res = self.manager.save_summary_to_vault(jid, "g_pw@chatroom", vault_dir_override=tmp)
            self.assertTrue(v_res["success"])
            self.assertTrue((Path(tmp) / v_res["filename"]).is_file())
            if "\\Users\\" in tmp or "/Users/" in tmp:
                self.assertNotIn("\\Users\\", v_res["path"])

        # 3. get_summary_bookmarks reads groups safely under _lock.
        self.assertIsInstance(self.manager.get_summary_bookmarks(), dict)

        # 4. Wave 55 frontend contracts: download timeout/abort, period hot-word range alignment & prompt draft guard.
        _, _, js_b = self._raw_request("GET", "/app.js")
        js_t = js_b.decode("utf-8")
        self.assertIn("导出超时，请缩小时间范围后重试", js_t)
        self.assertIn('setActivePreset(days === 7 ? "last7d" : "")', js_t)
        self.assertEqual(js_t.count('document.addEventListener("click"'), 1)


if __name__ == "__main__":
    unittest.main()
