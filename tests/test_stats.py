import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from core.models import ChatMessage
from core.secure_settings import SettingsStore
from core.stats_engine import StatsEngine
from core.storage import StorageManager
from core.summarizer import _parse_json, chunk_messages, estimate_tokens, summarize_messages, summary_to_markdown


class TestStatsAndPrivacy(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "stats.db"
        self.storage = StorageManager(self.db_path)
        self.engine = StatsEngine()

    def tearDown(self):
        self.tmp.cleanup()

    def messages(self):
        return [
            ChatMessage(datetime(2026, 9, 17, 9, 0), "测试群", "张三", "确认今天发布"),
            ChatMessage(datetime(2026, 9, 17, 9, 3), "测试群", "李四", "我负责回归测试"),
            ChatMessage(datetime(2026, 9, 17, 10, 0), "测试群", "系统", "王五加入了群聊"),
        ]

    def test_aggregate_storage_never_creates_message_body_table(self):
        summary = self.engine.compute_daily_summary(self.messages(), "测试群", "2026-09-17")
        self.storage.replace_daily_summary("room@chatroom", summary)
        loaded = self.storage.get_daily_summary("room@chatroom", "2026-09-17")
        self.assertEqual(loaded.total_messages, 2)
        self.assertEqual(loaded.member_stats[0].message_count, 1)
        conn = sqlite3.connect(self.db_path)
        try:
            schema = " ".join(row[0] for row in conn.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL"))
            self.assertNotIn("content", schema.lower())
            self.assertNotIn("message_body", schema.lower())
        finally:
            conn.close()

    def test_token_counting_and_chunks(self):
        messages = self.messages()[:2]
        self.assertGreater(estimate_tokens("中文 test"), 0)
        self.assertEqual(len(chunk_messages(messages, limit=20)), 2)

    def test_same_or_unknown_names_do_not_merge_different_senders(self):
        messages = [
            ChatMessage(
                datetime(2026, 9, 17, 9, 0), "测试群", "同名", "第一条",
                sender_id="wxid_one",
            ),
            ChatMessage(
                datetime(2026, 9, 17, 9, 1), "测试群", "同名", "第二条",
                sender_id="wxid_two",
            ),
            ChatMessage(
                datetime(2026, 9, 17, 9, 2), "测试群", "未知成员", "第三条",
                sender_id="101",
            ),
            ChatMessage(
                datetime(2026, 9, 17, 9, 3), "测试群", "未知成员", "第四条",
                sender_id="102",
            ),
            ChatMessage(
                datetime(2026, 9, 17, 9, 4), "测试群", "同名", "第五条",
                sender_id="nickname:同名",
            ),
            ChatMessage(
                datetime(2026, 9, 17, 9, 5), "测试群", "同名", "第六条",
            ),
        ]
        summary = self.engine.compute_daily_summary(messages, "测试群", "2026-09-17")
        self.assertEqual(summary.total_members_spoke, 6)
        self.assertEqual([item.message_count for item in summary.member_stats], [1, 1, 1, 1, 1, 1])
        self.storage.replace_daily_summary("room@chatroom", summary)
        loaded = self.storage.get_daily_summary("room@chatroom", "2026-09-17")
        self.assertEqual(loaded.total_members_spoke, 6)
        self.assertEqual(len(loaded.member_stats), 6)
        self.assertEqual(len({item.member_key for item in loaded.member_stats}), 6)
        self.assertFalse(any("wxid" in item.member_key for item in loaded.member_stats))

    def test_legacy_nickname_keyed_member_stats_are_migrated(self):
        legacy_path = Path(self.tmp.name) / "legacy.db"
        conn = sqlite3.connect(legacy_path)
        conn.execute(
            """CREATE TABLE daily_member_stats (
                group_id TEXT NOT NULL, date_str TEXT NOT NULL, nickname TEXT NOT NULL,
                message_count INTEGER NOT NULL, total_words INTEGER NOT NULL,
                first_time TEXT, last_time TEXT, rank_no INTEGER NOT NULL,
                PRIMARY KEY (group_id, date_str, nickname)
            )"""
        )
        conn.execute(
            "INSERT INTO daily_member_stats VALUES(?,?,?,?,?,?,?,?)",
            ("room", "2026-09-16", "历史昵称", 3, 12, "09:00", "10:00", 1),
        )
        conn.commit()
        conn.close()

        StorageManager(legacy_path)
        conn = sqlite3.connect(legacy_path)
        try:
            columns = [row[1] for row in conn.execute("PRAGMA table_info(daily_member_stats)")]
            row = conn.execute("SELECT member_key,nickname FROM daily_member_stats").fetchone()
        finally:
            conn.close()
        self.assertIn("member_key", columns)
        self.assertEqual(row, ("legacy:历史昵称", "历史昵称"))

    def test_markdown_contains_fixed_sections_and_evidence(self):
        data = {
            "group_name": "测试群", "start": "2026-09-17 00:00:00", "end": "2026-09-17 13:00:00", "message_count": 2,
            "core_summary": "确定发布安排。", "topics": [],
            "decisions": [{"text": "今天发布", "evidence": [{"sender": "张三", "time": "09:00", "quote": "确认今天发布"}]}],
            "action_items": [], "links_files": [], "open_questions": [], "active_members": [],
        }
        md = summary_to_markdown(data)
        self.assertIn("## 核心摘要", md)
        self.assertIn("## 待办事项", md)
        self.assertIn("张三", md)

    def test_summary_reports_ai_call_progress(self):
        class Client:
            def chat(self, _system, _user):
                return {"content": '{"core_summary":"完成"}', "usage": {}}

        events = []
        messages = self.messages()[:1]
        summarize_messages(
            Client(), "测试群", messages[0].timestamp, messages[0].timestamp,
            messages, lambda current, total, text: events.append((current, total, text)),
        )
        self.assertEqual(events[0][0], 0)
        self.assertEqual(events[-1][0], events[-1][1])
        self.assertIn("正在调用 AI", events[0][2])

    def test_reasoning_block_does_not_interfere_with_summary_json(self):
        result = _parse_json(
            '<think>先分析一个包含 {"noise": true} 的例子</think>'
            '{"core_summary":"正确结果","topics":[]}'
        )
        self.assertEqual(result["core_summary"], "正确结果")
        self.assertEqual(result["topics"], [])

    def test_json_parser_tolerates_trailing_commentary(self):
        from core.summarizer import _try_parse_json

        parsed, ok = _try_parse_json('{"core_summary":"带尾注结果","topics":[]}\n\n注：以上为总结。')
        self.assertTrue(ok)
        self.assertEqual(parsed["core_summary"], "带尾注结果")

    def test_oversized_single_message_is_split_within_limit(self):
        huge = ChatMessage(datetime(2026, 9, 17, 9, 0), "测试群", "张三", "这是一段非常长的中文内容" * 120)
        chunks = chunk_messages([huge], limit=300)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(estimate_tokens(chunk), 300)

    def test_summarize_messages_can_be_cancelled(self):
        import threading
        from core.summarizer import SummaryCancelledError

        class Client:
            def chat(self, _system, _user):
                raise AssertionError("已取消任务不应调用模型")

        cancel_event = threading.Event()
        cancel_event.set()
        messages = self.messages()[:1]
        with self.assertRaises(SummaryCancelledError):
            summarize_messages(
                Client(), "测试群", messages[0].timestamp, messages[0].timestamp,
                messages, cancel_event=cancel_event,
            )

    def test_excel_sanitizer_guards_formulas_and_cell_length_limit(self):
        from core.reporter import MAX_EXCEL_CELL_CHARS, _sanitize_excel_text

        self.assertEqual(_sanitize_excel_text("=CMD()"), "'=CMD()")
        self.assertEqual(_sanitize_excel_text("-", allow_dash_placeholder=True), "-")
        huge = "A" * (MAX_EXCEL_CELL_CHARS + 500)
        sanitized = _sanitize_excel_text(huge)
        self.assertEqual(len(sanitized), MAX_EXCEL_CELL_CHARS)
        self.assertTrue(sanitized.endswith("…"))

    def test_summarize_skips_blank_messages_and_records_elapsed_seconds(self):
        class Client:
            def chat(self, _system, _user):
                return {"content": '{"core_summary":"有效总结"}', "usage": {"total_tokens": 12}}

        messages = [
            ChatMessage(datetime(2026, 9, 17, 9, 0), "测试群", "张三", "   \x00  "),
            ChatMessage(datetime(2026, 9, 17, 9, 1), "测试群", "李四", "今天下午三点开会"),
        ]
        result = summarize_messages(
            Client(), "测试群", messages[0].timestamp, messages[-1].timestamp, messages,
        )
        self.assertEqual(result["message_count"], 1)
        self.assertIn("elapsed_seconds", result)
        self.assertGreaterEqual(result["elapsed_seconds"], 0.0)

    def test_normalize_summary_drops_null_and_blank_items(self):
        parsed = _parse_json('{"core_summary":"ok","topics":[null, "", {"title":"A","summary":"B"}]}')
        self.assertEqual(parsed["topics"], [{"title": "A", "summary": "B"}])

    def test_stats_preserves_resolved_nickname_over_unknown_placeholder(self):
        messages = [
            ChatMessage(datetime(2026, 9, 17, 9, 0), "测试群", "张三", "第一条", sender_id="wxid_z"),
            ChatMessage(datetime(2026, 9, 17, 9, 5), "测试群", "未知成员", "第二条", sender_id="wxid_z"),
        ]
        summary = self.engine.compute_daily_summary(messages, "测试群", "2026-09-17")
        self.assertEqual(summary.total_members_spoke, 1)
        self.assertEqual(summary.member_stats[0].nickname, "张三")
        self.assertEqual(summary.member_stats[0].message_count, 2)

    def test_extended_wechat_system_notices_are_filtered(self):
        notices = [
            '你撤回了一条消息 重新编辑',
            '"张三"修改了群公告',
            '"张三"将群主转让给了"李四"',
            '你已成为新群主',
            '以下为新消息',
        ]
        for text in notices:
            self.assertTrue(self.engine.is_system_message(text), f"应识别为系统提示: {text}")
        self.assertFalse(self.engine.is_system_message("我刚才说把群公告发一下看看"))

    def test_excel_export_falls_back_to_timestamped_filename_when_locked(self):
        from unittest.mock import patch
        import openpyxl
        from core.reporter import ReportGenerator

        summary = self.engine.compute_daily_summary(self.messages(), "测试群", "2026-09-17")
        reporter = ReportGenerator(output_dir=Path(self.tmp.name))
        original_save = openpyxl.Workbook.save
        calls = []

        def flaky_save(wb_self, filename):
            calls.append(Path(filename))
            if len(calls) == 1:
                raise PermissionError("file locked by Excel")
            return original_save(wb_self, filename)

        with patch.object(openpyxl.Workbook, "save", flaky_save):
            out = reporter.export_to_excel(summary, self.messages())
        self.assertEqual(len(calls), 2)
        self.assertTrue(out.exists())
        self.assertNotEqual(calls[0], out)

    def test_json_parser_handles_trailing_commas_and_empty_dict_items(self):
        from core.summarizer import _try_parse_json

        raw = (
            '\ufeff{"core_summary": "总结", '
            '"topics": [{"title": "", "summary": ""}, {"title": "话题1", "summary": "内容",}], '
            '"action_items": [{"task": "", "owner": "未明确"}, {"task": "发版", "owner": "张三",},],}'
        )
        parsed, ok = _try_parse_json(raw)
        self.assertTrue(ok)
        self.assertEqual(len(parsed["topics"]), 1)
        self.assertEqual(parsed["topics"][0]["title"], "话题1")
        self.assertEqual(len(parsed["action_items"]), 1)
        self.assertEqual(parsed["action_items"][0]["task"], "发版")

    def test_json_parser_does_not_accept_inner_evidence_dict_on_truncated_outer_json(self):
        from core.summarizer import _try_parse_json

        truncated = '{"core_summary": "总结", "decisions": [{"text": "发布", "evidence": [{"sender": "张三", "quote": "同意"}]}'
        _parsed, ok = _try_parse_json(truncated)
        self.assertFalse(ok)

    def test_json_parser_preserves_string_commas_and_handles_prose_with_braces(self):
        from core.summarizer import _try_parse_json

        with_prose = '分析如下：{"core_summary": "保留, }原样", "topics": []} 以上。'
        parsed, ok = _try_parse_json(with_prose)
        self.assertTrue(ok)
        self.assertEqual(parsed["core_summary"], "保留, }原样")

        with_brace_prose = '提示 {示例} 结果：{"core_summary": "总结", "topics": [{"title": "A", "summary": "B",},]}'
        parsed2, ok2 = _try_parse_json(with_brace_prose)
        self.assertTrue(ok2)
        self.assertEqual(parsed2["core_summary"], "总结")
        self.assertEqual(len(parsed2["topics"]), 1)

    def test_api_key_is_dpapi_encrypted(self):
        settings = SettingsStore(Path(self.tmp.name) / "settings.json", Path(self.tmp.name) / "secrets.bin")
        profile = settings.upsert_provider({
            "kind": "openai", "name": "测试", "base_url": "https://example.invalid/v1",
            "model": "test-model", "api_key": "secret-api-key-value",
        })
        encrypted = (Path(self.tmp.name) / "secrets.bin").read_bytes()
        self.assertNotIn(b"secret-api-key-value", encrypted)
        restored = settings.provider_with_secret(profile["id"])
        self.assertEqual(restored["api_key"], "secret-api-key-value")

    def test_legacy_storage_migration_preserves_member_rank_index(self):
        import sqlite3

        legacy_db = Path(self.tmp.name) / "legacy_stats.db"
        conn = sqlite3.connect(legacy_db)
        conn.executescript(
            """
            CREATE TABLE daily_group_stats (
                group_id TEXT NOT NULL,
                group_name TEXT NOT NULL,
                date_str TEXT NOT NULL,
                total_messages INTEGER NOT NULL,
                total_members INTEGER NOT NULL,
                total_words INTEGER NOT NULL,
                peak_hour INTEGER,
                peak_hour_count INTEGER NOT NULL,
                refreshed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (group_id, date_str)
            );
            CREATE TABLE daily_member_stats (
                group_id TEXT NOT NULL,
                date_str TEXT NOT NULL,
                nickname TEXT NOT NULL,
                message_count INTEGER NOT NULL,
                total_words INTEGER NOT NULL,
                first_time TEXT,
                last_time TEXT,
                rank_no INTEGER NOT NULL,
                PRIMARY KEY (group_id, date_str, nickname)
            );
            INSERT INTO daily_member_stats VALUES ('g1', '2026-09-17', '张三', 3, 20, '09:00:00', '10:00:00', 1);
            """
        )
        conn.commit()
        conn.close()

        StorageManager(legacy_db)
        verify = sqlite3.connect(legacy_db)
        try:
            indexes = {row[1] for row in verify.execute("PRAGMA index_list(daily_member_stats)").fetchall()}
            rows = verify.execute("SELECT member_key, nickname FROM daily_member_stats").fetchall()
        finally:
            verify.close()
        self.assertIn("idx_daily_member_stats_group_date_rank", indexes)
        self.assertEqual(rows, [("legacy:张三", "张三")])

    def test_parallel_summarizer_cancels_promptly_while_workers_block(self):
        import threading
        import time
        from core.summarizer import SummaryCancelledError, summarize_messages

        started = threading.Event()
        release = threading.Event()
        cancel = threading.Event()

        class SlowClient:
            profile = {"chunk_token_limit": 1000, "max_concurrency": 2}

            def chat(self, _system, _user):
                started.set()
                release.wait(timeout=5.0)
                return {"content": '{"core_summary":"晚到的结果"}', "usage": {}}

        messages = [
            ChatMessage(
                timestamp=datetime(2026, 9, 17, 10, i % 60),
                group_name="并发测试群",
                sender_nickname=f"成员{i}",
                content="测试超长内容" * 120,
            )
            for i in range(6)
        ]

        def trigger_cancel():
            started.wait(timeout=2.0)
            cancel.set()

        t = threading.Thread(target=trigger_cancel, daemon=True)
        t.start()
        t0 = time.monotonic()
        try:
            with self.assertRaises(SummaryCancelledError):
                summarize_messages(
                    SlowClient(),
                    "并发测试群",
                    datetime(2026, 9, 17, 9, 0),
                    datetime(2026, 9, 17, 12, 0),
                    messages,
                    cancel_event=cancel,
                )
            self.assertLess(time.monotonic() - t0, 1.5)
        finally:
            release.set()

    def test_summary_to_html_escapes_xss_and_links_only_http_urls(self):
        from core.summarizer import summary_to_html

        doc = summary_to_html({
            "group_name": "研发<script>alert(1)</script>群",
            "start": "2026-09-17 09:00:00",
            "end": "2026-09-17 18:00:00",
            "message_count": 42,
            "core_summary": "完成 <b>发布</b> 评审",
            "topics": [{"title": "发布", "summary": "确认上线窗口", "evidence": []}],
            "decisions": [],
            "action_items": [{"task": "回归测试", "owner": "张三", "deadline": "今晚", "evidence": []}],
            "links_files": [
                {"type": "链接", "value": "https://example.com/report?a=1&b=2", "sender": "张三", "time": "10:00"},
                {"type": "恶意", "value": "javascript:alert(1)", "sender": "李四", "time": "10:01"},
            ],
            "open_questions": [],
            "active_members": [],
            "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
            "elapsed_seconds": 3.2,
        })
        self.assertNotIn("<script>alert(1)</script>", doc)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", doc)
        self.assertIn('href="https://example.com/report?a=1&amp;b=2"', doc)
        self.assertNotIn('href="javascript:alert(1)"', doc)
        self.assertIn("javascript:alert(1)", doc)

    def test_repair_failure_preserves_original_fallback_summary(self):
        import threading
        from core.ai_client import APIClientError
        from core.summarizer import _call_and_parse

        class FailingRepairClient:
            def __init__(self, fail_with_error: bool):
                self.calls = 0
                self.fail_with_error = fail_with_error

            def chat(self, _system, _user):
                self.calls += 1
                if self.calls == 1:
                    return {"content": "原始可读中文总结内容，但不是JSON", "usage": {"total_tokens": 10}}
                if self.fail_with_error:
                    raise APIClientError("repair rate limited")
                return {"content": "", "usage": {"total_tokens": 5}}

        totals1 = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "api_calls": 0, "repair_calls": 0}
        res1 = _call_and_parse(FailingRepairClient(False), "prompt", totals1, threading.Lock())
        self.assertEqual(res1["core_summary"], "原始可读中文总结内容，但不是JSON")
        self.assertEqual(totals1["repair_calls"], 1)

        totals2 = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "api_calls": 0, "repair_calls": 0}
        res2 = _call_and_parse(FailingRepairClient(True), "prompt", totals2, threading.Lock())
        self.assertEqual(res2["core_summary"], "原始可读中文总结内容，但不是JSON")

    def test_empty_daily_brief_omits_top_zero_heading(self):
        from core.models import GroupDailySummary
        from core.reporter import ReportGenerator

        brief = ReportGenerator(Path(self.tmp.name)).generate_text_brief(
            GroupDailySummary(group_name="安静群", date_str="2026-09-17")
        )
        self.assertNotIn("TOP 0", brief)
        self.assertIn("暂无群员发言记录", brief)

    def test_summary_templates_spam_collapse_keyword_filter_and_wechat_text(self):
        import json
        from core.summarizer import (
            SUMMARY_TEMPLATES,
            build_system_prompt,
            chunk_messages,
            filter_messages_by_keyword,
            summarize_messages,
            summary_to_html,
            summary_to_markdown,
            summary_to_wechat_text,
        )

        self.assertIn("tech", SUMMARY_TEMPLATES)
        self.assertIn("info", SUMMARY_TEMPLATES)
        sys_prompt = build_system_prompt("tech", "重点列出命令行示例")
        self.assertIn("安全边界", sys_prompt)
        self.assertIn("技术研发", sys_prompt)
        self.assertIn("重点列出命令行示例", sys_prompt)

        t0 = datetime(2026, 9, 17, 10, 0, 0)
        msgs = [
            ChatMessage(t0, "研发群", "张三", "+1", sender_id="u1"),
            ChatMessage(datetime(2026, 9, 17, 10, 0, 20), "研发群", "张三", "+1", sender_id="u1"),
            ChatMessage(datetime(2026, 9, 17, 10, 0, 40), "研发群", "张三", "+1", sender_id="u1"),
            ChatMessage(datetime(2026, 9, 17, 10, 1, 0), "研发群", "李四", "今晚 20:00 发版上线", sender_id="u2"),
            ChatMessage(datetime(2026, 9, 17, 10, 2, 0), "研发群", "王五", "报价单已发群文件", sender_id="u3"),
        ]
        chunks = chunk_messages(msgs)
        self.assertEqual(len(chunks), 1)
        self.assertIn("+1 (连续发送×3)", chunks[0])

        filtered_and = filter_messages_by_keyword(msgs, "李四 发版")
        self.assertEqual([m.sender_nickname for m in filtered_and], ["李四"])
        filtered_or = filter_messages_by_keyword(msgs, "发版 | 报价单")
        self.assertEqual([m.sender_nickname for m in filtered_or], ["李四", "王五"])

        seen_prompts = []

        class StubClient:
            profile = {}

            def chat(self, system, user):
                seen_prompts.append((system, user))
                return {
                    "content": json.dumps({
                        "core_summary": "确定今晚 20:00 发版。",
                        "topics": [{"title": "发版排期", "summary": "确认 20:00 上线", "evidence": []}],
                        "decisions": [],
                        "action_items": [],
                        "highlights": [{"quote": "今晚 20:00 发版上线", "sender": "李四", "time": "10:01:00", "context": "明确发布节点"}],
                        "links_files": [],
                        "open_questions": [],
                        "active_members": [{"name": "李四", "contribution": "同步发版时间"}],
                    }, ensure_ascii=False),
                    "usage": {"total_tokens": 120},
                }

        result = summarize_messages(
            StubClient(),
            "研发群",
            datetime(2026, 9, 17, 9, 0),
            datetime(2026, 9, 17, 12, 0),
            msgs,
            template_id="work",
            custom_prompt="突出排期",
            keyword="发版",
        )
        self.assertEqual(result["template_id"], "work")
        self.assertEqual(result["template_name"], "工作协作")
        self.assertEqual(result["keyword"], "发版")
        self.assertEqual(result["message_count"], 1)
        self.assertIn("工作协作", seen_prompts[0][0])
        self.assertIn("突出排期", seen_prompts[0][0])

        wechat_txt = summary_to_wechat_text(result)
        self.assertIn("【核心摘要】", wechat_txt)
        self.assertIn("【群聊金句】", wechat_txt)
        self.assertIn("今晚 20:00 发版上线", wechat_txt)
        # Empty optional sections are omitted in WeChat plain-text digest, and no Markdown bold noise!
        self.assertNotIn("【待办事项】", wechat_txt)
        self.assertNotIn("【未解决问题】", wechat_txt)
        self.assertNotIn("**", wechat_txt)

        md = summary_to_markdown(result)
        self.assertIn("## 群聊金句", md)
        html_doc = summary_to_html(result)
        self.assertIn("群聊金句", html_doc)
        self.assertIn("工作协作", html_doc)

    def test_pii_redaction_recent_limit_hot_words_and_ask_group_messages(self):
        import json
        from core.stats_engine import extract_hot_words
        from core.summarizer import ask_group_messages, redact_sensitive_text, summarize_messages

        masked = redact_sensitive_text(
            "联系我 13812345678，邮箱 alice@example.com，证件 11010119900101123X，端口 8080"
        )
        self.assertIn("138****5678", masked)
        self.assertNotIn("13812345678", masked)
        self.assertIn("a***@example.com", masked)
        self.assertNotIn("alice@example.com", masked)
        self.assertIn("1101**********123X", masked)
        self.assertIn("8080", masked)

        msgs = [
            ChatMessage(datetime(2026, 9, 17, 9, 0), "研发群", "张三", "[图片] 早上好", sender_id="u1"),
            ChatMessage(datetime(2026, 9, 17, 9, 5), "研发群", "李四", "Docker 镜像打包报错，接口联调失败", sender_id="u2"),
            ChatMessage(datetime(2026, 9, 17, 9, 10), "研发群", "王五", "Docker 缓存清理后接口联调通过了", sender_id="u3"),
            ChatMessage(datetime(2026, 9, 17, 9, 15), "研发群", "赵六", "有事打我手机 13900001234 确认部署", sender_id="u4"),
        ]
        hot = extract_hot_words(msgs, top_n=8)
        hot_terms = [item["word"] for item in hot]
        self.assertIn("Docker", hot_terms)
        self.assertNotIn("图片", hot_terms)

        seen_user_prompts = []

        class StubClient:
            profile = {}

            def chat(self, _sys, user):
                seen_user_prompts.append(user)
                if "用户问题：" in user:
                    return {
                        "content": json.dumps({
                            "answer": "清理 Docker 缓存后接口联调已通过。",
                            "found": True,
                            "evidence": [{
                                "group": "研发群",
                                "sender": "王五",
                                "time": "2026-09-17 09:10:00",
                                "quote": "Docker 缓存清理后接口联调通过了",
                            }],
                        }, ensure_ascii=False),
                        "usage": {"total_tokens": 80},
                    }
                return {
                    "content": json.dumps({"core_summary": "完成联调与部署确认。"}, ensure_ascii=False),
                    "usage": {"total_tokens": 60},
                }

        res = summarize_messages(
            StubClient(),
            "研发群",
            datetime(2026, 9, 17, 8, 0),
            datetime(2026, 9, 17, 12, 0),
            msgs,
            recent_limit=2,
            redact_pii=True,
        )
        self.assertEqual(res["message_count"], 2)
        self.assertTrue(res["redacted_pii"])
        self.assertIn("139****1234", seen_user_prompts[-1])
        self.assertNotIn("13900001234", seen_user_prompts[-1])

        qa = ask_group_messages(
            StubClient(),
            "研发群",
            datetime(2026, 9, 17, 8, 0),
            datetime(2026, 9, 17, 12, 0),
            msgs,
            "Docker 联调结果如何？",
            redact_pii=True,
        )
        self.assertTrue(qa["found"])
        self.assertIn("Docker", qa["answer"])
        self.assertEqual(len(qa["evidence"]), 1)
        self.assertEqual(qa["evidence"][0]["sender"], "王五")
        self.assertNotIn("13900001234", seen_user_prompts[-1])

    def test_combine_group_summaries_merges_multi_group_briefings(self):
        import json
        from core.summarizer import combine_group_summaries, summary_to_wechat_text

        summaries = [
            {
                "group_name": "研发群",
                "start": "2026-09-17 09:00:00",
                "end": "2026-09-17 18:00:00",
                "message_count": 25,
                "core_summary": "完成 v1.5 Webhook 联调。",
                "topics": [{"title": "Webhook联调", "summary": "飞书和钉钉测试通过"}],
                "decisions": [],
                "action_items": [{"task": "发布 v1.5", "owner": "张三", "deadline": "今晚"}],
                "highlights": [],
                "links_files": [],
                "open_questions": [],
                "active_members": [],
            },
            {
                "group_name": "运营群",
                "start": "2026-09-17 10:00:00",
                "end": "2026-09-17 19:30:00",
                "message_count": 18,
                "core_summary": "准备新版本发布公告。",
                "topics": [{"title": "公告准备", "summary": "确认海报文案"}],
                "decisions": [],
                "action_items": [{"task": "推送更新日志", "owner": "李四", "deadline": "明早"}],
                "highlights": [],
                "links_files": [],
                "open_questions": [],
                "active_members": [],
            },
        ]

        with self.assertRaisesRegex(ValueError, "至少需要 2 个群聊总结"):
            combine_group_summaries(object(), summaries[:1])

        class CombineClient:
            def chat(self, system, user):
                self.last_system = system
                self.last_user = user
                return {
                    "content": json.dumps({
                        "core_summary": "【研发群】已完成联调，【运营群】已备好公告，准备统一发版。",
                        "topics": [{"title": "【研发群/运营群】v1.5 发版协同", "summary": "联调完成并同步公告"}],
                        "decisions": [],
                        "action_items": [
                            {"task": "【研发群】发布 v1.5", "owner": "张三", "deadline": "今晚"},
                            {"task": "【运营群】推送更新日志", "owner": "李四", "deadline": "明早"},
                        ],
                        "highlights": [],
                        "links_files": [],
                        "open_questions": [],
                        "active_members": [],
                    }, ensure_ascii=False),
                    "usage": {"total_tokens": 180},
                }

        client = CombineClient()
        combined = combine_group_summaries(client, summaries, custom_prompt="优先突出上线阻塞项")
        self.assertTrue(combined["is_combined"])
        self.assertEqual(combined["group_name"], "跨群联合总览（2个群）")
        self.assertEqual(combined["source_groups"], ["研发群", "运营群"])
        self.assertEqual(combined["message_count"], 43)
        self.assertEqual(combined["start"], "2026-09-17 09:00:00")
        self.assertEqual(combined["end"], "2026-09-17 19:30:00")
        self.assertIn("优先突出上线阻塞项", client.last_system)
        self.assertIn("跨群联合总览", summary_to_wechat_text(combined))

    def test_v16_interactions_paste_parser_about_me_atmosphere_and_obsidian(self):
        import json
        from core.stats_engine import extract_interactions
        from core.summarizer import (
            parse_pasted_chat_text,
            summarize_messages,
            summary_to_html,
            summary_to_obsidian_markdown,
            summary_to_wechat_text,
        )

        # 1. Local directed interaction extraction (quoted replies + @mentions).
        msgs = [
            ChatMessage(datetime(2026, 9, 17, 10, 0), "研发群", "张三", "同意 [引用 李四: 今晚上线吗]", sender_id="u1"),
            ChatMessage(datetime(2026, 9, 17, 10, 1), "研发群", "张三", "@李四 记得发公告", sender_id="u1"),
            ChatMessage(datetime(2026, 9, 17, 10, 2), "研发群", "王五", "@张三 @所有人 辛苦核对下", sender_id="u3"),
            ChatMessage(datetime(2026, 9, 17, 10, 3), "研发群", "张三", "@张三 自己提醒自己", sender_id="u1"),
        ]
        interactions = extract_interactions(msgs, top_n=5)
        self.assertEqual(interactions[0]["from"], "张三")
        self.assertEqual(interactions[0]["to"], "李四")
        self.assertEqual(interactions[0]["count"], 2)
        self.assertEqual(interactions[0]["replies"], 1)
        self.assertFalse(any(p["to"] == "所有人" or p["from"] == p["to"] for p in interactions))

        # 2. Loose pasted chat text parser handles multiple formats cleanly.
        pasted = (
            "张三 2026-09-17 09:30\n"
            "今天 10 点同步发布清单\n\n"
            "[2026-09-17 09:35:00] 李四: 收到，我负责准备测试包\n"
            "王五：文档已更新\n"
        )
        parsed_msgs = parse_pasted_chat_text(pasted, title="发版私聊")
        self.assertEqual(len(parsed_msgs), 3)
        self.assertEqual([m.sender_nickname for m in parsed_msgs], ["张三", "李四", "王五"])
        self.assertEqual(parsed_msgs[0].group_name, "发版私聊")

        # 3. Deterministic @me / quoted-reply about_me fallback + atmosphere + Obsidian export.
        class AtmoClient:
            profile = {}

            def chat(self, system, user):
                self.last_user = user
                return {
                    "content": json.dumps({
                        "core_summary": "确认今晚 8 点上线并同步公告。",
                        "atmosphere": {"mood": "高效协作", "score": 9, "note": "节奏紧凑、分工明确"},
                        "about_me": [],
                        "topics": [{"title": "上线安排", "summary": "确认发版和公告", "evidence": []}],
                        "decisions": [],
                        "action_items": [{"task": "发布公告", "owner": "李四", "deadline": "今晚", "evidence": []}],
                        "highlights": [],
                        "links_files": [],
                        "open_questions": [],
                        "active_members": [],
                    }, ensure_ascii=False),
                    "usage": {"total_tokens": 90},
                }

        client = AtmoClient()
        result = summarize_messages(
            client,
            "研发群",
            datetime(2026, 9, 17, 9, 0),
            datetime(2026, 9, 17, 12, 0),
            msgs,
            self_names=["李四"],
        )
        self.assertIn("当前用户（“我”）在群中的名称：李四", client.last_user)
        self.assertEqual(result["atmosphere"]["mood"], "高效协作")
        self.assertEqual(result["atmosphere"]["score"], 9)
        # Even though mock LLM returned empty about_me, deterministic scan guarantees @李四 / [引用 李四:] is captured!
        self.assertGreaterEqual(len(result["about_me"]), 2)

        obs_md = summary_to_obsidian_markdown(result)
        self.assertTrue(obs_md.startswith("---\n"))
        self.assertIn("mood: \"高效协作\"", obs_md)
        self.assertIn("- [ ] 发布公告", obs_md)
        self.assertIn("## 与我相关", obs_md)

        wc_txt = summary_to_wechat_text(result)
        self.assertIn("🌊 群聊氛围：高效协作", wc_txt)
        self.assertIn("🎯【与我相关】", wc_txt)

        html_doc = summary_to_html(result)
        self.assertIn("高效协作", html_doc)
        self.assertIn("与我相关", html_doc)

    def test_quoted_reply_word_count_and_unsigned_release_check_fallback(self):
        from unittest.mock import patch
        from core.updater import UpdateManager

        q_msg = ChatMessage(
            datetime(2026, 9, 17, 10, 0),
            "研发群",
            "张三",
            "同意今晚发版 [引用 李四: 很长很长的被引用原文不应计入回复者字数]",
            msg_type="quote",
        )
        self.assertEqual(q_msg.word_count, len("同意今晚发版"))

        mgr = UpdateManager()
        with patch.object(mgr, "_get_json", return_value={
            "tag_name": "v9.9.0",
            "html_url": "https://github.com/Mole-33/wechat-chat-summary/releases/tag/v9.9.0",
            "assets": [],
        }):
            res = mgr.check()
        self.assertTrue(res["available"])
        self.assertFalse(res["signed"])
        self.assertEqual(res["latest_version"], "v9.9.0")
        self.assertIn("github.com", res["release_url"])

    def test_deterministic_link_file_harvest_and_secret_pii_redaction(self):
        import json
        from core.summarizer import redact_sensitive_text, summarize_messages

        masked = redact_sensitive_text(
            "密钥 sk-proj-1234567890abcdef1234567890 与 ghp_abcdefghijklmnopqrstuv123456，卡号 6222021234567890123"
        )
        self.assertNotIn("sk-proj-1234567890abcdef1234567890", masked)
        self.assertNotIn("ghp_abcdefghijklmnopqrstuv123456", masked)
        self.assertNotIn("6222021234567890123", masked)
        self.assertIn("[已脱敏密钥]", masked)

        msgs = [
            ChatMessage(datetime(2026, 9, 17, 10, 0), "研发群", "张三", "看下仓库 https://github.com/Mole-33/wechat-chat-summary。", sender_id="u1"),
            ChatMessage(datetime(2026, 9, 17, 10, 1), "研发群", "李四", "[文件] 发布清单.xlsx (128 KB)", sender_id="u2", msg_type="file"),
        ]

        class EmptyLinksClient:
            profile = {}

            def chat(self, _s, _u):
                return {
                    "content": json.dumps({"core_summary": "同步了仓库和发布清单。", "links_files": []}, ensure_ascii=False),
                    "usage": {"total_tokens": 30},
                }

        res = summarize_messages(
            EmptyLinksClient(),
            "研发群",
            datetime(2026, 9, 17, 9, 0),
            datetime(2026, 9, 17, 12, 0),
            msgs,
        )
        vals = [item["value"] for item in res["links_files"]]
        self.assertIn("https://github.com/Mole-33/wechat-chat-summary", vals)
        self.assertIn("发布清单.xlsx (128 KB)", vals)

    def test_v18_noise_filters_custom_templates_multiturn_ask_and_period_stats(self):
        import json
        from core.summarizer import (
            ask_group_messages,
            filter_noise_messages,
            list_summary_templates,
            summarize_messages,
        )

        # 1. Noise exclusion filters drop bots & spam keywords before stats/LLM.
        raw_msgs = [
            ChatMessage(datetime(2026, 9, 17, 9, 0), "研发群", "打卡机器人", "请大家今日完成打卡", sender_id="bot1"),
            ChatMessage(datetime(2026, 9, 17, 9, 1), "研发群", "张三", "收到", sender_id="u1"),
            ChatMessage(datetime(2026, 9, 17, 9, 2), "研发群", "李四", "今晚八点发布 v1.8，由王五负责压测", sender_id="u2"),
            ChatMessage(datetime(2026, 9, 17, 9, 3), "研发群", "王五", "好的，压测脚本已就绪", sender_id="u3"),
        ]
        cleaned = filter_noise_messages(raw_msgs, ignored_senders=["机器人"], ignored_keywords=["收到"])
        self.assertEqual(len(cleaned), 2)
        self.assertEqual([m.sender_nickname for m in cleaned], ["李四", "王五"])

        # 2. Custom templates appear in list_summary_templates and inject instruction into system prompt.
        custom_tpls = [{
            "id": "custom_release",
            "name": "发版巡检",
            "description": "重点跟踪发版风险与回滚预案",
            "instruction": "仅围绕发版时间、压测负责人和回滚预案总结。",
        }]
        tpl_list = list_summary_templates(custom_tpls)
        custom_entry = next(t for t in tpl_list if t["id"] == "custom_release")
        self.assertTrue(custom_entry["is_custom"])

        class CaptureClient:
            profile = {}

            def chat(self, system, user):
                self.last_system = system
                self.last_user = user
                return {
                    "content": json.dumps({
                        "core_summary": "今晚八点发布 v1.8，王五负责压测。",
                        "answer": "由王五负责压测，压测脚本已就绪。",
                        "found": True,
                        "evidence": [{"group": "研发群", "sender": "李四", "time": "2026-09-17 09:02:00", "quote": "由王五负责压测"}],
                    }, ensure_ascii=False),
                    "usage": {"total_tokens": 50},
                }

        client = CaptureClient()
        res = summarize_messages(
            client,
            "研发群",
            datetime(2026, 9, 17, 9, 0),
            datetime(2026, 9, 17, 10, 0),
            cleaned,
            template_id="custom_release",
            custom_templates=custom_tpls,
        )
        self.assertEqual(res["template_id"], "custom_release")
        self.assertEqual(res["template_name"], "发版巡检")
        self.assertIn("仅围绕发版时间、压测负责人和回滚预案总结", client.last_system)

        # 3. Multi-turn follow-up Q&A carries previous Q/A into prompt & retrieval query.
        qa = ask_group_messages(
            client,
            "研发群",
            datetime(2026, 9, 17, 9, 0),
            datetime(2026, 9, 17, 10, 0),
            cleaned,
            "那压测谁负责？",
            history=[{"question": "什么时候发布 v1.8？", "answer": "今晚八点发布 v1.8。"}],
        )
        self.assertTrue(qa["found"])
        self.assertIn("追问前第 1 轮 Q：什么时候发布 v1.8？", client.last_user)
        self.assertIn("当前用户问题：那压测谁负责？", client.last_user)

        # 4. StorageManager.get_period_summary aggregates multi-day cached summaries accurately.
        with tempfile.TemporaryDirectory() as tmp:
            storage = StorageManager(Path(tmp) / "period.db")
            engine = StatsEngine()
            day1_msgs = [
                ChatMessage(datetime(2026, 9, 15, 10, 0), "研发群", "张三", "第一天发言", sender_id="u1"),
                ChatMessage(datetime(2026, 9, 15, 10, 5), "研发群", "李四", "第一天回复消息", sender_id="u2"),
            ]
            day2_msgs = [
                ChatMessage(datetime(2026, 9, 16, 10, 10), "研发群", "张三", "第二天继续推进", sender_id="u1"),
                ChatMessage(datetime(2026, 9, 16, 15, 0), "研发群", "张三", "下午补充一条", sender_id="u1"),
            ]
            storage.replace_daily_summary("g1@chatroom", engine.compute_daily_summary(day1_msgs, "研发群", "2026-09-15"))
            storage.replace_daily_summary("g1@chatroom", engine.compute_daily_summary(day2_msgs, "研发群", "2026-09-16"))
            period, covered = storage.get_period_summary("g1@chatroom", days=7)
            self.assertEqual(covered, 2)
            self.assertEqual(period.total_messages, 4)
            self.assertEqual(period.total_members_spoke, 2)
            self.assertEqual(period.member_stats[0].nickname, "张三")
            self.assertEqual(period.member_stats[0].message_count, 3)
            self.assertEqual(period.peak_hour, 10)

    def test_v18_extract_shared_resources_and_model_provenance(self):
        import json
        from core.summarizer import extract_shared_resources, summarize_messages

        msgs = [
            ChatMessage(datetime(2026, 9, 17, 9, 0), "研发群", "张三", "[链接] DeepSeek 文档 (https://api-docs.deepseek.com/zh-cn/)", sender_id="u1", msg_type="link"),
            ChatMessage(datetime(2026, 9, 17, 9, 5), "研发群", "李四", "[文件] 架构评审.pdf (2.4 MB)", sender_id="u2", msg_type="file"),
            ChatMessage(datetime(2026, 9, 17, 9, 10), "研发群", "王五", "[小程序] 腾讯文档：Q4排期", sender_id="u3", msg_type="miniprogram"),
            ChatMessage(datetime(2026, 9, 17, 9, 15), "研发群", "群主", "[群公告] 本周五晚 8 点升级维护", sender_id="u4", msg_type="notice"),
            ChatMessage(datetime(2026, 9, 17, 9, 20), "研发群", "张三", "也可以看 https://api-docs.deepseek.com/zh-cn/ 重复链接应去重", sender_id="u1"),
            ChatMessage(datetime(2026, 9, 17, 9, 25), "研发群", "赵六", "参考仓库 https://github.com/Mole-33/wechat-chat-summary", sender_id="u5"),
        ]
        all_res = extract_shared_resources(msgs, resource_type="all")
        self.assertEqual(all_res["counts"]["link"], 2)
        self.assertEqual(all_res["counts"]["file"], 1)
        self.assertEqual(all_res["counts"]["miniprogram"], 1)
        self.assertEqual(all_res["counts"]["notice"], 1)
        self.assertEqual(all_res["total"], 5)
        self.assertEqual(all_res["resources"][0]["domain"], "github.com")

        files_only = extract_shared_resources(msgs, resource_type="file")
        self.assertEqual(files_only["total"], 1)
        self.assertEqual(files_only["resources"][0]["value"], "架构评审.pdf (2.4 MB)")

        class ModelClient:
            profile = {"model": "deepseek-chat"}

            def chat(self, _s, _u):
                return {"content": json.dumps({"core_summary": "汇总完成"}, ensure_ascii=False), "usage": {"total_tokens": 25}}

        out = summarize_messages(
            ModelClient(), "研发群", datetime(2026, 9, 17, 9, 0), datetime(2026, 9, 17, 10, 0), msgs,
        )
        self.assertEqual(out["model"], "deepseek-chat")

    def test_storage_corrupt_db_self_healing_topic_index_and_log_redaction(self):
        import logging
        import gui_app

        # 1. Corrupt SQLite DB file is automatically quarantined and rebuilt cleanly.
        with tempfile.TemporaryDirectory() as tmp:
            bad_db = Path(tmp) / "corrupt.db"
            bad_db.write_bytes(b"THIS IS NOT A VALID SQLITE DATABASE FILE" * 64)
            wal_sidecar = Path(f"{bad_db}-wal")
            wal_sidecar.write_bytes(b"stale-wal")

            rebuilt = StorageManager(bad_db)
            self.assertTrue(rebuilt.recovered_from_corruption)
            self.assertIsNotNone(rebuilt.corrupt_backup_path)
            self.assertTrue(rebuilt.corrupt_backup_path.exists())
            self.assertFalse(wal_sidecar.exists())
            self.assertTrue(rebuilt.check_integrity())

            # 2. Aggregate topic index stores zero message bodies and supports offline topic recall.
            summary = self.engine.compute_daily_summary(self.messages(), "研发群", "2026-09-17")
            rebuilt.replace_daily_summary("g1@chatroom", summary)
            rebuilt.replace_daily_topics("g1@chatroom", "2026-09-17", [
                {"word": "发版", "count": 9},
                {"word": "压测", "count": 4},
            ])
            hits = rebuilt.search_topic_history("发版")
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["group_name"], "研发群")
            self.assertEqual(hits[0]["hit_count"], 9)
            self.assertTrue(rebuilt.checkpoint_wal("PASSIVE"))

            conn = sqlite3.connect(bad_db)
            try:
                schema = " ".join(row[0] for row in conn.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL"))
                self.assertNotIn("content", schema.lower())
                self.assertNotIn("message_body", schema.lower())
            finally:
                conn.close()

        # 3. Log secret redacting filter scrubs API keys, Bearer/query tokens, and proxy passwords.
        flt = gui_app._SecretRedactingFilter()
        rec = logging.LogRecord(
            name="wechat_ai_summary",
            level=logging.WARNING,
            pathname=__file__,
            lineno=1,
            msg="auth failed key=sk-proj-1234567890abcdef token=abc123456 Bearer supersecret999 http://bob:p4ssw0rd@127.0.0.1:7890/?key=xyz999",
            args=(),
            exc_info=None,
        )
        self.assertTrue(flt.filter(rec))
        rendered = rec.getMessage()
        self.assertNotIn("sk-proj-1234567890abcdef", rendered)
        self.assertNotIn("supersecret999", rendered)
        self.assertNotIn("p4ssw0rd", rendered)
        self.assertNotIn("xyz999", rendered)
        self.assertIn("[REDACTED_KEY]", rendered)
        self.assertIn("[REDACTED_TOKEN]", rendered)

    def test_chunk_checkpoint_resumes_after_partial_failure_without_recharging_succeeded_chunks(self):
        import json

        msgs = [
            ChatMessage(datetime(2026, 9, 17, 9, i), "研发群", "张三", f"第 {i} 条较长的讨论内容用于触发多段切分 " * 40, sender_id="u1")
            for i in range(1, 20)
        ]
        checkpoint_cache = {}
        call_count = {"n": 0, "chunk_calls_run2": 0}

        class FlakyThenOkClient:
            profile = {"model": "deepseek-chat"}

            def __init__(self, fail_second: bool):
                self.fail_second = fail_second

            def chat(self, _sys, user):
                call_count["n"] += 1
                if not self.fail_second and "这是第 " in user:
                    call_count["chunk_calls_run2"] += 1
                if self.fail_second and "第 2/" in user:
                    raise RuntimeError("模拟第 2 段网络超时")
                return {
                    "content": json.dumps({"core_summary": f"分段摘要 #{call_count['n']}", "topics": []}, ensure_ascii=False),
                    "usage": {"total_tokens": 50},
                }

        # Run 1 fails on chunk 2 (strict mode), preserving chunk 1 in checkpoint_cache!
        with self.assertRaisesRegex(RuntimeError, "模拟第 2 段"):
            summarize_messages(
                FlakyThenOkClient(fail_second=True),
                "研发群",
                datetime(2026, 9, 17, 9, 0),
                datetime(2026, 9, 17, 10, 0),
                msgs,
                chunk_token_limit=1000,
                max_workers=1,
                chunk_cache=checkpoint_cache,
                tolerate_partial_failures=False,
            )
        self.assertEqual(len(checkpoint_cache), 1)

        # Run 2 resumes: chunk 1 hits checkpoint_cache at 0 LLM calls; only chunks 2..N call the LLM!
        res = summarize_messages(
            FlakyThenOkClient(fail_second=False),
            "研发群",
            datetime(2026, 9, 17, 9, 0),
            datetime(2026, 9, 17, 10, 0),
            msgs,
            chunk_token_limit=1000,
            max_workers=1,
            chunk_cache=checkpoint_cache,
        )
        self.assertEqual(res.get("reused_chunks"), 1)
        self.assertEqual(call_count["chunk_calls_run2"], res["chunk_count"] - 1)

    def test_anonymize_summary_pseudonymizes_members_and_masks_pii(self):
        from core.summarizer import anonymize_summary

        raw = {
            "group_name": "研发群",
            "start": "2026-09-17 00:00:00",
            "end": "2026-09-17 23:59:00",
            "message_count": 12,
            "core_summary": "张三确认联系 13812345678，李四负责检查 sk-proj-1234567890abcdef。",
            "topics": [{
                "title": "发版",
                "summary": "张三与李四同步进展",
                "evidence": [{"sender": "张三", "time": "2026-09-17 10:00:00", "quote": "联系 13812345678"}],
            }],
            "decisions": [],
            "action_items": [{"task": "提交测试", "owner": "李四", "deadline": "今晚", "evidence": []}],
            "highlights": [{"quote": "张三说今晚稳过", "sender": "张三", "time": "10:05", "context": ""}],
            "links_files": [],
            "open_questions": [],
            "active_members": [{"name": "张三", "contribution": "主导"}, {"name": "李四", "contribution": "测试"}],
        }
        anon = anonymize_summary(raw)
        blob = str(anon)
        self.assertTrue(anon["anonymized"])
        self.assertEqual(anon["anonymized_member_count"], 2)
        self.assertNotIn("张三", blob)
        self.assertNotIn("李四", blob)
        self.assertNotIn("13812345678", blob)
        self.assertNotIn("sk-proj-1234567890abcdef", blob)
        self.assertIn("成员A", blob)
        self.assertIn("成员B", blob)
        # Original dict must remain untouched.
        self.assertIn("张三", raw["core_summary"])

        # Period brief adapts heading wording cleanly for multi-day ranges.
        from core.reporter import ReportGenerator
        from core.models import GroupDailySummary

        period_summary = GroupDailySummary(
            group_name="研发群",
            date_str="2026-09-10 ~ 2026-09-16（共 7 天）",
            total_messages=42,
            total_members_spoke=5,
            total_words=600,
            peak_hour=10,
            peak_hour_count=12,
            member_stats=[],
            hourly_distribution={h: 0 for h in range(24)},
        )
        brief = ReportGenerator(Path(self.tmp.name)).generate_text_brief(period_summary)
        self.assertIn("周期统计简报", brief)
        self.assertIn("累计发言总量", brief)
        self.assertNotIn("今日发言总量", brief)

    def test_hot_words_strip_quoted_blocks_and_storage_stats_and_prune(self):
        from core.stats_engine import extract_hot_words, extract_interactions

        # Quoted text inside [引用 ...] must NOT inflate hot-word counts.
        msgs = [
            ChatMessage(datetime(2026, 9, 17, 10, 0), "研发群", "张三", "发版流程确认 [引用 李四: 干扰词测试干扰词测试]", sender_id="u1", msg_type="quote"),
            ChatMessage(datetime(2026, 9, 17, 10, 1), "研发群", "李四", "发版流程收到 [引用 张三: 干扰词测试干扰词测试]", sender_id="u2", msg_type="quote"),
            ChatMessage(datetime(2026, 9, 17, 10, 2), "研发群", "王五", "@张三你好，确认发版流程", sender_id="u3"),
        ]
        words = [w["word"] for w in extract_hot_words(msgs, top_n=10)]
        self.assertFalse(any("干扰" in w or "引用" in w for w in words))

        # O(1) first-char prefix match resolves @张三你好 -> 张三 cleanly.
        inter = extract_interactions(msgs, top_n=5)
        self.assertTrue(any(p["from"] == "王五" and p["to"] == "张三" for p in inter))

        # StorageManager.get_storage_stats & prune_old_stats trim ancient rows cleanly.
        with tempfile.TemporaryDirectory() as tmp:
            store = StorageManager(Path(tmp) / "prune.db")
            old_summary = self.engine.compute_daily_summary(self.messages(), "研发群", "2020-01-01")
            fresh_summary = self.engine.compute_daily_summary(self.messages(), "研发群", "2099-01-01")
            store.replace_daily_summary("g1@chatroom", old_summary)
            store.replace_daily_summary("g1@chatroom", fresh_summary)
            store.replace_daily_topics("g1@chatroom", "2020-01-01", [{"word": "旧词", "count": 5}])
            store.replace_daily_topics("g1@chatroom", "2099-01-01", [{"word": "新词", "count": 5}])

            stats_before = store.get_storage_stats()
            self.assertTrue(stats_before["integrity_ok"])
            self.assertEqual(stats_before["cached_days_count"], 2)
            self.assertEqual(stats_before["cached_topic_terms_count"], 2)

            removed = store.prune_old_stats(keep_days=365)
            self.assertEqual(removed, 1)
            stats_after = store.get_storage_stats()
            self.assertEqual(stats_after["cached_days_count"], 1)
            self.assertEqual(stats_after["cached_topic_terms_count"], 1)
            self.assertEqual(store.search_topic_history("旧词"), [])
            self.assertEqual(len(store.search_topic_history("新词")), 1)

    def test_v19_compact_chunking_cloud_24k_window_corrupt_settings_backup_and_fast_excel(self):
        import json
        from core.reporter import ReportGenerator
        from core.summarizer import CLOUD_LONG_CONTEXT_CHUNK_LIMIT

        # 1. Compact same-day chunking emits a single date banner and saves tokens.
        same_day_msgs = [
            ChatMessage(datetime(2026, 9, 17, 10, i % 60), "研发群", "张三", f"同步第 {i} 项进度")
            for i in range(1, 8)
        ]
        chunks = chunk_messages(same_day_msgs, limit=2000)
        self.assertEqual(len(chunks), 1)
        self.assertIn("--- 2026-09-17 ---", chunks[0])
        self.assertEqual(chunks[0].count("2026-09-17"), 1)

        # 2. Cloud long-context providers default to 24K chunk window (~18K tokens fits in 1 chunk vs 2 on 12K).
        medium_msgs = [
            ChatMessage(datetime(2026, 9, 17, 9, i % 60), "研发群", "张三", f"讨论细节 {i} " * 45, sender_id="u1")
            for i in range(80)
        ]
        cloud_calls = {"n": 0}

        class CloudClient:
            profile = {"kind": "deepseek", "model": "deepseek-chat"}

            def chat(self, _s, _u):
                cloud_calls["n"] += 1
                return {"content": json.dumps({"core_summary": "快速单段完成"}, ensure_ascii=False), "usage": {"total_tokens": 100}}

        res_cloud = summarize_messages(
            CloudClient(), "研发群", datetime(2026, 9, 17, 9, 0), datetime(2026, 9, 17, 10, 0), medium_msgs,
        )
        self.assertEqual(CLOUD_LONG_CONTEXT_CHUNK_LIMIT, 24_000)
        self.assertEqual(res_cloud["chunk_count"], 1)
        self.assertEqual(cloud_calls["n"], 1)

        # 3. Corrupted settings.json is backed up (.corrupt.*.bak) instead of silently lost.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "settings.json"
            cfg.write_text("{broken json...", encoding="utf-8")
            st = SettingsStore(cfg, root / "secrets.bin")
            self.assertTrue(bool(st.settings_warning))
            self.assertTrue(any(p.name.startswith("settings.json.corrupt.") for p in root.iterdir()))

            # 4. Large-message (>2000) fast Excel export completes cleanly with valid workbook.
            many_msgs = [
                ChatMessage(datetime(2026, 9, 17, 10, i % 60), "大群", "成员", f"消息 {i}")
                for i in range(2100)
            ]
            summary = self.engine.compute_daily_summary(many_msgs[:5], "大群", "2026-09-17")
            out_xlsx = ReportGenerator(root).export_to_excel(summary, many_msgs, output_path=root / "fast.xlsx")
            self.assertTrue(out_xlsx.exists())
            self.assertGreater(out_xlsx.stat().st_size, 1000)

    def test_v19_partial_chunk_graceful_degradation_and_midflight_cancel_stops_tokens(self):
        import json
        import threading
        from core.summarizer import SummaryCancelledError

        msgs = [
            ChatMessage(datetime(2026, 9, 17, 9, i % 60), "研发群", "张三", f"第 {i} 段讨论记录 " * 60, sender_id="u1")
            for i in range(1, 10)
        ]

        # 1. Single persistent chunk failure on >=3 chunks degrades gracefully instead of failing the whole group.
        class OneBadChunkClient:
            profile = {"model": "deepseek-chat"}

            def chat(self, _s, user):
                if "第 2/" in user:
                    raise RuntimeError("第 2 段内容触发上游临时错误")
                return {
                    "content": json.dumps({"core_summary": "成功分段整理完毕", "topics": []}, ensure_ascii=False),
                    "usage": {"total_tokens": 20},
                }

        cache = {}
        degraded = summarize_messages(
            OneBadChunkClient(),
            "研发群",
            datetime(2026, 9, 17, 9, 0),
            datetime(2026, 9, 17, 10, 0),
            msgs,
            chunk_token_limit=1000,
            max_workers=2,
            chunk_cache=cache,
            tolerate_partial_failures=True,
        )
        self.assertEqual(len(degraded.get("partial_failures") or []), 1)
        self.assertEqual(degraded["partial_failures"][0]["chunk"], 2)
        self.assertIn("已降级跳过", degraded["core_summary"])
        self.assertGreaterEqual(len(cache), degraded["chunk_count"] - 1)

        # 2. Mid-flight cancel stops subsequent chunks immediately without wasting Tokens.
        cancel_ev = threading.Event()
        calls_seen = {"n": 0}

        class CancelAfterFirstClient:
            profile = {"model": "deepseek-chat"}

            def chat(self, _s, _u):
                calls_seen["n"] += 1
                cancel_ev.set()
                return {
                    "content": json.dumps({"core_summary": "第一段", "topics": []}, ensure_ascii=False),
                    "usage": {"total_tokens": 10},
                }

        with self.assertRaises(SummaryCancelledError):
            summarize_messages(
                CancelAfterFirstClient(),
                "研发群",
                datetime(2026, 9, 17, 9, 0),
                datetime(2026, 9, 17, 10, 0),
                msgs,
                chunk_token_limit=1000,
                max_workers=1,
                cancel_event=cancel_ev,
            )
        self.assertEqual(calls_seen["n"], 1)

    def test_v19_noise_folding_quote_compression_topic_dedup_and_output_sanitization(self):
        import json
        from core.summarizer import (
            _dedup_merged_summary,
            _sanitize_summary_output,
            _try_parse_json,
            chunk_messages,
        )

        # 1. Cross-sender ack pile-ups ("收到", "+1") fold with count & representative senders;
        #    verbose/repeated [引用 ...] blocks are shortened and deduplicated within a chunk.
        long_quote = "这是一段非常非常冗长的引用原文内容，用来验证在送入大模型前会自动截断并去重以节省输入 Token 预算"
        noisy_msgs = [
            ChatMessage(datetime(2026, 9, 17, 10, 0), "研发群", "张三", "今晚 8 点发布 v1.9", sender_id="u1"),
            ChatMessage(datetime(2026, 9, 17, 10, 1), "研发群", "李四", "收到", sender_id="u2"),
            ChatMessage(datetime(2026, 9, 17, 10, 2), "研发群", "王五", "收到！", sender_id="u3"),
            ChatMessage(datetime(2026, 9, 17, 10, 3), "研发群", "赵六", "收到", sender_id="u4"),
            ChatMessage(datetime(2026, 9, 17, 10, 4), "研发群", "张三", f"赞成 [引用 李四: {long_quote}]", sender_id="u1"),
            ChatMessage(datetime(2026, 9, 17, 10, 5), "研发群", "王五", f"补充一点 [引用 李四: {long_quote}]", sender_id="u3"),
        ]
        chunks = chunk_messages(noisy_msgs, limit=4000)
        self.assertEqual(len(chunks), 1)
        body = chunks[0]
        self.assertIn("等 3 人: 收到 (×3)", body)
        self.assertIn("[引用 李四: 同前文]", body)
        self.assertNotIn(long_quote, body)

        # 2. Truncated JSON response salvages core_summary & complete topic entries instead of raw braces.
        truncated = (
            '{"core_summary": "今晚八点发布并完成回归验证", '
            '"topics": [{"title": "发版排期", "summary": "确认八点上线", "evidence": []}, {"title": "截断话题'
        )
        salvaged, ok = _try_parse_json(truncated)
        self.assertFalse(ok)
        self.assertEqual(salvaged["core_summary"], "今晚八点发布并完成回归验证")
        self.assertEqual(len(salvaged["topics"]), 1)
        self.assertEqual(salvaged["topics"][0]["title"], "发版排期")

        # 3. Cross-chunk topic/task/member deduplication + placeholder & hallucinated speaker sanitization.
        dirty = {
            "core_summary": "汇总完成",
            "topics": [
                {"title": "发版排期", "summary": "上午确认需求冻结", "evidence": [{"sender": "张三", "time": "10:00", "quote": "需求冻结"}]},
                {"title": "发版排期确认", "summary": "下午确认今晚八点上线", "evidence": [{"sender": "群成员A", "time": "15:00", "quote": "八点上线"}]},
                {"title": "暂无", "summary": "无", "evidence": []},
            ],
            "decisions": [
                {"text": "今晚八点发版", "evidence": []},
                {"text": "今晚八点发版。", "evidence": []},
                {"text": "无结论", "evidence": []},
            ],
            "action_items": [
                {"task": "提交测试报告", "owner": "未明确", "deadline": "未明确", "evidence": []},
                {"task": "提交测试报告", "owner": "李四", "deadline": "今晚 7 点", "evidence": []},
                {"task": "跟进工单", "owner": "发送人", "deadline": "暂无", "evidence": []},
            ],
            "highlights": [{"quote": "N/A", "sender": "张三", "time": "10:00"}],
            "open_questions": [{"question": "暂无相关内容", "evidence": []}],
            "active_members": [
                {"name": "张三", "contribution": "同步排期"},
                {"name": "张三", "contribution": "推进测试"},
                {"name": "群成员A", "contribution": "幻觉占位发言人"},
            ],
        }
        cleaned = _sanitize_summary_output(_dedup_merged_summary(dirty), known_senders={"张三", "李四"})
        self.assertEqual(len(cleaned["topics"]), 1)
        self.assertIn("上午确认需求冻结", cleaned["topics"][0]["summary"])
        self.assertIn("下午确认今晚八点上线", cleaned["topics"][0]["summary"])
        self.assertEqual(cleaned["topics"][0]["evidence"][1]["sender"], "未明确")
        self.assertEqual(len(cleaned["decisions"]), 1)
        self.assertEqual(len(cleaned["action_items"]), 2)
        self.assertEqual(cleaned["action_items"][0]["owner"], "李四")
        self.assertEqual(cleaned["action_items"][0]["deadline"], "今晚 7 点")
        self.assertEqual(cleaned["action_items"][1]["owner"], "未明确")
        self.assertEqual(cleaned["action_items"][1]["deadline"], "未明确")
        self.assertEqual(cleaned["highlights"], [])
        self.assertEqual(cleaned["open_questions"], [])
        self.assertEqual(len(cleaned["active_members"]), 1)
        self.assertEqual(cleaned["active_members"][0]["name"], "张三")
        self.assertIn("推进测试", cleaned["active_members"][0]["contribution"])

    def test_v19_reporter_lazy_imports_openpyxl_for_fast_cold_start(self):
        import importlib
        import sys
        from unittest.mock import patch

        saved_reporter = sys.modules.pop("core.reporter", None)
        saved_openpyxl = sys.modules.pop("openpyxl", None)
        try:
            # Importing core.reporter and formatting text briefs must NOT import openpyxl.
            with patch.dict(sys.modules, {"openpyxl": None}):
                mod = importlib.import_module("core.reporter")
                self.assertEqual(mod._sanitize_excel_text("=1+1\x00"), "'=1+1")
                summary = self.engine.compute_daily_summary(self.messages(), "研发群", "2026-09-17")
                brief = mod.ReportGenerator(Path(self.tmp.name)).generate_text_brief(summary)
                self.assertIn("研发群", brief)
        finally:
            if saved_openpyxl is not None:
                sys.modules["openpyxl"] = saved_openpyxl
            else:
                sys.modules.pop("openpyxl", None)
            if saved_reporter is not None:
                sys.modules["core.reporter"] = saved_reporter

    def test_v110_media_placeholder_burst_folding_chunk_overlap_and_checkpoint_isolation(self):
        import json

        # 1. Pure media placeholder bursts ([动画表情]/[图片]) fold cleanly while keeping text-bearing messages intact.
        media_msgs = [
            ChatMessage(datetime(2026, 9, 17, 10, 0), "研发群", "张三", "大家看看新设计稿", sender_id="u1"),
            ChatMessage(datetime(2026, 9, 17, 10, 1), "研发群", "李四", "[动画表情]", sender_id="u2"),
            ChatMessage(datetime(2026, 9, 17, 10, 2), "研发群", "王五", "[动画表情]", sender_id="u3"),
            ChatMessage(datetime(2026, 9, 17, 10, 3), "研发群", "赵六", "[动画表情]", sender_id="u4"),
            ChatMessage(datetime(2026, 9, 17, 10, 4), "研发群", "张三", "[图片] 附说明文字不应被折叠", sender_id="u1"),
        ]
        chunks = chunk_messages(media_msgs, limit=4000)
        self.assertEqual(len(chunks), 1)
        self.assertIn("[动画表情]×3", chunks[0])
        self.assertIn("[图片] 附说明文字不应被折叠", chunks[0])

        # 2. Multi-chunk splitting carries 2-line overlap context into subsequent chunks for speaker continuity.
        long_msgs = [
            ChatMessage(datetime(2026, 9, 17, 9, i % 60), "研发群", f"成员{i % 3}", f"第 {i} 条推进详情 " * 35, sender_id=f"u{i % 3}")
            for i in range(1, 14)
        ]
        multi = chunk_messages(long_msgs, limit=1200)
        self.assertGreaterEqual(len(multi), 2)
        self.assertIn("[前段衔接上下文，仅承接指代勿重复总结]", multi[1])
        self.assertIn("[本段正文开始]", multi[1])

        # 3. Chunk cache keys isolate redact_pii & group_name, and bypass_chunk_cache_read writes fresh checkpoints
        #    even on force_refresh runs so subsequent retries reuse newly succeeded chunks.
        cache = {}
        calls = {"n": 0}

        class CountingClient:
            profile = {"model": "deepseek-chat"}

            def chat(self, _s, _u):
                calls["n"] += 1
                return {"content": json.dumps({"core_summary": f"第 {calls['n']} 次", "topics": []}, ensure_ascii=False), "usage": {"total_tokens": 10}}

        small_msgs = [ChatMessage(datetime(2026, 9, 17, 10, 0), "研发群", "张三", "联系 13812345678 确认上线", sender_id="u1")]
        summarize_messages(
            CountingClient(), "研发群", datetime(2026, 9, 17, 9, 0), datetime(2026, 9, 17, 12, 0), small_msgs,
            chunk_cache=cache, redact_pii=False,
        )
        # Switching redact_pii=True MUST NOT reuse unredacted cache!
        summarize_messages(
            CountingClient(), "研发群", datetime(2026, 9, 17, 9, 0), datetime(2026, 9, 17, 12, 0), small_msgs,
            chunk_cache=cache, redact_pii=True,
        )
        self.assertEqual(calls["n"], 2)
        # bypass_chunk_cache_read=True re-runs LLM AND updates cache cleanly.
        res_forced = summarize_messages(
            CountingClient(), "研发群", datetime(2026, 9, 17, 9, 0), datetime(2026, 9, 17, 12, 0), small_msgs,
            chunk_cache=cache, redact_pii=True, bypass_chunk_cache_read=True,
        )
        self.assertEqual(calls["n"], 3)
        self.assertEqual(res_forced["core_summary"], "第 3 次")
        # Next normal run reuses the freshly written checkpoint!
        res_reused = summarize_messages(
            CountingClient(), "研发群", datetime(2026, 9, 17, 9, 0), datetime(2026, 9, 17, 12, 0), small_msgs,
            chunk_cache=cache, redact_pii=True, bypass_chunk_cache_read=False,
        )
        self.assertEqual(calls["n"], 3)
        self.assertEqual(res_reused["core_summary"], "第 3 次")
        self.assertEqual(res_reused.get("reused_chunks"), 1)

    def test_v110_storage_prune_and_topic_indexes_exist_and_backward_compatible(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "idx_check.db"
            store = StorageManager(db_path)
            conn = sqlite3.connect(db_path)
            try:
                indexes = {
                    row[0]
                    for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
                }
            finally:
                conn.close()
            for expected_idx in (
                "idx_daily_member_stats_date",
                "idx_daily_hour_stats_date",
                "idx_daily_topic_group_date",
                "idx_daily_topic_date",
            ):
                self.assertIn(expected_idx, indexes)

    def test_v111_token_reduction_burst_merge_url_strip_prompt_cache_and_compact_merge(self):
        import json
        from core.summarizer import (
            _compact_summary_for_llm,
            _strip_url_tracking_for_llm,
            ask_group_messages,
            combine_group_summaries,
            summarize_messages,
        )

        # 1. Rapid-fire same-sender bubbles (<=45s) merge with "；", while >45s stay separate;
        #    zero-width chars are stripped and pure punctuation-only messages are dropped.
        burst_msgs = [
            ChatMessage(datetime(2026, 9, 17, 10, 0, 0), "研发群", "张三", "今晚发版\u200b", sender_id="u1"),
            ChatMessage(datetime(2026, 9, 17, 10, 0, 18), "研发群", "张三", "先跑全量回归", sender_id="u1"),
            ChatMessage(datetime(2026, 9, 17, 10, 0, 35), "研发群", "张三", "再更新发版说明", sender_id="u1"),
            ChatMessage(datetime(2026, 9, 17, 10, 0, 40), "研发群", "李四", "？？？...", sender_id="u2"),
            ChatMessage(datetime(2026, 9, 17, 10, 2, 0), "研发群", "张三", "超过45秒的新话题", sender_id="u1"),
        ]
        chunks = chunk_messages(burst_msgs, limit=4000)
        self.assertEqual(len(chunks), 1)
        body = chunks[0]
        self.assertIn("今晚发版；先跑全量回归；再更新发版说明", body)
        self.assertNotIn("\u200b", body)
        self.assertNotIn("？？？", body)
        self.assertIn("[10:02] 张三: 超过45秒的新话题", body)

        # 2. URL tracking params stripped for LLM prompt, while full URL is still harvested deterministically.
        tracked_url = "https://mp.weixin.qq.com/s/abc123?utm_source=wechat&chksm=99887766&mpshare=1&id=42"
        cleaned_url_line = _strip_url_tracking_for_llm(f"参考 {tracked_url}")
        self.assertIn("id=42", cleaned_url_line)
        self.assertNotIn("utm_source", cleaned_url_line)
        self.assertNotIn("chksm", cleaned_url_line)
        self.assertNotIn("mpshare", cleaned_url_line)

        # 3. Prompt-Cache-friendly schema lives in system_prompt (not repeated in user_prompt),
        #    and about_me schema is omitted when self_names is empty.
        captured = {}

        class InspectPromptClient:
            profile = {"kind": "deepseek", "model": "deepseek-chat"}

            def chat(self, system, user, **_kw):
                captured["system"] = system
                captured["user"] = user
                return {
                    "content": json.dumps({
                        "core_summary": "完成回归并确认发版。",
                        "answer": "今晚发版并先跑回归。",
                        "found": True,
                        "evidence": [{"group": "研发群", "sender": "张三", "time": "2026-09-17 10:00:00", "quote": "今晚发版"}],
                    }, ensure_ascii=False),
                    "usage": {"total_tokens": 40},
                }

        url_msgs = [
            ChatMessage(datetime(2026, 9, 17, 10, 0, 0), "研发群", "张三", f"看看文档 {tracked_url}", sender_id="u1"),
        ]
        res = summarize_messages(
            InspectPromptClient(), "研发群", datetime(2026, 9, 17, 9, 0), datetime(2026, 9, 17, 12, 0), url_msgs,
        )
        self.assertIn("固定JSON结构", captured["system"])
        self.assertNotIn("固定JSON结构", captured["user"])
        self.assertNotIn('"about_me"', captured["system"])
        self.assertNotIn("chksm=", captured["user"])
        self.assertTrue(any("chksm=99887766" in item.get("value", "") for item in res["links_files"]))

        # 4. _compact_summary_for_llm strips empty containers/fields and trims long intermediate quotes.
        verbose = {
            "core_summary": "摘要",
            "topics": [{"title": "话题A", "summary": "内容", "evidence": [{"sender": "张三", "time": "10:00", "quote": "很" * 80}]}],
            "decisions": [],
            "action_items": [],
            "highlights": [],
            "links_files": [],
            "open_questions": [],
            "active_members": [],
            "note": "",
        }
        compacted = _compact_summary_for_llm(verbose)
        self.assertNotIn("decisions", compacted)
        self.assertNotIn("note", compacted)
        self.assertLessEqual(len(compacted["topics"][0]["evidence"][0]["quote"]), 49)
        self.assertLess(
            len(json.dumps(compacted, ensure_ascii=False, separators=(",", ":"))),
            len(json.dumps(verbose, ensure_ascii=False, separators=(",", ":"))),
        )

        # 5. combine_group_summaries & ask_group_messages embed compact schema in system_prompt.
        comb_capture = {}

        class CaptureCombineClient:
            def chat(self, system, user, **_kw):
                comb_capture["system"] = system
                comb_capture["user"] = user
                return {
                    "content": json.dumps({"core_summary": "跨群合并完成"}, ensure_ascii=False),
                    "usage": {"total_tokens": 30},
                }

        combine_group_summaries(CaptureCombineClient(), [
            {"group_name": "群A", "core_summary": "A结论", "decisions": [], "highlights": []},
            {"group_name": "群B", "core_summary": "B结论", "decisions": [], "highlights": []},
        ])
        self.assertIn("固定JSON结构", comb_capture["system"])
        self.assertNotIn("固定JSON结构", comb_capture["user"])
        self.assertNotIn('"decisions":[]', comb_capture["user"])

        qa_capture = {}

        class CaptureAskClient:
            profile = {"kind": "deepseek", "model": "deepseek-chat"}

            def chat(self, system, user, **_kw):
                qa_capture["system"] = system
                qa_capture["user"] = user
                return {
                    "content": json.dumps({"answer": "今晚发版", "found": True, "evidence": []}, ensure_ascii=False),
                    "usage": {"total_tokens": 25},
                }

        ask_group_messages(
            CaptureAskClient(), "研发群", datetime(2026, 9, 17, 9, 0), datetime(2026, 9, 17, 12, 0),
            burst_msgs, "什么时候发版？",
        )
        self.assertIn("固定JSON：", qa_capture["system"])
        self.assertNotIn("固定JSON：", qa_capture["user"])
        self.assertIn("--- 2026-09-17 ---", qa_capture["user"])

    def test_v111_streaming_excel_export_sanitizes_formulas_and_caps_widths(self):
        import openpyxl
        from core.reporter import MAX_COL_WIDTH, STREAM_EXCEL_THRESHOLD, ReportGenerator

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            total_rows = STREAM_EXCEL_THRESHOLD + 250
            many_msgs = [
                ChatMessage(
                    datetime(2026, 9, 17, 10, i % 60, i % 60),
                    "万条大群",
                    "=HYPERLINK(\"http://bad\")" if i == 0 else f"成员{i % 5}",
                    ("=1+1\x00" + "超长内容" * 40) if i == 0 else f"批量消息 #{i}",
                )
                for i in range(total_rows)
            ]
            summary = self.engine.compute_daily_summary(many_msgs[:50], "万条大群", "2026-09-17")
            out_path = ReportGenerator(root).export_to_excel(summary, many_msgs, output_path=root / "stream.xlsx")
            self.assertTrue(out_path.exists())

            wb = openpyxl.load_workbook(out_path)
            try:
                self.assertEqual(wb.sheetnames, ["今日排行与概览", "24小时时段分布", "全天消息明细"])
                ws3 = wb["全天消息明细"]
                self.assertEqual(ws3.max_row, total_rows + 1)
                self.assertTrue(str(ws3["C2"].value).startswith("'="))
                self.assertTrue(str(ws3["E2"].value).startswith("'="))
                self.assertNotIn("\x00", str(ws3["E2"].value))
                for ws in wb.worksheets:
                    for dim in ws.column_dimensions.values():
                        if dim.width is not None:
                            self.assertLessEqual(dim.width, MAX_COL_WIDTH)
            finally:
                wb.close()

    def test_v111_wave2_long_repost_dedup_flood_blob_compress_zero_llm_reduce_and_gzip_client(self):
        import gzip
        import json
        from unittest.mock import patch
        from core.ai_client import CompatibleAIClient
        from core.summarizer import _accumulate_usage, _compress_noise_for_llm, summarize_messages

        # 1. Identical long reposts (>=36 chars) inside a chunk collapse on repeat;
        #    character floods and opaque Base64/Hex blobs shrink dramatically.
        announcement = "【系统公告】本周五晚八点进行数据库主从切换维护，预计影响约十分钟，请各业务线提前做好降级预案并通知值班同事。"
        long_blob = "aB3dE5fG7hJ9kL2mN4pQ6rS8tU0vW1xY3zA5bC7dE9fG2hJ4kL6mN8pQ0rS2tU4vW6xY8zA0bC2dE4fG6hJ8kL0mN2pQ4rS6tU8vW"
        msgs = [
            ChatMessage(datetime(2026, 9, 17, 10, 0), "研发群", "运维A", announcement, sender_id="u1"),
            ChatMessage(datetime(2026, 9, 17, 10, 2), "研发群", "运维B", announcement, sender_id="u2"),
            ChatMessage(datetime(2026, 9, 17, 10, 3), "研发群", "张三", f"哈哈哈哈哈哈哈哈哈哈 太好了！！！！！！ {long_blob}", sender_id="u3"),
        ]
        chunks = chunk_messages(msgs, limit=4000)
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0].count("数据库主从切换维护"), 1)
        self.assertIn("[重复前文，略去", chunks[0])
        self.assertIn("哈哈哈", chunks[0])
        self.assertNotIn("哈哈哈哈哈哈", chunks[0])
        self.assertIn("[长编码串已略(", chunks[0])
        self.assertNotIn(long_blob, chunks[0])
        self.assertIn("https://example.com/" + long_blob, _compress_noise_for_llm("https://example.com/" + long_blob))

        # 2. Zero-LLM fast reduce skips the merge API call when all other chunks are empty/trivial;
        #    Prompt Cache hit tokens are accumulated across DeepSeek & OpenAI usage shapes.
        calls = {"n": 0}
        multi_msgs = [
            ChatMessage(datetime(2026, 9, 17, 9, i % 60), "研发群", "张三", f"第 {i} 条较长的讨论正文 " * 45, sender_id="u1")
            for i in range(1, 10)
        ]

        class OneSubstantiveChunkClient:
            profile = {"kind": "deepseek", "model": "deepseek-chat"}

            def chat(self, _sys, user):
                calls["n"] += 1
                if "第 1/" in user:
                    return {
                        "content": json.dumps({
                            "core_summary": "确定周五晚八点维护。",
                            "topics": [{"title": "主从切换维护", "summary": "周五晚八点执行", "evidence": []}],
                        }, ensure_ascii=False),
                        "usage": {"prompt_tokens": 300, "completion_tokens": 50, "prompt_cache_hit_tokens": 180},
                    }
                return {
                    "content": json.dumps({"core_summary": "本段无实质讨论", "topics": []}, ensure_ascii=False),
                    "usage": {"prompt_tokens": 300, "completion_tokens": 15, "prompt_tokens_details": {"cached_tokens": 220}},
                }

        res = summarize_messages(
            OneSubstantiveChunkClient(),
            "研发群",
            datetime(2026, 9, 17, 9, 0),
            datetime(2026, 9, 17, 10, 0),
            multi_msgs,
            chunk_token_limit=1000,
            max_workers=1,
        )
        self.assertGreaterEqual(res["chunk_count"], 2)
        # Exactly chunk_count calls: ZERO extra merge LLM call!
        self.assertEqual(calls["n"], res["chunk_count"])
        self.assertEqual(res["topics"][0]["title"], "主从切换维护")
        self.assertGreaterEqual(res["usage"].get("cached_tokens", 0), 400)

        usage_acc = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "api_calls": 0}
        _accumulate_usage(usage_acc, {"prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": 80}})
        self.assertEqual(usage_acc["cached_tokens"], 80)

        # 3. CompatibleAIClient transparently decompresses gzip API responses.
        gz_payload = gzip.compress(json.dumps({
            "choices": [{"message": {"content": '{"core_summary":"ok"}'}}],
            "usage": {"total_tokens": 12},
        }).encode("utf-8"))

        class FakeGzipResp:
            headers = {"Content-Encoding": "gzip"}

            def read(self, _n=-1):
                return gz_payload

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        ai_client = CompatibleAIClient({"kind": "deepseek", "base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat", "api_key": "sk-test"})
        with patch.object(ai_client.opener, "open", return_value=FakeGzipResp()) as mock_open:
            out = ai_client.chat("sys", "usr")
        self.assertEqual(out["content"], '{"core_summary":"ok"}')
        req_sent = mock_open.call_args.args[0]
        self.assertIn("gzip", req_sent.get_header("Accept-encoding") or "")

    def test_v111_wave3_ask_token_trimming_system_prefilter_and_assume_filtered(self):
        from core.summarizer import ASK_DEFAULT_TOKEN_BUDGET, _select_relevant_messages

        # 1. Q&A retrieval stops stuffing thousands of unrelated chatter tokens once lexical hits are found.
        chatter = [
            ChatMessage(datetime(2026, 9, 17, 9, i % 60, i % 60), "研发群", f"群友{i % 6}", f"普通日常闲聊第 {i} 条内容用于拉高总字数 " * 5, sender_id=f"u{i % 6}")
            for i in range(240)
        ]
        chatter[50] = ChatMessage(datetime(2026, 9, 17, 10, 0, 0), "研发群", "张三", "本次灰度发布定在周四晚九点由李四负责压测验证", sender_id="u1")
        selected = _select_relevant_messages(chatter, "灰度发布谁负责压测？", ASK_DEFAULT_TOKEN_BUDGET)
        self.assertEqual(ASK_DEFAULT_TOKEN_BUDGET, 6_000)
        self.assertTrue(any("灰度发布定在周四晚九点" in m.content for m in selected))
        # Must select a tight context window instead of padding all 240 unrelated messages!
        self.assertLess(len(selected), 40)

        # 2. Fast pre-filter in StatsEngine.is_system_message matches all system patterns with zero regressions.
        self.assertTrue(self.engine.is_system_message("王五加入了群聊"))
        self.assertTrue(self.engine.is_system_message('"张三"撤回了一条消息'))
        self.assertTrue(self.engine.is_system_message('我拍了拍"李四"'))
        self.assertTrue(self.engine.is_system_message('张三修改群名为“新群名”'))
        self.assertTrue(self.engine.is_system_message("群主已开启群聊邀请确认"))
        self.assertFalse(self.engine.is_system_message("今晚八点上线记得测试"))

        # 3. assume_filtered=True produces identical stats without rescanning pre-filtered lists.
        clean_only = [m for m in self.messages() if not self.engine.is_system_message(m.content, m.msg_type)]
        s_auto = self.engine.compute_daily_summary(self.messages(), "测试群", "2026-09-17")
        s_fast = self.engine.compute_daily_summary(clean_only, "测试群", "2026-09-17", assume_filtered=True)
        self.assertEqual(s_auto.total_messages, s_fast.total_messages)
        self.assertEqual(s_auto.total_words, s_fast.total_words)

    def test_v111_wave4_jielong_chain_fold_multiline_log_dedup_and_concise_template(self):
        import json
        from unittest.mock import patch
        from core.ai_client import CompatibleAIClient
        from core.summarizer import SUMMARY_TEMPLATES, build_system_prompt, summarize_messages

        # 1. WeChat #接龙 incremental signup chains collapse to only the latest complete snapshot.
        jielong_msgs = [
            ChatMessage(datetime(2026, 9, 17, 10, 0), "团建群", "张三", "#接龙\n周五聚餐报名\n1. 张三", sender_id="u1"),
            ChatMessage(datetime(2026, 9, 17, 10, 1), "团建群", "李四", "#接龙\n周五聚餐报名\n1. 张三\n2. 李四", sender_id="u2"),
            ChatMessage(datetime(2026, 9, 17, 10, 2), "团建群", "王五", "#接龙\n周五聚餐报名\n1. 张三\n2. 李四\n3. 王五", sender_id="u3"),
            ChatMessage(datetime(2026, 9, 17, 10, 3), "团建群", "赵六", "#接龙\n周五聚餐报名\n1. 张三\n2. 李四\n3. 王五\n4. 赵六", sender_id="u4"),
        ]
        chunks = chunk_messages(jielong_msgs, limit=4000)
        self.assertEqual(len(chunks), 1)
        self.assertIn("共更新4次，仅保留最新完整记录", chunks[0])
        self.assertEqual(chunks[0].count("周五聚餐报名"), 1)
        self.assertIn("4. 赵六", chunks[0])

        # 2. Pasted multi-line error logs fold consecutive & high-frequency duplicate lines cleanly.
        noisy_log = "\n".join([
            "Traceback (most recent call last):",
            "  File app.py, line 42, in handle",
            "  File app.py, line 42, in handle",
            "  File app.py, line 42, in handle",
            "  File app.py, line 42, in handle",
            "TimeoutError: upstream gateway timeout on shard 1",
            "TimeoutError: upstream gateway timeout on shard 1",
            "TimeoutError: upstream gateway timeout on shard 1",
        ])
        log_chunks = chunk_messages(
            [ChatMessage(datetime(2026, 9, 17, 11, 0), "研发群", "运维", noisy_log, sender_id="u9")],
            limit=4000,
        )
        self.assertIn("同上重复×4", log_chunks[0])
        self.assertIn("同上重复×3", log_chunks[0])

        # 3. Built-in 'concise' template omits verbose secondary fields and passes max_tokens on non-reasoning models.
        self.assertIn("concise", SUMMARY_TEMPLATES)
        sys_concise = build_system_prompt("concise", include_schema=True, include_about_me=False)
        self.assertIn("极简省流", sys_concise)
        self.assertNotIn('"highlights"', sys_concise)
        self.assertNotIn('"atmosphere"', sys_concise)

        captured_bodies = []

        class MockOkResp:
            headers = {}

            def read(self, _n=-1):
                return json.dumps({
                    "choices": [{"message": {"content": '{"core_summary":"四人报名周五聚餐"}'}}],
                    "usage": {"total_tokens": 35},
                }).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        ai_client = CompatibleAIClient({
            "kind": "deepseek", "base_url": "https://api.deepseek.com/v1",
            "model": "deepseek-chat", "api_key": "sk-test",
        })

        def fake_open(req, timeout=30):
            captured_bodies.append(json.loads(req.data.decode("utf-8")))
            return MockOkResp()

        with patch.object(ai_client.opener, "open", side_effect=fake_open):
            res = summarize_messages(
                ai_client, "团建群", datetime(2026, 9, 17, 9, 0), datetime(2026, 9, 17, 12, 0),
                jielong_msgs, template_id="concise",
            )
        self.assertEqual(res["template_id"], "concise")
        self.assertEqual(captured_bodies[0].get("max_tokens"), 900)

    def test_v112_same_minute_timestamp_omission_wall_of_text_trim_and_token_savings_telemetry(self):
        import json
        from core.summarizer import summarize_messages

        # 1. Minute-level [HH:MM] format omits repeated [HH:MM] within the same minute across speakers
        #    and restores [HH:MM] when minute changes or new chunk starts.
        same_min_msgs = [
            ChatMessage(datetime(2026, 9, 17, 10, 5, 1), "研发群", "张三", "准备发版", sender_id="u1"),
            ChatMessage(datetime(2026, 9, 17, 10, 5, 19), "研发群", "李四", "测试已通过", sender_id="u2"),
            ChatMessage(datetime(2026, 9, 17, 10, 5, 42), "研发群", "王五", "监控看板正常", sender_id="u3"),
            ChatMessage(datetime(2026, 9, 17, 10, 6, 3), "研发群", "张三", "开始灰度", sender_id="u1"),
        ]
        chunks = chunk_messages(same_min_msgs, limit=4000)
        self.assertEqual(len(chunks), 1)
        lines = chunks[0].splitlines()
        self.assertIn("[10:05] 张三: 准备发版", lines)
        self.assertIn("李四: 测试已通过", lines)
        self.assertIn("王五: 监控看板正常", lines)
        self.assertNotIn("[10:05] 李四:", chunks[0])
        self.assertIn("[10:06] 张三: 开始灰度", lines)

        # 2. Single pasted wall-of-text >2,400 chars is head+tail trimmed cleanly before LLM calls.
        wall = "开头关键结论。" + ("正文段落描述细节与背景信息" * 500) + "结尾行动项确认。"
        wall_chunks = chunk_messages(
            [ChatMessage(datetime(2026, 9, 17, 10, 7, 0), "研发群", "张三", wall, sender_id="u1")],
            limit=4000,
        )
        self.assertEqual(len(wall_chunks), 1)
        self.assertIn("开头关键结论。", wall_chunks[0])
        self.assertIn("结尾行动项确认。", wall_chunks[0])
        self.assertIn("略去中间", wall_chunks[0])
        self.assertLess(len(wall_chunks[0]), len(wall) // 2)

        # 3. summarize_messages reports token_savings telemetry accurately.
        class StubClient:
            profile = {"kind": "deepseek", "model": "deepseek-chat"}

            def chat(self, _s, _u, **_kw):
                return {
                    "content": json.dumps({"core_summary": "完成灰度发版"}, ensure_ascii=False),
                    "usage": {"total_tokens": 50},
                }

        res = summarize_messages(
            StubClient(), "研发群", datetime(2026, 9, 17, 10, 0), datetime(2026, 9, 17, 11, 0),
            same_min_msgs + [ChatMessage(datetime(2026, 9, 17, 10, 7, 0), "研发群", "张三", wall * 2, sender_id="u1")],
        )
        ts = res.get("token_savings") or {}
        self.assertGreater(ts.get("raw_tokens", 0), ts.get("compressed_tokens", 0))
        self.assertGreater(ts.get("saved_tokens", 0), 0)
        self.assertGreater(ts.get("saved_pct", 0.0), 10.0)

    def test_v112_long_nickname_alias_compression_and_lossless_expansion(self):
        import json
        from core.summarizer import _build_speaker_alias_map, summarize_messages

        long_nick = "【华东大区-高级架构顾问】王小明（24h在线）"
        msgs = [
            ChatMessage(datetime(2026, 9, 17, 10, i, 0), "业务群", long_nick, f"第 {i} 轮方案确认进度", sender_id="u1")
            for i in range(1, 7)
        ] + [
            ChatMessage(datetime(2026, 9, 17, 10, 9, 0), "业务群", "张三", "收到，配合执行", sender_id="u2"),
        ]
        fwd, rev = _build_speaker_alias_map(msgs)
        self.assertIn(long_nick, fwd)
        self.assertNotIn("张三", fwd)
        code = fwd[long_nick]
        self.assertEqual(rev[code], long_nick)

        captured_prompt = {}

        class AliasEchoClient:
            profile = {"kind": "deepseek", "model": "deepseek-chat"}

            def chat(self, _sys, user, **_kw):
                captured_prompt["user"] = user
                return {
                    "content": json.dumps({
                        "core_summary": f"{code} 主导完成了六轮方案确认。",
                        "topics": [{
                            "title": "方案确认",
                            "summary": f"{code} 同步六轮进展",
                            "evidence": [{"sender": code, "time": "10:01", "quote": "第 1 轮方案确认进度"}],
                        }],
                        "decisions": [],
                        "action_items": [{"task": "落地发布", "owner": code.strip("〔〕"), "deadline": "周五", "evidence": []}],
                        "active_members": [{"name": code, "contribution": "推动方案"}],
                    }, ensure_ascii=False),
                    "usage": {"total_tokens": 45},
                }

        res = summarize_messages(
            AliasEchoClient(), "业务群", datetime(2026, 9, 17, 10, 0), datetime(2026, 9, 17, 11, 0), msgs,
        )
        # Long nickname appears ONLY once in the chunk legend, replaced by 〔M1〕 in all 6 message lines!
        self.assertEqual(captured_prompt["user"].count(long_nick), 1)
        self.assertIn(f"成员简称：{code}={long_nick}", captured_prompt["user"])
        # Final summary restores full original nickname everywhere with ZERO leaked short codes!
        blob = json.dumps(res, ensure_ascii=False)
        self.assertNotIn(code, blob)
        self.assertIn(long_nick, res["core_summary"])
        self.assertEqual(res["topics"][0]["evidence"][0]["sender"], long_nick)
        self.assertEqual(res["action_items"][0]["owner"], long_nick)
        self.assertEqual(res["active_members"][0]["name"], long_nick)

    def test_v112_fast_utf8_token_estimator_redaction_prefilters_and_keyword_fast_path(self):
        from core.summarizer import filter_messages_by_keyword, filter_noise_messages, redact_sensitive_text

        # 1. Zero-regex UTF-8 estimate_tokens matches ASCII, CJK, and mixed text accurately.
        self.assertEqual(estimate_tokens(""), 1)
        self.assertEqual(estimate_tokens("hello world"), 2)
        self.assertEqual(estimate_tokens("今天发布新版本"), 8)
        self.assertEqual(estimate_tokens("中文 test"), 3)

        # 2. Fast-path redact_sensitive_text preserves clean Chinese text and still scrubs every secret/PII class.
        self.assertEqual(redact_sensitive_text("纯中文讨论没有任何敏感信息"), "纯中文讨论没有任何敏感信息")
        mixed_pii = "联系 13812345678 / test@example.com / sk-proj-1234567890abcdef"
        red = redact_sensitive_text(mixed_pii)
        self.assertNotIn("13812345678", red)
        self.assertNotIn("test@example.com", red)
        self.assertNotIn("sk-proj-1234567890abcdef", red)

        # 3. Single-term CJK & ASCII keyword fast paths and cached-sender noise filter match exact semantics.
        sample = [
            ChatMessage(datetime(2026, 9, 17, 10, 0), "研发群", "打卡机器人", "今日打卡通知", sender_id="b1"),
            ChatMessage(datetime(2026, 9, 17, 10, 1), "研发群", "张三", "今晚发版 DeepSeek 接入", sender_id="u1"),
            ChatMessage(datetime(2026, 9, 17, 10, 2), "研发群", "李四", "普通闲聊", sender_id="u2"),
        ]
        self.assertEqual(len(filter_messages_by_keyword(sample, "发版")), 1)
        self.assertEqual(len(filter_messages_by_keyword(sample, "deepseek")), 1)
        self.assertEqual(len(filter_noise_messages(sample, ignored_senders=["机器人"])), 2)

        # 4. Multi-group HTML digest renders TOC + print rules + token_savings/cached_tokens,
        #    and parse_pasted_chat_text supports timestamp-first WeChat/QQ exports.
        from core.summarizer import parse_pasted_chat_text, summaries_to_html, summary_to_markdown

        s1 = {
            "group_name": "研发群",
            "start": "2026-09-17 09:00:00",
            "end": "2026-09-17 18:00:00",
            "message_count": 30,
            "core_summary": "完成压测",
            "usage": {"total_tokens": 500, "prompt_tokens": 400, "completion_tokens": 100, "cached_tokens": 260},
            "token_savings": {"raw_tokens": 1000, "compressed_tokens": 600, "saved_tokens": 400, "saved_pct": 40.0},
        }
        s2 = {
            "group_name": "运营群",
            "start": "2026-09-17 09:00:00",
            "end": "2026-09-17 18:00:00",
            "message_count": 20,
            "core_summary": "确认公告",
        }
        md_s1 = summary_to_markdown(s1)
        self.assertIn("缓存命中 260", md_s1)
        self.assertIn("40.0%", md_s1)
        html_bundle = summaries_to_html([s1, s2])
        self.assertIn("href=\"#grp-0\"", html_bundle)
        self.assertIn("href=\"#grp-1\"", html_bundle)
        self.assertIn("研发群", html_bundle)
        self.assertIn("运营群", html_bundle)
        self.assertIn("@media print", html_bundle)

        pasted_tf = (
            "2026-09-17 10:00:00 张三\n"
            "周四晚八点灰度发布\n"
            "2026/09/17 10:02:15 李四: 收到，负责监控\n"
        )
        parsed_tf = parse_pasted_chat_text(pasted_tf)
        self.assertEqual(len(parsed_tf), 2)
        self.assertEqual(parsed_tf[0].sender_nickname, "张三")
        self.assertEqual(parsed_tf[0].content, "周四晚八点灰度发布")
        self.assertEqual(parsed_tf[1].sender_nickname, "李四")
        self.assertEqual(parsed_tf[1].content, "收到，负责监控")

        # 5. Atomic single-transaction replace_daily_summary(hot_words=...) persists stats + topics together.
        with tempfile.TemporaryDirectory() as tmp:
            store = StorageManager(Path(tmp) / "atomic_stats.db")
            day_msgs = [
                ChatMessage(datetime(2026, 9, 17, 10, 0), "研发群", "张三", "发版压测完成", sender_id="u1"),
            ]
            day_summary = self.engine.compute_daily_summary(day_msgs, "研发群", "2026-09-17")
            store.replace_daily_summary(
                "g1@chatroom",
                day_summary,
                hot_words=[{"word": "压测", "count": 4}, {"word": "发版", "count": 2}],
            )
            loaded = store.get_daily_summary("g1@chatroom", "2026-09-17")
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded.total_messages, 1)
            topics = store.search_topic_history("压测", group_id="g1@chatroom")
            self.assertEqual(len(topics), 1)
            self.assertEqual(topics[0]["hit_count"], 4)

    def test_v112_wave12_url_host_compaction_cjk_alias_rich_regex_and_combine_links(self):
        import json
        from core.summarizer import (
            _build_speaker_alias_map,
            _extract_query_terms,
            _strip_url_tracking_for_llm,
            chunk_messages,
            combine_group_summaries,
            extract_shared_resources,
            format_message_compact,
        )

        # 1. Link cards compact to host / github owner/repo; WeChat mp tracking params stripped.
        self.assertEqual(
            _strip_url_tracking_for_llm("[链接] 架构演进 (https://mp.weixin.qq.com/s/abc?__biz=MzA&mid=1&idx=1&sn=deadbeef)"),
            "[链接] 架构演进 (mp.weixin.qq.com)",
        )
        self.assertEqual(
            _strip_url_tracking_for_llm("[链接] 微信总结助手 (https://github.com/Mole-33/wechat-chat-summary/releases/tag/v1.11)"),
            "[链接] 微信总结助手 (github.com/Mole-33/wechat-chat-summary)",
        )
        raw_mp = _strip_url_tracking_for_llm("看下 https://mp.weixin.qq.com/s?__biz=MzA&mid=9&idx=1&sn=abc&keep=1")
        self.assertIn("keep=1", raw_mp)
        self.assertNotIn("__biz", raw_mp)
        self.assertNotIn("mid=9", raw_mp)

        # 2. Rich message regexes match [小程序·腾讯文档] & [聊天记录], and [图片 md5=...] collapses & strips md5.
        rich_msgs = [
            ChatMessage(datetime(2026, 9, 17, 10, 0), "研发群", "张三", "[小程序·腾讯文档] 周报收集表", sender_id="u1"),
            ChatMessage(datetime(2026, 9, 17, 10, 1), "研发群", "李四", "[聊天记录] 发版评审纪要：周四上线", sender_id="u2"),
            ChatMessage(datetime(2026, 9, 17, 10, 2), "研发群", "王五", "[图片 md5=0123456789abcdef0123456789abcdef]", sender_id="u3"),
            ChatMessage(datetime(2026, 9, 17, 10, 2, 5), "研发群", "王五", "[图片 md5=fedcba9876543210fedcba9876543210]", sender_id="u3"),
        ]
        res = extract_shared_resources(rich_msgs, resource_type="all")
        types_found = {r["type"] for r in res["resources"]}
        self.assertIn("miniprogram", types_found)
        self.assertIn("forward", types_found)
        img_line = format_message_compact(rich_msgs[2])
        self.assertNotIn("0123456789abcdef", img_line)
        self.assertIn("[图片]", img_line)

        # 3. CJK 5-9 char title nickname aliasing + single-hit chunk legend omission.
        cjk_nick = "产品经理-王小明"
        cjk_msgs = [
            ChatMessage(datetime(2026, 9, 17, 10, i, 0), "研发群", cjk_nick, f"同步第 {i} 项核心排期", sender_id="u9")
            for i in range(1, 7)
        ]
        fwd, _rev = _build_speaker_alias_map(cjk_msgs)
        self.assertIn(cjk_nick, fwd)
        # Single-hit chunk restores raw nickname inline without emitting legend bloat.
        single_hit_chunks = chunk_messages(cjk_msgs[:1], limit=4000, speaker_aliases=fwd)
        self.assertEqual(len(single_hit_chunks), 1)
        self.assertNotIn("成员简称：", single_hit_chunks[0])
        self.assertIn(cjk_nick, single_hit_chunks[0])

        # 4. Q&A query terms drop Chinese stopwords while keeping domain terms.
        q_terms = _extract_query_terms("群里今天讨论了什么灰度发布方案？")
        self.assertNotIn("群里", q_terms)
        self.assertNotIn("今天", q_terms)
        self.assertNotIn("什么", q_terms)
        self.assertTrue(any("灰度" in t or "发布" in t for t in q_terms))

        # 5. combine_group_summaries omits links_files from LLM prompt and deterministically merges them tagged.
        captured_user = {}

        class CombineInspectClient:
            profile = {"kind": "deepseek", "model": "deepseek-chat"}

            def chat(self, _sys, user, **_kw):
                captured_user["prompt"] = user
                return {
                    "content": json.dumps({
                        "core_summary": "跨群总览完成",
                        "topics": [],
                        "decisions": [],
                        "action_items": [],
                        "highlights": [],
                        "links_files": [],
                    }, ensure_ascii=False),
                    "usage": {"total_tokens": 30},
                }

        combined = combine_group_summaries(CombineInspectClient(), [
            {
                "group_name": "研发群", "start": "2026-09-17 09:00", "end": "2026-09-17 18:00",
                "message_count": 10, "core_summary": "压测完成",
                "links_files": [{"type": "链接", "value": "https://example.com/spec-v1", "sender": "张三", "time": "10:00"}],
            },
            {
                "group_name": "运营群", "start": "2026-09-17 09:00", "end": "2026-09-17 18:00",
                "message_count": 8, "core_summary": "公告就绪",
                "links_files": [{"type": "文件", "value": "活动排期.xlsx", "sender": "李四", "time": "11:00"}],
            },
        ])
        self.assertNotIn("https://example.com/spec-v1", captured_user["prompt"])
        self.assertEqual(len(combined["links_files"]), 2)
        self.assertIn("【研发群】", combined["links_files"][0]["sender"])
        self.assertIn("【运营群】", combined["links_files"][1]["sender"])

    def test_v113_wave20_alias_overlap_safety_concise_prompt_idf_qa_dedup_and_strict_false_json(self):
        import json
        from core.summarizer import (
            _dedup_merged_summary,
            _select_relevant_messages,
            _try_parse_json,
            ask_group_messages,
            build_system_prompt,
            chunk_messages,
        )

        # 1. Concise system prompt does not contradict schema by forcing 40-char evidence.
        concise_sys = build_system_prompt("concise", include_schema=True, include_about_me=False)
        self.assertNotIn("不超过40字的原文依据", concise_sys)
        self.assertIn("安全边界", concise_sys)

        # 2. strict=False parses JSON containing literal newlines without paid repair calls.
        raw_nl = '{"core_summary": "第一行要点\n第二行要点", "topics": []}'
        parsed_nl, ok_nl = _try_parse_json(raw_nl)
        self.assertTrue(ok_nl)
        self.assertIn("第一行要点\n第二行要点", parsed_nl["core_summary"])

        # 3. Near-duplicate topics, action_items, and about_me consolidate cleanly while merging evidence.
        merged = _dedup_merged_summary({
            "topics": [
                {"title": "v1.13 灰度发布排期", "summary": "确认周四晚发布", "evidence": [{"sender": "张三", "time": "10:00", "quote": "周四晚发布"}]},
                {"title": "v1.13 灰度发布排期确认", "summary": "补充回滚演练", "evidence": [{"sender": "李四", "time": "10:05", "quote": "做回滚演练"}]},
            ],
            "action_items": [
                {"task": "提交全量回归测试报告", "owner": "未明确", "deadline": "未明确", "evidence": []},
                {"task": "提交回归测试报告", "owner": "王五", "deadline": "周四 18:00", "evidence": [{"sender": "王五", "time": "10:10", "quote": "周四前交报告"}]},
            ],
            "about_me": [
                {"type": "@我", "summary": "请确认发版窗口", "evidence": [{"sender": "张三", "time": "10:00", "quote": "@我 确认窗口"}]},
                {"type": "@我", "summary": "请确认发版窗口", "evidence": [{"sender": "李四", "time": "10:02", "quote": "同问窗口"}]},
            ],
        })
        self.assertEqual(len(merged["topics"]), 1)
        self.assertEqual(len(merged["topics"][0]["evidence"]), 2)
        self.assertEqual(len(merged["action_items"]), 1)
        self.assertEqual(merged["action_items"][0]["owner"], "王五")
        self.assertEqual(len(merged["about_me"]), 1)

        # 4. IDF Q&A scoring elevates rare entity ("Redis") over group-name poisoning ("研发群").
        qa_msgs = [
            ChatMessage(datetime(2026, 9, 17, 10, i % 60, 0), "研发群", "群友A", f"日常同步进度条目 {i}，继续推进测试任务", sender_id="u1")
            for i in range(80)
        ]
        qa_msgs[12] = ChatMessage(
            datetime(2026, 9, 17, 10, 12, 0), "研发群", "架构师", "Redis 连接池内存泄漏根因是长连接未释放", sender_id="u9"
        )
        sel = _select_relevant_messages(qa_msgs, "研发群里 Redis 内存泄漏根因是什么？", token_budget=2000)
        self.assertTrue(any("Redis" in m.content for m in sel))
        self.assertLess(len(sel), len(qa_msgs))

        # 5. ask_group_messages salvages truncated JSON answer without dumping raw braces.
        class TruncatedAskClient:
            profile = {"kind": "deepseek", "model": "deepseek-chat"}

            def chat(self, _s, _u, **_kw):
                return {"content": '{"answer": "根因是长连接未释放。", "found": true, "evidence": [{"group": "研发群"', "usage": {"total_tokens": 25}}

        qa_out = ask_group_messages(
            TruncatedAskClient(), "研发群", datetime(2026, 9, 17, 9, 0), datetime(2026, 9, 17, 18, 0),
            qa_msgs[:15], "Redis 泄漏根因？",
        )
        self.assertEqual(qa_out["answer"], "根因是长连接未释放。")
        self.assertTrue(qa_out["found"])

        # 6. chunk_messages never leaks 〔M1〕 into overlap context & skips overlap on >=30 min silence gaps.
        long_nick = "【平台架构部-首席工程师】陈小明"
        # 6a. Continuous discussion across chunk boundary: overlap uses expanded real name, never 〔M1〕.
        cont_msgs = [
            ChatMessage(datetime(2026, 9, 17, 9, i * 2, 0), "研发群", long_nick, f"上午讨论编号{i}：" + ("架构评审方案细节" * 40), sender_id="u1")
            for i in range(1, 5)
        ]
        cont_chunks = chunk_messages(cont_msgs, limit=1000, speaker_aliases={long_nick: "〔M1〕"})
        self.assertGreaterEqual(len(cont_chunks), 2)
        self.assertIn("[前段衔接上下文", cont_chunks[1])
        overlap_header = cont_chunks[1].split("[本段正文开始]", 1)[0]
        self.assertIn(long_nick, overlap_header)
        overlap_only = overlap_header.split("[前段衔接上下文", 1)[1]
        self.assertNotIn("〔M1〕", overlap_only)

        # 6b. Silence gap >= 30 min across chunk boundary omits overlap context completely.
        gap_msgs = [
            ChatMessage(datetime(2026, 9, 17, 9, 1, 0), "研发群", long_nick, "上午议题一：" + ("架构评审方案细节" * 40), sender_id="u1"),
            ChatMessage(datetime(2026, 9, 17, 9, 3, 0), "研发群", long_nick, "上午议题二：" + ("架构评审方案细节" * 40), sender_id="u1"),
            ChatMessage(datetime(2026, 9, 17, 14, 0, 0), "研发群", "李四", "下午新议题：" + ("发布清单核验事项" * 40), sender_id="u2"),
        ]
        gap_chunks = chunk_messages(gap_msgs, limit=1000, speaker_aliases={long_nick: "〔M1〕"})
        self.assertEqual(len(gap_chunks), 2)
        self.assertNotIn("[前段衔接上下文", gap_chunks[1])

    def test_v114_wave25_hotwords_storage_reporter_models_and_summarizer_fixes(self):
        import json
        import sqlite3
        from core.models import ChatMessage
        from core.reporter import _sanitize_excel_text
        from core.stats_engine import extract_hot_words, extract_interactions
        from core.storage import StorageManager
        from core.summarizer import (
            _collapse_consecutive_spam,
            _expand_speaker_aliases,
            _extract_deterministic_links_files,
            _extract_direct_self_mentions,
            _select_relevant_messages,
            _strip_url_tracking_for_llm,
            anonymize_summary,
            chunk_messages,
            combine_group_summaries,
        )

        # 1. Fixed _STOP_EDGE_CHARS preserves real work/tech Chinese hot words & ignores quoted @mentions.
        hw_msgs = [
            ChatMessage(datetime(2026, 9, 17, 10, i, 0), "研发群", "张三", "发版 上线 开发 方案 接口 性能 数据库", sender_id="u1")
            for i in range(5)
        ]
        hw_words = {item["word"] for item in extract_hot_words(hw_msgs, top_n=12)}
        for expected in ("发版", "上线", "开发", "方案", "接口", "性能"):
            self.assertIn(expected, hw_words)

        inter_msgs = [
            ChatMessage(datetime(2026, 9, 17, 10, 0), "研发群", "张三", "同意 [引用 李四: @王五 请核对]", sender_id="u1"),
            ChatMessage(datetime(2026, 9, 17, 10, 1), "研发群", "李四", "收到", sender_id="u2"),
            ChatMessage(datetime(2026, 9, 17, 10, 2), "研发群", "王五", "好", sender_id="u3"),
        ]
        pairs = {(p["from"], p["to"]) for p in extract_interactions(inter_msgs)}
        self.assertIn(("张三", "李四"), pairs)
        self.assertNotIn(("张三", "王五"), pairs)

        # 2. ChatMessage.word_count handles quote-only & multiline quote replies accurately.
        self.assertEqual(ChatMessage(datetime(2026, 9, 17, 10, 0), "g", "u", "[引用 李四: 很长的原文]", msg_type="quote").word_count, 0)
        self.assertEqual(ChatMessage(datetime(2026, 9, 17, 10, 0), "g", "u", "收到\n[引用 李四: 很长的原文]", msg_type="quote").word_count, 2)

        # 3. _sanitize_excel_text blocks leading-space/newline formula injection.
        self.assertTrue(_sanitize_excel_text(" =CMD|'/C calc'!A0").startswith("'"))
        self.assertTrue(_sanitize_excel_text("\n+1+1").startswith("'"))

        # 4. StorageManager.get_period_summary prefers latest real nickname over '未知成员'.
        from core.models import GroupDailySummary, MemberDailyStat

        with tempfile.TemporaryDirectory() as tmp:
            sm = StorageManager(db_path=Path(tmp) / "stats.db")
            for day, nick in (("2026-09-15", "未知成员"), ("2026-09-16", "张三"), ("2026-09-17", "Alice")):
                sm.replace_daily_summary(
                    "g1",
                    GroupDailySummary(
                        group_name="研发群",
                        date_str=day,
                        total_messages=10,
                        total_members_spoke=1,
                        total_words=100,
                        peak_hour=10,
                        peak_hour_count=10,
                        member_stats=[
                            MemberDailyStat(
                                nickname=nick, member_key="u1", message_count=10,
                                total_words=100, ratio=1.0, first_msg_time="10:00:00",
                                last_msg_time="10:10:00", rank=1,
                            )
                        ],
                    ),
                )
            period, covered = sm.get_period_summary("g1", days=7)
            self.assertEqual(covered, 3)
            self.assertEqual(period.member_stats[0].nickname, "Alice")

        # 5. redact_pii=True redacts [文件] & [链接] card PII in _extract_deterministic_links_files.
        pii_msgs = [
            ChatMessage(datetime(2026, 9, 17, 10, 0), "研发群", "张三", "[文件] 客户13812345678名单.xlsx", sender_id="u1"),
            ChatMessage(datetime(2026, 9, 17, 10, 1), "研发群", "张三", "[链接] 详情 (https://example.com/?email=alice@corp.com)", sender_id="u1"),
        ]
        det_pii = _extract_deterministic_links_files(pii_msgs, redact_pii=True)
        joined_pii = json.dumps(det_pii, ensure_ascii=False)
        self.assertNotIn("13812345678", joined_pii)
        self.assertNotIn("alice@corp.com", joined_pii)

        # 6. Multi-group spam/bubble merge & heterogeneous media/ack folding preserve group boundaries.
        cross_msgs = [
            ChatMessage(datetime(2026, 9, 17, 10, 0, 0), "研发群", "张三", "今晚发版", sender_id="u1"),
            ChatMessage(datetime(2026, 9, 17, 10, 0, 10), "家庭群", "张三", "晚上吃火锅", sender_id="u1"),
        ]
        collapsed_cross = _collapse_consecutive_spam(cross_msgs)
        self.assertEqual(len(collapsed_cross), 2)

        het_media = [
            ChatMessage(datetime(2026, 9, 17, 10, 0, i), "研发群", f"群友{i % 3}", "[图片]" if i % 2 == 0 else "[动画表情]", sender_id=f"u{i % 3}")
            for i in range(6)
        ]
        collapsed_het = _collapse_consecutive_spam(het_media)
        self.assertEqual(len(collapsed_het), 1)
        self.assertIn("图片×3", collapsed_het[0][0].content)
        self.assertIn("动画表情×3", collapsed_het[0][0].content)

        # 7. anonymize_summary single-pass avoids double-replacement & _expand_speaker_aliases handles [M1] / M1、M2.
        anon = anonymize_summary({
            "group_name": "研发群",
            "core_summary": "A和张三讨论API设计",
            "active_members": [{"name": "A", "note": "主讲"}, {"name": "张三", "note": "评审"}],
        })
        self.assertIn("API设计", anon["core_summary"])
        self.assertNotIn("成员成员", anon["core_summary"])

        expanded = _expand_speaker_aliases(
            {"core_summary": "[M1]确认周五发布 Mac M1 客户端", "action_items": [{"owner": "M1、M2", "task": "跟进"}]},
            {"〔M1〕": "陈小明", "〔M2〕": "李四"},
        )
        self.assertIn("陈小明确认周五发布 Mac M1 客户端", expanded["core_summary"])
        self.assertEqual(expanded["action_items"][0]["owner"], "陈小明、李四")

        # 8. _extract_direct_self_mentions ignores emails & prefix nicknames, and _select_relevant_messages never returns 0.
        mention_msgs = [
            ChatMessage(datetime(2026, 9, 17, 10, 0), "研发群", "李四", "发邮件给 test@wang.com 谢谢", sender_id="u2"),
            ChatMessage(datetime(2026, 9, 17, 10, 1), "研发群", "李四", "@王五 请确认接口", sender_id="u2"),
            ChatMessage(datetime(2026, 9, 17, 10, 2), "研发群", "李四", "@王 请看下发布单", sender_id="u2"),
        ]
        m_hits = _extract_direct_self_mentions(mention_msgs, ["wang", "王"])
        self.assertEqual(len(m_hits), 1)
        self.assertIn("请看下发布单", m_hits[0]["summary"])

        tiny_sel = _select_relevant_messages(
            [
                ChatMessage(datetime(2026, 9, 17, 10, 0), "研发群", "张三", "简短历史消息", sender_id="u1"),
                ChatMessage(datetime(2026, 9, 17, 10, 5), "研发群", "李四", "超长收尾" * 400, sender_id="u2"),
            ],
            "完全无关问题XYZ",
            token_budget=40,
        )
        self.assertGreaterEqual(len(tiny_sel), 1)

        # 9. Long query-less URL > 80 chars compacts cleanly & chunk boundary never leaves dangling [重复前文].
        long_url = "https://cdn.example.com/assets/2026/09/17/very/deep/signed/path/segment/abcdef1234567890abcdef1234567890.png"
        comp_url = _strip_url_tracking_for_llm(f"看下 {long_url}")
        self.assertLess(len(comp_url), len(long_url))
        self.assertIn("https://cdn.example.com/assets/2026/…", comp_url)

        repeat_body = "关于下周四全量灰度发布与回滚演练的核心结论与检查清单：" + ("系统核验步骤明细" * 28)
        dup_boundary = [
            ChatMessage(datetime(2026, 9, 17, 9, 0), "研发群", "张三", repeat_body, sender_id="u1"),
            ChatMessage(datetime(2026, 9, 17, 9, 2), "研发群", "李四", "补充说明：" + ("接口压测指标数据" * 42), sender_id="u2"),
            ChatMessage(datetime(2026, 9, 17, 9, 4), "研发群", "王五", repeat_body, sender_id="u3"),
        ]
        bd_chunks = chunk_messages(dup_boundary, limit=725)
        self.assertGreaterEqual(len(bd_chunks), 2)
        self.assertNotIn("[重复前文", bd_chunks[-1])

    def test_v115_wave29_hotwords_particle_trim_interactions_email_and_storage_prefix_seek(self):
        from core.models import ChatMessage
        from core.stats_engine import StatsEngine, extract_hot_words, extract_interactions
        from core.storage import StorageManager

        # 1. 3-4 char Chinese runs with leading/trailing particles ("发版了", "的接口") extract core words & skip KB/MB.
        msgs = [
            ChatMessage(datetime(2026, 9, 17, 10, i, 0), "研发群", "张三", "发版了 的接口 [文件] 报告.pdf (12 MB) API", sender_id="u1")
            for i in range(4)
        ] + [
            ChatMessage(datetime(2026, 9, 17, 10, 5), "研发群", "李四", "api", sender_id="u2"),
            ChatMessage(datetime(2026, 9, 17, 10, 6), "研发群", "王五", "Api", sender_id="u3"),
        ]
        hw = {item["word"] for item in extract_hot_words(msgs, top_n=12)}
        self.assertIn("发版", hw)
        self.assertIn("接口", hw)
        self.assertIn("API", hw)
        self.assertNotIn("MB", hw)

        # 2. extract_interactions ignores emails and matches multi-word nicknames (@Alex Chen\u2005).
        inter = [
            ChatMessage(datetime(2026, 9, 17, 10, 0), "研发群", "Alex Chen", "大家好", sender_id="u1"),
            ChatMessage(datetime(2026, 9, 17, 10, 1), "研发群", "张三", "发邮件给 alice@company.com 并 @Alex Chen\u2005请核对", sender_id="u2"),
        ]
        pairs = {(p["from"], p["to"]) for p in extract_interactions(inter)}
        self.assertIn(("张三", "Alex Chen"), pairs)
        self.assertNotIn(("张三", "company.com"), pairs)

        # 3. StatsEngine.is_system_message recognizes msg_type="系统消息" & StorageManager.get_meta_by_prefixes is exact-case.
        self.assertTrue(StatsEngine().is_system_message("任意内容", "系统消息"))
        with tempfile.TemporaryDirectory() as tmp:
            sm = StorageManager(db_path=Path(tmp) / "stats.db")
            sm.set_meta("last_summary:g1", "2026-09-17")
            sm.set_meta("LAST_SUMMARY:g2", "2026-09-17")
            got = sm.get_meta_by_prefixes(("last_summary:",))
            self.assertIn("last_summary:g1", got)
            self.assertNotIn("LAST_SUMMARY:g2", got)

    def test_v115_wave30_ooxml_stream_excel_pii_fenced_json_about_me_and_html_note(self):
        import json
        import openpyxl
        from core.models import ChatMessage, GroupDailySummary, MemberDailyStat
        from core.reporter import ReportGenerator, STREAM_EXCEL_THRESHOLD
        from core.summarizer import (
            _safe_html_link,
            _try_parse_json,
            anonymize_summary,
            combine_group_summaries,
            format_message_compact,
            redact_sensitive_text,
            summary_to_html,
            summary_to_obsidian_markdown,
        )

        # 1. OOXML template-zip streaming Sheet 3 (>STREAM_EXCEL_THRESHOLD rows) loads cleanly via openpyxl
        #    and strips U+FFFE/U+FFFF while preserving Sheet 1 merge & auto_filter.
        row_count = STREAM_EXCEL_THRESHOLD + 25
        msgs = [
            ChatMessage(
                datetime(2026, 9, 17, 9 + (i // 3600), (i // 60) % 60, i % 60),
                "研发群",
                "张三" if i % 2 == 0 else "李四",
                f"=SUM(A1) 第{i}条消息\ufffe测试",
                sender_id=f"u{i % 2}",
            )
            for i in range(row_count)
        ]
        summary_obj = GroupDailySummary(
            group_name="研发群",
            date_str="2026-09-17",
            total_messages=row_count,
            total_members_spoke=2,
            total_words=row_count * 8,
            peak_hour=9,
            peak_hour_count=row_count,
            member_stats=[
                MemberDailyStat(
                    nickname="张三", member_key="u0", message_count=row_count // 2,
                    total_words=4000, ratio=0.5, first_msg_time="09:00:00", last_msg_time="09:15:00", rank=1,
                ),
            ],
        )
        with tempfile.TemporaryDirectory() as tmp:
            rg = ReportGenerator(output_dir=Path(tmp))
            xlsx_path = rg.export_to_excel(summary_obj, messages=msgs)
            wb = openpyxl.load_workbook(xlsx_path, data_only=True)
            self.assertEqual(len(wb.sheetnames), 3)
            ws1 = wb.worksheets[0]
            self.assertTrue(any(str(r) == "A1:G1" for r in ws1.merged_cells.ranges))
            ws3 = wb.worksheets[2]
            self.assertEqual(ws3.max_row, row_count + 1)
            self.assertTrue(str(ws3["E2"].value).startswith("'=SUM(A1)"))
            self.assertNotIn("\ufffe", str(ws3["E2"].value))
            wb.close()

        # 2. CJK-adjacent email & API keys (sk_, AIza, github_pat_) redacted; repeated long text redacts PII BEFORE dedup.
        red = redact_sensitive_text("请联系alice@corp.com或密钥sk_live_1234567890abcdef和AIzaSyA1234567890abcdefghijk测试")
        self.assertNotIn("alice@corp.com", red)
        self.assertNotIn("sk_live_1234567890abcdef", red)
        self.assertNotIn("AIzaSyA1234567890abcdefghijk", red)

        long_secret = "项目排期明细与客户联系方式确认函：" + ("详细步骤说明内容" * 15) + "，电话13812345678请务必保密。"
        seen_long = set()
        m_a = ChatMessage(datetime(2026, 9, 17, 10, 0), "研发群", "张三", long_secret, sender_id="u1")
        m_b = ChatMessage(datetime(2026, 9, 17, 10, 1), "研发群", "李四", long_secret, sender_id="u2")
        line_a = format_message_compact(m_a, seen_long_texts=seen_long, redact_pii=True)
        line_b = format_message_compact(m_b, seen_long_texts=seen_long, redact_pii=True)
        self.assertNotIn("13812345678", line_a)
        self.assertNotIn("13812345678", line_b)
        self.assertIn("[重复前文", line_b)

        # 3. Valid JSON containing ```json``` fence parses directly without truncation.
        raw_with_fence = json.dumps({"core_summary": "示例：```json\n{\"a\":1}\n``` 完成", "topics": []}, ensure_ascii=False)
        parsed, ok = _try_parse_json(raw_with_fence)
        self.assertTrue(ok)
        self.assertIn("完成", parsed["core_summary"])

        # 4. combine_group_summaries preserves & tags about_me across groups deterministically.
        class _DummyCombineClient:
            profile = {"kind": "openai", "model": "gpt-4o"}

            def chat(self, system_prompt, user_prompt, **kwargs):
                return {
                    "content": json.dumps({"core_summary": "跨群总览", "topics": [], "decisions": [], "action_items": [], "open_questions": [], "active_members": []}, ensure_ascii=False),
                    "usage": {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70},
                }

        combined = combine_group_summaries(
            _DummyCombineClient(),
            [
                {"group_name": "研发群", "core_summary": "发版", "about_me": [{"type": "被@", "summary": "请确认接口"}], "topics": [], "decisions": [], "action_items": []},
                {"group_name": "运维群", "core_summary": "监控", "about_me": [{"type": "待办", "summary": "审批工单"}], "topics": [], "decisions": [], "action_items": []},
            ],
        )
        self.assertEqual(len(combined["about_me"]), 2)
        self.assertTrue(any("研发群" in item["summary"] for item in combined["about_me"]))
        self.assertTrue(any("运维群" in item["summary"] for item in combined["about_me"]))

        # 5. _safe_html_link handles invalid IPv6 URL; summary_to_html renders atmosphere.note; Obsidian YAML tags sanitized.
        self.assertNotIn("<a ", _safe_html_link("https://[bad"))
        html_out = summary_to_html({
            "group_name": "研发群",
            "core_summary": "进展顺利",
            "atmosphere": {"mood": "高效协作", "score": 9, "note": "大家配合默契"},
        })
        self.assertIn("大家配合默契", html_out)
        obs = summary_to_obsidian_markdown({"group_name": "研发群", "template_name": "工作: [测试] #1", "core_summary": "ok"})
        tags_part = obs.split("tags:", 1)[1].split("---", 1)[0]
        self.assertNotIn("[测试]", tags_part)
        self.assertNotIn("#1", tags_part)

        # 6. anonymize_summary restricts 1-char CJK nickname so ordinary words ("大家") are not corrupted.
        anon = anonymize_summary({
            "group_name": "研发群",
            "core_summary": "大家一起开会，@大 确认了发布窗口",
            "active_members": [{"name": "大", "contribution": "跟进发布"}],
            "action_items": [{"task": "上线", "owner": "大、李四", "deadline": "今天"}],
        })
        self.assertIn("大家一起开会", anon["core_summary"])
        self.assertNotIn("成员A家", anon["core_summary"])
        self.assertIn("@成员A", anon["core_summary"])
        self.assertEqual(anon["action_items"][0]["owner"], "成员A、成员B")

    def test_v116_wave34_storage_integrity_non_corrupt_raises_and_truncated_quote_strip(self):
        import sqlite3
        from unittest.mock import patch
        from core.models import ChatMessage
        from core.stats_engine import extract_hot_words, extract_interactions
        from core.storage import StorageManager

        # 1. check_integrity raises on non-corruption OperationalError instead of returning False and wiping healthy DB.
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "healthy.db"
            sm = StorageManager(db_path=db_path)
            with patch.object(sm, "_get_connection", side_effect=sqlite3.OperationalError("unable to open database file")):
                with self.assertRaises(sqlite3.OperationalError):
                    sm.check_integrity()
            self.assertFalse(sm.recovered_from_corruption)

        # 2. Truncated trailing quote with unclosed inner '[' is stripped from hotwords and @mentions.
        msgs = [
            ChatMessage(datetime(2026, 9, 17, 10, i), "研发群", "张三", "收到发版 [引用 李四: 请看 [未闭合标题 @王五…]", sender_id="u1")
            for i in range(3)
        ]
        hw = {item["word"] for item in extract_hot_words(msgs, top_n=10)}
        self.assertNotIn("未闭合", hw)
        pairs = {(p["from"], p["to"]) for p in extract_interactions(msgs)}
        self.assertIn(("张三", "李四"), pairs)
        self.assertNotIn(("张三", "王五"), pairs)

    def test_v116_wave35_ask_priority_wrapped_json_alias_safety_echo_paste_and_excel_styles(self):
        import json
        import openpyxl
        from core.models import ChatMessage, GroupDailySummary, MemberDailyStat
        from core.reporter import ReportGenerator, STREAM_EXCEL_THRESHOLD
        from core.summarizer import (
            _collapse_consecutive_spam,
            _compress_noise_for_llm,
            _expand_speaker_aliases,
            _strip_url_tracking_for_llm,
            _try_parse_json,
            anonymize_summary,
            ask_group_messages,
            format_message_compact,
            parse_pasted_chat_text,
            summary_to_html,
            summary_to_markdown,
            summary_to_obsidian_markdown,
        )

        # 1. Multi-turn ask_group_messages prioritizes NEW question terms over long prior answer & redacts question PII.
        filler = [
            ChatMessage(datetime(2026, 9, 17, 9, i % 60), "研发群", "张三", f"常规讨论第{i}条：数据库迁移与索引压测方案评估记录内容", sender_id="u1")
            for i in range(60)
        ] + [
            ChatMessage(datetime(2026, 9, 17, 11, 5), "研发群", "李四", "关于星辰项目的预算审批结果：财务已批准 50 万云主机预算", sender_id="u2"),
        ]
        captured_prompts = []

        class _AskStub:
            profile = {"kind": "openai", "model": "gpt-4o"}

            def chat(self, _sys, user_prompt, **_kw):
                captured_prompts.append(user_prompt)
                return {
                    "content": '```json\n{"answer": "财务已批准 50 万预算", "found": true, "evidence": [{"sender": "李四", "time": "11:05", "quote": "批准 50 万"}], "truncated":',
                    "usage": {"prompt_tokens": 100, "completion_tokens": 40, "total_tokens": 140},
                }

        long_prev_answer = "第一轮详细回顾：" + ("数据库迁移压测分片方案步骤明细检查表" * 10)
        ans = ask_group_messages(
            _AskStub(), "研发群", datetime(2026, 9, 17, 9, 0), datetime(2026, 9, 17, 12, 0),
            filler, "星辰项目预算谁批准的？联系13812345678",
            token_budget=1600, redact_pii=True,
            history=[{"question": "数据库迁移怎么做的？", "answer": long_prev_answer}],
        )
        self.assertIn("星辰项目", captured_prompts[0])
        self.assertNotIn("13812345678", captured_prompts[0])
        self.assertIn("50 万", ans["answer"])
        self.assertEqual(len(ans["evidence"]), 1)

        # 2. _try_parse_json unwraps {"summary": {...}} envelope and rejects non-summary {"error": "..."} dicts.
        unwrapped, ok1 = _try_parse_json(json.dumps({"summary": {"core_summary": "包裹测试", "topics": []}}, ensure_ascii=False))
        self.assertTrue(ok1)
        self.assertEqual(unwrapped["core_summary"], "包裹测试")
        _err_d, ok2 = _try_parse_json(json.dumps({"error": "rate limit"}))
        self.assertFalse(ok2)

        # 3. _expand_speaker_aliases never corrupts hardware "(M1)" in prose while expanding 〔M1〕 & identity fields.
        exp = _expand_speaker_aliases(
            {
                "core_summary": "〔M1〕使用 MacBook Pro (M1) 和 (M2) 芯片测试",
                "action_items": [{"owner": "(M1)", "task": "在 (M1) 机器压测"}],
            },
            {"〔M1〕": "产品经理张三", "〔M2〕": "后端李四"},
        )
        self.assertIn("产品经理张三使用 MacBook Pro (M1) 和 (M2) 芯片测试", exp["core_summary"])
        self.assertEqual(exp["action_items"][0]["owner"], "产品经理张三")
        self.assertIn("(M1) 机器", exp["action_items"][0]["task"])

        # 4. Lossless token compression: echo chain folding, URL+Base64 blob folding, signed S3/OSS URL strip, sender PII.
        echo_msgs = [
            ChatMessage(datetime(2026, 9, 17, 10, 0, i), "研发群", f"群友{i}", "老板大气，感谢老板红包！", sender_id=f"u{i}")
            for i in range(5)
        ]
        echo_res = _collapse_consecutive_spam(echo_msgs)
        self.assertEqual(len(echo_res), 1)
        self.assertIn("×5", echo_res[0][0].content)

        url_plus_blob = "curl https://api.example.com/v1 -H 'Auth: " + ("AbCd1234EfGh5678" * 8) + "'"
        folded_blob = _compress_noise_for_llm(url_plus_blob)
        self.assertIn("https://api.example.com/v1", folded_blob)
        self.assertIn("[长编码串已略", folded_blob)

        signed_s3 = "看图 HTTPS://cdn.example.com/a.png?X-Amz-Signature=abcdef123456&Expires=999999&id=42"
        stripped_s3 = _strip_url_tracking_for_llm(signed_s3)
        self.assertNotIn("X-Amz-Signature", stripped_s3)
        self.assertIn("id=42", stripped_s3)

        nick_pii_msg = ChatMessage(datetime(2026, 9, 17, 10, 0), "研发群", "销售-13812345678", "发方案", sender_id="u1")
        self.assertNotIn("13812345678", format_message_compact(nick_pii_msg, redact_pii=True))

        # 5. parse_pasted_chat_text keeps multi-line content on same speaker and ignores "注意：" prose labels.
        pasted = "[14:23] 张三: 会议纪要：\n1. 明天上线\n注意：周四晚间停服维护\n\n李四 12-30 14:25\n收到确认"
        parsed_msgs = parse_pasted_chat_text(pasted)
        self.assertEqual(len(parsed_msgs), 2)
        self.assertEqual(parsed_msgs[0].sender_nickname, "张三")
        self.assertIn("注意：周四晚间停服维护", parsed_msgs[0].content)
        self.assertEqual(parsed_msgs[1].sender_nickname, "李四")

        # 6. anonymize_summary splits '+' owners & 【group】 prefixed links_files senders; float score safe in HTML/Obsidian.
        anon2 = anonymize_summary({
            "group_name": "联合总览",
            "core_summary": "张三和李四负责上线",
            "action_items": [{"task": "发布", "owner": "张三+李四", "deadline": "周五"}],
            "links_files": [{"type": "链接", "value": "https://a.com", "sender": "【研发群】张三", "time": "10:00"}],
        })
        self.assertNotIn("张三", anon2["core_summary"])
        self.assertNotIn("李四", anon2["core_summary"])

        float_score_summary = {
            "group_name": "研发群", "core_summary": "正常",
            "atmosphere": {"mood": "高效", "score": "7.5", "note": "第一行\n第二行"},
            "action_items": [{"task": "任务一\n补充说明", "owner": "张三", "deadline": "今天"}],
        }
        self.assertIn("(8/10)", summary_to_html(float_score_summary))
        self.assertIn("activity_score: 8", summary_to_obsidian_markdown(float_score_summary))
        md_out = summary_to_markdown(float_score_summary)
        self.assertIn("- 任务一 补充说明（负责人：张三", md_out)

        # 7. OOXML streamed Excel (>800 rows) preserves Sheet 3 wrap_text cell style!
        n_rows = STREAM_EXCEL_THRESHOLD + 5
        xl_msgs = [
            ChatMessage(datetime(2026, 9, 17, 9, i // 60, i % 60), "研发群", "张三", f"第一行\n第二行 #{i}", sender_id="u1")
            for i in range(n_rows)
        ]
        xl_sum = GroupDailySummary(
            group_name="研发群", date_str="2026-09-17", total_messages=n_rows, total_members_spoke=1,
            total_words=n_rows * 6, peak_hour=9, peak_hour_count=n_rows,
            member_stats=[MemberDailyStat("张三", "u1", n_rows, n_rows * 6, 1.0, "09:00:00", "09:15:00", 1)],
        )
        with tempfile.TemporaryDirectory() as tmp:
            xp = ReportGenerator(output_dir=Path(tmp)).export_to_excel(xl_sum, messages=xl_msgs)
            wb = openpyxl.load_workbook(xp)
            ws3 = wb.worksheets[2]
            self.assertTrue(ws3["E2"].alignment.wrap_text)
            self.assertEqual(ws3["A2"].alignment.horizontal, "center")
            wb.close()

    def test_prompt_quality_rules_consensus_reversal_resolved_questions_and_concise_invariants(self):
        import json
        from core.summarizer import (
            _ASK_SYSTEM_PROMPT_WITH_SCHEMA,
            _COMBINE_SYSTEM_PROMPT,
            SUMMARY_TEMPLATES,
            build_system_prompt,
            summarize_messages,
        )

        # 1. Standard system prompt enforces latest-consensus, concrete facts, 〔M1〕 aliases & omits about_me when disabled.
        gen_sys = build_system_prompt("general", include_schema=True, include_about_me=False)
        for token in ("以最新共识为准", "直给结论", "〔M1〕", "安全边界", "固定JSON结构"):
            self.assertIn(token, gen_sys)
        self.assertNotIn('"about_me"', gen_sys)

        # 2. Concise system prompt keeps quality rules without contradicting minimal schema.
        concise_sys = build_system_prompt("concise", include_schema=True, include_about_me=False)
        self.assertIn("极简省流", concise_sys)
        self.assertIn("安全边界", concise_sys)
        self.assertIn("以最新共识为准", concise_sys)
        self.assertNotIn("不超过40字的原文依据", concise_sys)
        self.assertNotIn('"highlights"', concise_sys)
        self.assertNotIn('"atmosphere"', concise_sys)

        # 3. All 7 built-in templates have rich, non-empty scenario instructions.
        self.assertEqual(set(SUMMARY_TEMPLATES.keys()), {"general", "work", "tech", "info", "study", "casual", "concise"})
        for tpl in SUMMARY_TEMPLATES.values():
            self.assertGreaterEqual(len(tpl["instruction"]), 30)

        # 4. Multi-chunk map & reduce prompts carry overlap-context & resolved-open-questions merge rules.
        seen_prompts = []

        class CaptureMultiClient:
            profile = {"kind": "deepseek", "model": "deepseek-chat"}

            def chat(self, _sys, user, **_kw):
                seen_prompts.append(user)
                return {
                    "content": json.dumps({
                        "core_summary": "完成发布方案讨论。",
                        "topics": [{"title": "发布方案", "summary": "确认 20:00 发版", "evidence": []}],
                    }, ensure_ascii=False),
                    "usage": {"total_tokens": 40},
                }

        big_msgs = [
            ChatMessage(datetime(2026, 9, 17, 10, i % 60), "研发群", f"成员{i}", f"第 {i} 轮讨论排期细节与测试验证 " * 30, sender_id=f"u{i}")
            for i in range(1, 10)
        ]
        summarize_messages(
            CaptureMultiClient(), "研发群", datetime(2026, 9, 17, 9, 0), datetime(2026, 9, 17, 12, 0),
            big_msgs, chunk_token_limit=1000, max_workers=1,
        )
        map_prompts = [p for p in seen_prompts if "这是第 " in p]
        merge_prompts = [p for p in seen_prompts if "分段总结" in p]
        self.assertGreaterEqual(len(map_prompts), 2)
        self.assertGreaterEqual(len(merge_prompts), 1)
        self.assertIn("[前段衔接上下文]", map_prompts[0])
        self.assertIn("移出 open_questions", merge_prompts[0])

        # 5. Ask & combine prompts include direct-answer-first and cross-group aggregation rules.
        self.assertIn("先给结论", _ASK_SYSTEM_PROMPT_WITH_SCHEMA)
        self.assertIn("跨群关联聚合", _COMBINE_SYSTEM_PROMPT)

    def test_v117_wave39_stats_mixed_case_url_unclosed_quote_and_storage_transient_stats(self):
        import sqlite3
        from unittest.mock import patch
        from core.stats_engine import extract_hot_words, extract_interactions
        from core.storage import StorageManager

        # 1. Mixed-case Https:// URLs and unclosed truncated "[引用 ..." blocks are stripped from hot words & interactions.
        msgs = [
            ChatMessage(datetime(2026, 9, 17, 10, 0), "研发群", "张三", "部署方案 Https://example.com/PathToken/abc [引用 李四: 干扰词干扰词", sender_id="u1"),
            ChatMessage(datetime(2026, 9, 17, 10, 1), "研发群", "李四", "部署方案 Http://example.com/PathToken/def [引用 张三: 干扰词干扰词", sender_id="u2"),
        ]
        words = [w["word"] for w in extract_hot_words(msgs, top_n=10)]
        self.assertIn("部署方案", words)
        self.assertFalse(any("PathToken" in w or "干扰" in w for w in words))
        self.assertEqual(extract_interactions(msgs), [
            {"from": "张三", "to": "李四", "count": 1, "replies": 1},
            {"from": "李四", "to": "张三", "count": 1, "replies": 1},
        ])

        # 2. get_storage_stats keeps integrity_ok=True on transient non-corruption I/O error.
        with tempfile.TemporaryDirectory() as tmp:
            sm = StorageManager(Path(tmp) / "stats.db")
            with patch.object(sm, "_read_snapshot", side_effect=sqlite3.OperationalError("disk I/O error")):
                st = sm.get_storage_stats()
            self.assertTrue(st["integrity_ok"])

        # 3. Atomic OOXML Excel export never deletes an existing target file if streaming fails mid-write.
        import io
        from core.reporter import ReportGenerator

        with tempfile.TemporaryDirectory() as tmp:
            existing = Path(tmp) / "existing.xlsx"
            existing.write_bytes(b"KEEP_EXISTING_REPORT")
            rg = ReportGenerator(output_dir=Path(tmp))
            with self.assertRaises(Exception):
                rg._write_ooxml_streamed_sheet3(
                    io.BytesIO(b"not-a-zip"),
                    [],
                    existing,
                    auto_named=False,
                )
            self.assertEqual(existing.read_bytes(), b"KEEP_EXISTING_REPORT")
            leftovers = list(Path(tmp).glob("*.tmp"))
            self.assertEqual(leftovers, [])

    def test_v118_wave44_balanced_url_mixed_case_quote_mention_dedup_and_paste(self):
        from core.summarizer import (
            _clean_extracted_url,
            _dedup_merged_summary,
            _extract_deterministic_links_files,
            _extract_direct_self_mentions,
            _sanitize_summary_output,
            extract_shared_resources,
            parse_pasted_chat_text,
        )

        # 1. Balanced-paren URLs stay intact while unmatched trailing prose ')' is trimmed; mixed-case Https:// is harvested.
        self.assertEqual(
            _clean_extracted_url("https://en.wikipedia.org/wiki/Python_(programming_language))。"),
            "https://en.wikipedia.org/wiki/Python_(programming_language)",
        )
        msgs = [
            ChatMessage(
                datetime(2026, 9, 17, 10, 0),
                "技术群",
                "张三",
                "参考 (Https://en.wikipedia.org/wiki/Python_(programming_language)) 文档",
                sender_id="u1",
            ),
        ]
        lf = _extract_deterministic_links_files(msgs)
        self.assertEqual(len(lf), 1)
        self.assertEqual(lf[0]["value"], "Https://en.wikipedia.org/wiki/Python_(programming_language)")
        res_hub = extract_shared_resources(msgs)
        self.assertEqual(res_hub["counts"]["link"], 1)
        self.assertEqual(res_hub["resources"][0]["value"], "Https://en.wikipedia.org/wiki/Python_(programming_language)")

        # 2. @self inside someone else's quoted block is NOT falsely flagged as a fresh @提及,
        #    while quoting self still triggers 回复我 and fresh @self triggers @提及.
        mention_msgs = [
            ChatMessage(datetime(2026, 9, 17, 10, 1), "技术群", "李四", "[引用 张三: 之前 @小明 提到的配置] 我看过了", sender_id="u2"),
            ChatMessage(datetime(2026, 9, 17, 10, 2), "技术群", "王五", "[引用 小明: 明早发版] 收到", sender_id="u3"),
            ChatMessage(datetime(2026, 9, 17, 10, 3), "技术群", "赵六", "@小明 请确认上线窗口", sender_id="u4"),
        ]
        hits = _extract_direct_self_mentions(mention_msgs, ["小明"])
        self.assertEqual([(h["type"], h["evidence"][0]["sender"]) for h in hits], [
            ("回复我", "王五"),
            ("@提及", "赵六"),
        ])

        # 3. _dedup_merged_summary upgrades near-duplicate decisions to richer wording and prevents redundant topic bloat;
        #    _sanitize_summary_output cleans placeholder links_files & hallucinated senders.
        merged = _dedup_merged_summary({
            "topics": [
                {"title": "发版排期", "summary": "确定周五晚八点上线", "evidence": []},
                {"title": "发版排期讨论", "summary": "确定周五晚八点上线并灰度放量", "evidence": []},
            ],
            "decisions": [
                {"text": "确定周五晚八点发版上线", "evidence": []},
                {"text": "确定周五晚八点发版上线，由运维先灰度 10% 观察半小时", "evidence": []},
            ],
        })
        self.assertEqual(len(merged["topics"]), 1)
        self.assertEqual(merged["topics"][0]["summary"], "确定周五晚八点上线并灰度放量")
        self.assertEqual(len(merged["decisions"]), 1)
        self.assertIn("灰度 10%", merged["decisions"][0]["text"])

        sanitized = _sanitize_summary_output(
            {
                "links_files": [
                    {"type": "链接", "value": "暂无", "sender": "张三"},
                    {"type": "链接", "value": "https://example.com/a", "sender": "群友A"},
                ],
            },
            known_senders=["张三"],
        )
        self.assertEqual(len(sanitized["links_files"]), 1)
        self.assertEqual(sanitized["links_files"][0]["sender"], "未明确")

        # 4. parse_pasted_chat_text preserves mixed-case Https:// lines cleanly as message body.
        parsed = parse_pasted_chat_text("张三 10:00\nHttps://example.com/report 10:05")
        self.assertEqual(len(parsed), 1)
        self.assertIn("Https://example.com/report", parsed[0].content)

    def test_v29_wave48_storage_nullif_first_time_reporter_atomic_save_and_settings_control_chars(self):
        from unittest.mock import patch
        from core.models import GroupDailySummary, MemberDailyStat
        from core.reporter import ReportGenerator
        from core.secure_settings import SettingsStore
        from core.storage import StorageManager

        # 1. get_period_summary ignores empty first_time/last_time strings via NULLIF.
        with tempfile.TemporaryDirectory() as tmp:
            sm = StorageManager(Path(tmp) / "stats.db")
            s1 = GroupDailySummary(
                group_name="研发群", date_str="2026-09-16", total_messages=2, total_members_spoke=1,
                total_words=10, peak_hour=9, peak_hour_count=2,
                member_stats=[MemberDailyStat(
                    nickname="张三", member_key="u1", message_count=2, total_words=10,
                    ratio=1.0, first_msg_time="", last_msg_time="", rank=1,
                )],
                hourly_distribution={h: (2 if h == 9 else 0) for h in range(24)},
            )
            s2 = GroupDailySummary(
                group_name="研发群", date_str="2026-09-17", total_messages=3, total_members_spoke=1,
                total_words=20, peak_hour=10, peak_hour_count=3,
                member_stats=[MemberDailyStat(
                    nickname="张三", member_key="u1", message_count=3, total_words=20,
                    ratio=1.0, first_msg_time="09:15:00", last_msg_time="18:30:00", rank=1,
                )],
                hourly_distribution={h: (3 if h == 10 else 0) for h in range(24)},
            )
            sm.replace_daily_summary("g1@chatroom", s1)
            sm.replace_daily_summary("g1@chatroom", s2)
            period, days_cov = sm.get_period_summary("g1@chatroom", days=7)
            self.assertEqual(days_cov, 2)
            self.assertEqual(period.member_stats[0].first_msg_time, "09:15:00")
            self.assertEqual(period.member_stats[0].last_msg_time, "18:30:00")

        # 2. ReportGenerator._save_workbook writes atomically via .tmp and never corrupts existing workbook on failure.
        with tempfile.TemporaryDirectory() as tmp:
            existing = Path(tmp) / "keep.xlsx"
            existing.write_bytes(b"KEEP_EXISTING")

            class _BoomWB:
                def save(self, dst):
                    Path(dst).write_bytes(b"PARTIAL")
                    raise OSError("disk full")

            rg = ReportGenerator(output_dir=Path(tmp))
            with self.assertRaises(OSError):
                rg._save_workbook(_BoomWB(), existing, auto_named=False)
            self.assertEqual(existing.read_bytes(), b"KEEP_EXISTING")
            self.assertEqual(list(Path(tmp).glob("*.tmp")), [])

        # 3. SettingsStore rejects CR/LF control characters in model, proxy credentials & webhook secret.
        with tempfile.TemporaryDirectory() as tmp:
            store = SettingsStore(Path(tmp) / "settings.json", Path(tmp) / "secrets.bin")
            with self.assertRaises(ValueError):
                store.upsert_provider({"kind": "deepseek", "model": "deepseek-chat\r\nX-Inject: 1"})
            with self.assertRaises(ValueError):
                store.set_proxy("http://127.0.0.1:7890", username="user\r\n", password="pw")
            with self.assertRaises(ValueError):
                store.set_proxy("http://127.0.0.1:7890", username="user", password="pw\n")
            with self.assertRaises(ValueError):
                store.set_webhook(kind="dingtalk", url="https://oapi.dingtalk.com/robot/send?access_token=abc", secret="SEC\r\n")
            with patch.object(store, "_save_settings", side_effect=OSError("readonly")):
                store._settings["providers"] = [{"id": "p1", "kind": "deepseek", "name": "DS"}]
                with self.assertRaises(OSError):
                    store.delete_provider("p1")
                self.assertEqual(len(store._settings["providers"]), 1)

    def test_v30_wave52_parallel_combine_crash_fix_pii_alias_redaction_and_ask_envelope_salvage(self):
        import json
        from core.summarizer import (
            _build_speaker_alias_map,
            _salvage_truncated_json,
            ask_group_messages,
            chunk_messages,
            combine_group_summaries,
        )

        # 1. Multi-batch parallel combine_group_summaries no longer crashes on _run_parallel_indexed arg order/kwarg.
        big_summaries = [
            {
                "group_name": f"项目群{i}",
                "start": "2026-09-17 09:00:00",
                "end": "2026-09-17 18:00:00",
                "message_count": 100,
                "core_summary": f"群{i}核心进展：" + ("确定本周五灰度发布并观察核心指标 " * 40),
                "topics": [{"title": f"议题{i}", "summary": "详细推进细节 " * 30, "evidence": []}],
                "decisions": [],
                "action_items": [],
                "open_questions": [],
                "active_members": [{"name": f"成员{i}", "contribution": "主导推进"}],
            }
            for i in range(1, 7)
        ]

        class _ParallelCombineClient:
            profile = {"kind": "custom", "model": "m1", "merge_token_limit": 1500, "max_concurrency": 3}

            def chat(self, _sys, _usr, **_kw):
                return {
                    "content": json.dumps({
                        "core_summary": "跨群联合总览已生成",
                        "topics": [{"title": "联合发版", "summary": "按计划推进", "evidence": []}],
                    }, ensure_ascii=False),
                    "usage": {"total_tokens": 30},
                }

        combined = combine_group_summaries(_ParallelCombineClient(), big_summaries)
        self.assertTrue(combined["is_combined"])
        self.assertEqual(combined["message_count"], 600)
        self.assertEqual(combined["core_summary"], "跨群联合总览已生成")

        # 2. chunk_messages with redact_pii=True never leaks raw phone numbers from dropped aliases or overlap context.
        pii_nick = "运营张三 13812345678"
        pii_msgs = [
            ChatMessage(datetime(2026, 9, 17, 10, i), "业务群", pii_nick, f"第 {i} 条业务同步内容 " * 18, sender_id="u1")
            for i in range(1, 7)
        ]
        fwd, _rev = _build_speaker_alias_map(pii_msgs)
        chunks = chunk_messages(pii_msgs, limit=850, redact_pii=True, speaker_aliases=fwd)
        self.assertGreaterEqual(len(chunks), 2)
        for ch in chunks:
            self.assertNotIn("13812345678", ch)

        # 3. ask_group_messages unwraps {"result": {"answer": ...}} and stops truncated evidence scan at ']'.
        class _WrappedAskClient:
            profile = {"kind": "deepseek", "model": "deepseek-chat"}

            def chat(self, _sys, _usr, **_kw):
                return {
                    "content": json.dumps({"result": {"answer": "周五晚八点上线", "found": True, "evidence": []}}, ensure_ascii=False),
                    "usage": {"total_tokens": 12},
                }

        sample = [ChatMessage(datetime(2026, 9, 17, 10, 0), "研发群", "张三", "周五晚八点上线", sender_id="u1")]
        ans1 = ask_group_messages(_WrappedAskClient(), "研发群", datetime(2026, 9, 17, 9, 0), datetime(2026, 9, 17, 11, 0), sample, "几点上线？")
        self.assertEqual(ans1["answer"], "周五晚八点上线")

        class _TruncatedEmptyEvClient:
            profile = {"kind": "deepseek", "model": "deepseek-chat"}

            def chat(self, _sys, _usr, **_kw):
                # Empty evidence array followed by an unrelated trailing JSON object before truncation.
                return {
                    "content": '{"answer":"暂无定论","found":false,"evidence":[],"meta":{"quote":"不应被当成依据"}',
                    "usage": {"total_tokens": 12},
                }

        ans2 = ask_group_messages(_TruncatedEmptyEvClient(), "研发群", datetime(2026, 9, 17, 9, 0), datetime(2026, 9, 17, 11, 0), sample, "定了吗？")
        self.assertEqual(ans2["answer"], "暂无定论")
        self.assertEqual(ans2["evidence"], [])

        # 4. _salvage_truncated_json handles raw literal newline inside truncated core_summary cleanly.
        salv = _salvage_truncated_json('{"core_summary":"第一行\n第二行","topics":[{"title":"A","summary":"B"')
        self.assertEqual(salv["core_summary"], "第一行\n第二行")


if __name__ == "__main__":
    unittest.main()
