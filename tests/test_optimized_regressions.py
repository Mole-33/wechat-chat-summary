"""Regression tests covering security hardening, concurrency, storage, reporting, cancellation, and scheduler fixes.

Runs cleanly with ``pytest`` or ``python -m unittest`` without network access or live WeChat.
"""

from __future__ import annotations

import contextlib
import hashlib
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from unittest import mock

import openpyxl

from core.ai_client import CompatibleAIClient, _allows_empty_api_key, _build_proxy_url
from core.models import ChatMessage, GroupDailySummary
from core.reporter import MAX_COL_WIDTH, ReportGenerator, _sanitize_excel_text
from core.secure_settings import SettingsStore
from core.stats_engine import StatsEngine
from core.storage import StorageManager
from core.summarizer import SummaryCancelledError, chunk_messages, summarize_messages
from core.updater import _is_allowed_update_url, _is_valid_sha256
from gui.server import GUIStateManager, create_gui_server


class TestSecurityAndSettings(unittest.TestCase):
    def test_proxy_url_credentials_stripped_and_get_proxy_config_thread_safe(self):
        dpapi_ctx = (
            contextlib.nullcontext()
            if sys.platform == "win32"
            else contextlib.ExitStack()
        )
        with dpapi_ctx as stack, tempfile.TemporaryDirectory() as tmp:
            if sys.platform != "win32":
                stack.enter_context(mock.patch("core.secure_settings.protect_bytes", side_effect=lambda b: b"ENC:" + b))
                stack.enter_context(mock.patch("core.secure_settings.unprotect_bytes", side_effect=lambda b: b[4:]))
            store = SettingsStore(Path(tmp) / "settings.json", Path(tmp) / "secrets.bin")
            store.set_proxy("http://alice:s3cr3t@127.0.0.1:7890")
            self.assertEqual(store.get("proxy_url"), "http://127.0.0.1:7890")
            self.assertEqual(store.get("proxy_username"), "alice")
            cfg = store.get_proxy_config()
            self.assertEqual(cfg["proxy_url"], "http://127.0.0.1:7890")
            self.assertEqual(cfg["proxy_username"], "alice")
            self.assertEqual(cfg["proxy_password"], "s3cr3t")

            raw_settings = (Path(tmp) / "settings.json").read_text(encoding="utf-8")
            self.assertNotIn("s3cr3t", raw_settings)

            store.set_proxy("http://127.0.0.1:7890", "alice", clear_password=True)
            self.assertEqual(store.get_proxy_config()["proxy_password"], "")

    def test_updater_domain_allowlist_and_sha256_validation(self):
        self.assertTrue(_is_allowed_update_url("https://github.com/Mole-33/wechat-chat-summary/releases/download/v1.1/app.zip"))
        self.assertTrue(_is_allowed_update_url("https://objects.githubusercontent.com/github-production-release-asset/foo.zip"))
        self.assertFalse(_is_allowed_update_url("http://github.com/Mole-33/wechat-chat-summary/releases/download/v1.1/app.zip"))
        self.assertFalse(_is_allowed_update_url("https://evil.example.com/app.zip"))
        self.assertTrue(_is_valid_sha256(hashlib.sha256(b"ok").hexdigest()))
        self.assertFalse(_is_valid_sha256("not-a-sha256"))

    def test_ai_client_local_keyless_and_proxy_auth_encoding(self):
        self.assertTrue(_allows_empty_api_key({"kind": "custom"}, "http://127.0.0.1:11434/v1"))
        self.assertTrue(_allows_empty_api_key({"kind": "custom"}, "http://localhost:8000/v1"))
        self.assertFalse(_allows_empty_api_key({"kind": "openai"}, "https://api.openai.com/v1"))
        self.assertEqual(
            _build_proxy_url("http://127.0.0.1:7890", "user@a", "p@ss:1"),
            "http://user%40a:p%40ss%3A1@127.0.0.1:7890",
        )
        client = CompatibleAIClient({"kind": "custom", "base_url": "http://127.0.0.1:11434/v1", "model": "qwen2.5"})
        self.assertEqual(client.profile["base_url"], "http://127.0.0.1:11434/v1")


class TestSummarizerStorageAndReports(unittest.TestCase):
    def test_chunk_messages_supports_small_limits(self):
        msgs = [
            ChatMessage(
                timestamp=datetime(2026, 12, 20, 10, i % 60),
                group_name="测试群",
                sender_nickname=f"用户{i}",
                content="hello world " * 5,
            )
            for i in range(6)
        ]
        chunks = chunk_messages(msgs, limit=20)
        self.assertGreater(len(chunks), 1)

    def test_cooperative_summary_cancellation(self):
        ev = threading.Event()
        ev.set()
        msgs = [ChatMessage(datetime(2026, 12, 20, 10, 0), "测试群", "张三", "测试消息")]
        dummy_client = mock.MagicMock()
        dummy_client.profile = {}
        with self.assertRaises(SummaryCancelledError):
            summarize_messages(
                dummy_client,
                "测试群",
                datetime(2026, 12, 20, 9, 0),
                datetime(2026, 12, 20, 11, 0),
                msgs,
                cancel_event=ev,
            )
        dummy_client.chat.assert_not_called()

    def test_storage_wal_and_renamed_group_dedup(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "stats.db"
            storage = StorageManager(db)
            storage.replace_daily_summary(
                "12345@chatroom",
                GroupDailySummary(
                    group_name="旧群名",
                    date_str="2026-12-19",
                    total_messages=10,
                    total_members_spoke=3,
                    total_words=100,
                ),
            )
            storage.replace_daily_summary(
                "12345@chatroom",
                GroupDailySummary(
                    group_name="新群名",
                    date_str="2026-12-20",
                    total_messages=25,
                    total_members_spoke=5,
                    total_words=250,
                ),
            )
            groups = [g for g in storage.get_all_groups() if g["group_id"] == "12345@chatroom"]
            self.assertEqual(len(groups), 1)
            self.assertEqual(groups[0]["group_name"], "新群名")

    def test_excel_formula_injection_illegal_chars_and_stats_filtering(self):
        self.assertEqual(_sanitize_excel_text("=CMD|' /C calc'!A0"), "'=CMD|' /C calc'!A0")
        self.assertEqual(_sanitize_excel_text("+1+1"), "'+1+1")
        self.assertEqual(_sanitize_excel_text("hello\x00world"), "helloworld")

        engine = StatsEngine()
        now = datetime(2026, 12, 20, 12, 0)
        msgs = [
            ChatMessage(now, "测试群", "=张三", "正常讨论项目进度"),
            ChatMessage(now, "测试群", "系统", '"张三"撤回了一条消息'),
            ChatMessage(now, "测试群", "系统", '你邀请"李四"加入了群聊'),
            ChatMessage(now, "测试群", "李四", "刚才撤回了一条消息是因为打错字了"),
        ]
        summary = engine.compute_daily_summary(msgs, "测试群", "2026-12-20")
        self.assertEqual(summary.total_messages, 2)

        with tempfile.TemporaryDirectory() as tmp:
            gen = ReportGenerator(Path(tmp))
            out_xlsx = gen.export_to_excel(summary, msgs)
            self.assertTrue(out_xlsx.exists())
            wb = openpyxl.load_workbook(out_xlsx)
            try:
                self.assertIn("今日排行与概览", wb.sheetnames)
                for ws in wb.worksheets:
                    for dim in ws.column_dimensions.values():
                        if dim.width is not None:
                            self.assertLessEqual(dim.width, MAX_COL_WIDTH)
            finally:
                wb.close()


class TestGUIServerSecurityAndScheduler(unittest.TestCase):
    def test_http_csp_header_and_token_enforcement(self):
        token = "test-session-token-123456"
        manager = GUIStateManager(start_scheduler=False)
        server = create_gui_server(port=0, session_token=token, state_manager=manager)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                opener.open(f"http://127.0.0.1:{port}/api/status", timeout=5)
            self.assertEqual(ctx.exception.code, 403)
            ctx.exception.close()

            with opener.open(f"http://127.0.0.1:{port}/", timeout=5) as resp:
                csp = resp.headers.get("Content-Security-Policy", "")
                self.assertIn("frame-ancestors 'none'", csp)
                self.assertIn("script-src 'self'", csp)
        finally:
            server.shutdown()
            server.server_close()
            manager.cleanup()

    def test_scheduler_15_minute_catchup_window(self):
        manager = GUIStateManager(start_scheduler=False)
        try:
            with mock.patch.object(type(manager.reader), "connected", new_callable=mock.PropertyMock, return_value=True):
                with mock.patch.object(manager.settings, "get", side_effect=lambda k, d=None: {
                    "schedule_enabled": True,
                    "daily_summary_time": "23:30",
                    "active_provider_id": "p1",
                    "selected_groups": [{"id": "g1", "name": "群1"}],
                    "first_backfill": {"g1": "2026-12-20T00:00:00"},
                }.get(k, d)):
                    with mock.patch.object(manager.storage, "get_meta", return_value=""), \
                         mock.patch.object(manager.storage, "set_meta") as set_meta_mock, \
                         mock.patch("gui.server.threading.Thread") as thread_mock:
                        manager._scheduler_tick(now=datetime(2026, 12, 20, 23, 40, 0))
                        set_meta_mock.assert_called_once_with("schedule_last_fired_day", "2026-12-20")
                        thread_mock.return_value.start.assert_called_once()

                    with mock.patch.object(manager.storage, "get_meta", return_value=""), \
                         mock.patch.object(manager.storage, "set_meta") as set_meta_mock, \
                         mock.patch("gui.server.threading.Thread") as thread_mock:
                        manager._scheduler_tick(now=datetime(2026, 12, 20, 23, 50, 0))
                        set_meta_mock.assert_not_called()
                        thread_mock.return_value.start.assert_not_called()
        finally:
            manager.cleanup()

    def test_notifications_sanitizes_and_truncates(self):
        from core.notifications import _clean_text, notify

        self.assertEqual(_clean_text("标题\x00\x07内容", 20), "标题内容")
        self.assertEqual(_clean_text("第一行\r\n第二行", 20, single_line=True), "第一行 第二行")
        long_text = "A" * 300
        cleaned = _clean_text(long_text, 100)
        self.assertEqual(len(cleaned), 100)
        self.assertTrue(cleaned.endswith("…"))
        # Must never raise even on non-Windows or missing winotify.
        notify("测试", "消息", non_blocking=False)


if __name__ == "__main__":
    unittest.main()
