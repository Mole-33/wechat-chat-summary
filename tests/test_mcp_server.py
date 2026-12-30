"""Tests for built-in local read-only MCP (Model Context Protocol) JSON-RPC 2.0 server."""

from __future__ import annotations

import json
import threading
import unittest
from datetime import datetime
from types import SimpleNamespace

from core.mcp_server import MCP_PROMPTS, MCP_TOOLS, handle_mcp_payload, handle_mcp_request
from core.models import ChatMessage
from core.stats_engine import StatsEngine


class TestMCPServer(unittest.TestCase):
    def _make_manager(self):
        mgr = SimpleNamespace()
        mgr._lock = threading.RLock()
        mgr._db_lock = threading.RLock()
        mgr.groups = {
            "g1@chatroom": {"id": "g1@chatroom", "name": "研发群", "member_count": 12, "is_private": False},
            "wxid_alice": {"id": "wxid_alice", "name": "Alice", "member_count": 2, "is_private": True},
        }
        mgr.settings = SimpleNamespace(
            get=lambda k, d=None: {
                "selected_groups": [{"id": "g1@chatroom", "name": "研发群"}],
                "active_provider_id": "p1",
                "summary_template": "general",
            }.get(k, d)
        )
        mgr.engine = StatsEngine(filter_system_messages=True)
        mgr.reader = SimpleNamespace(
            connected=True,
            read_range=lambda gid, gname, _s, _e: [
                ChatMessage(
                    datetime(2026, 9, 17, 10, 0), gname, "张三",
                    "联系手机 13812345678 确认 v1.8 发布", sender_id="u1",
                ),
                ChatMessage(
                    datetime(2026, 9, 17, 10, 5), gname, "系统",
                    '"张三"撤回了一条消息', sender_id="sys",
                ),
            ],
        )
        mgr._group = lambda gid: mgr.groups[gid]
        mgr._self_names_for_group = lambda _gid: ["我"]
        mgr.search_messages = lambda gids, s, e, kw, limit=50: {
            "success": True,
            "keyword": kw,
            "total_matched": 1,
            "truncated": False,
            "results": [{"group": "研发群", "sender": "张三", "content": "13812345678 确认发布"}],
        }
        mgr.refresh_stats = lambda gid, day: {"group_name": "研发群", "date": day, "total_messages": 1}
        mgr.period_stats = lambda gid, days=7: {"group_name": "研发群", "days_covered": 2, "total_messages": 9, "days": days}
        mgr.storage = SimpleNamespace(
            search_topic_history=lambda q="", group_id="", limit=30: [
                {"group_id": "g1@chatroom", "group_name": "研发群", "date": "2026-09-17", "term": q or "发版", "hit_count": 7}
            ]
        )
        return mgr

    def test_initialize_ping_and_tools_list(self):
        mgr = self._make_manager()
        init_res = handle_mcp_request(mgr, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(init_res["id"], 1)
        self.assertEqual(init_res["result"]["serverInfo"]["name"], "wechat-ai-summary")
        self.assertIn("tools", init_res["result"]["capabilities"])

        notif = handle_mcp_request(mgr, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertIsNone(notif)

        ping_res = handle_mcp_request(mgr, {"jsonrpc": "2.0", "id": 2, "method": "ping"})
        self.assertEqual(ping_res["result"], {})

        tools_res = handle_mcp_request(mgr, {"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        tool_names = [t["name"] for t in tools_res["result"]["tools"]]
        self.assertEqual(len(tool_names), len(MCP_TOOLS))
        self.assertIn("list_chats", tool_names)
        self.assertIn("get_recent_messages", tool_names)
        self.assertIn("get_period_stats", tool_names)
        self.assertIn("extract_resources", tool_names)
        self.assertIn("search_topic_history", tool_names)
        self.assertIn("summarize_group", tool_names)

        # prompts capability & prompts/list + prompts/get + JSON-RPC batch
        self.assertIn("prompts", init_res["result"]["capabilities"])
        prompts_res = handle_mcp_request(mgr, {"jsonrpc": "2.0", "id": 4, "method": "prompts/list"})
        self.assertEqual(len(prompts_res["result"]["prompts"]), len(MCP_PROMPTS))
        p_get = handle_mcp_request(mgr, {
            "jsonrpc": "2.0", "id": 5, "method": "prompts/get",
            "params": {"name": "daily_briefing", "arguments": {"focus": "发版"}},
        })
        self.assertIn("发版", p_get["result"]["messages"][0]["content"]["text"])

        batch = handle_mcp_payload(mgr, [
            {"jsonrpc": "2.0", "id": 20, "method": "ping"},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 21, "method": "prompts/list"},
        ])
        self.assertEqual(len(batch), 2)
        self.assertEqual([item["id"] for item in batch], [20, 21])

    def test_tools_call_list_chats_recent_messages_pii_redaction_and_search(self):
        mgr = self._make_manager()

        # list_chats
        r1 = handle_mcp_request(mgr, {
            "jsonrpc": "2.0", "id": 10, "method": "tools/call",
            "params": {"name": "list_chats", "arguments": {"query": "研发"}},
        })
        payload1 = json.loads(r1["result"]["content"][0]["text"])
        self.assertEqual(payload1["count"], 1)
        self.assertEqual(payload1["chats"][0]["id"], "g1@chatroom")

        # get_recent_messages with redact_pii=True masks phone number and filters system notice
        r2 = handle_mcp_request(
            mgr,
            {
                "jsonrpc": "2.0", "id": 11, "method": "tools/call",
                "params": {"name": "get_recent_messages", "arguments": {"group_id": "g1@chatroom"}},
            },
            redact_pii=True,
        )
        payload2 = json.loads(r2["result"]["content"][0]["text"])
        self.assertEqual(payload2["returned"], 1)
        self.assertIn("138****5678", payload2["messages"][0]["content"])
        self.assertNotIn("13812345678", payload2["messages"][0]["content"])

        # search_messages also redacts PII
        r3 = handle_mcp_request(
            mgr,
            {
                "jsonrpc": "2.0", "id": 12, "method": "tools/call",
                "params": {"name": "search_messages", "arguments": {"keyword": "发布"}},
            },
            redact_pii=True,
        )
        payload3 = json.loads(r3["result"]["content"][0]["text"])
        self.assertNotIn("13812345678", payload3["results"][0]["content"])
        self.assertIn("138****5678", payload3["results"][0]["content"])

        # get_period_stats returns multi-day cumulative stats
        r_p = handle_mcp_request(mgr, {
            "jsonrpc": "2.0", "id": 125, "method": "tools/call",
            "params": {"name": "get_period_stats", "arguments": {"group_id": "g1@chatroom", "days": 7}},
        })
        payload_p = json.loads(r_p["result"]["content"][0]["text"])
        self.assertEqual(payload_p["days_covered"], 2)
        self.assertEqual(payload_p["total_messages"], 9)

        # extract_resources tool works cleanly via fallback reader path
        r_res = handle_mcp_request(mgr, {
            "jsonrpc": "2.0", "id": 126, "method": "tools/call",
            "params": {"name": "extract_resources", "arguments": {"group_ids": ["g1@chatroom"], "resource_type": "all"}},
        })
        payload_res = json.loads(r_res["result"]["content"][0]["text"])
        self.assertIn("resources", payload_res)
        self.assertIn("counts", payload_res)

        # search_topic_history tool queries offline SQLite topic index
        r_top = handle_mcp_request(mgr, {
            "jsonrpc": "2.0", "id": 127, "method": "tools/call",
            "params": {"name": "search_topic_history", "arguments": {"query": "发版"}},
        })
        payload_top = json.loads(r_top["result"]["content"][0]["text"])
        self.assertEqual(payload_top["count"], 1)
        self.assertEqual(payload_top["topics"][0]["term"], "发版")

        # Unknown tool returns structured isError tool result
        r4 = handle_mcp_request(mgr, {
            "jsonrpc": "2.0", "id": 13, "method": "tools/call",
            "params": {"name": "nonexistent_tool", "arguments": {}},
        })
        self.assertTrue(r4["result"].get("isError"))

    def test_v110_mcp_error_redaction_invalid_args_and_inverted_time_range(self):
        mgr = self._make_manager()

        # 1. Non-numeric limit gracefully clamps to default instead of crashing.
        r_lim = handle_mcp_request(mgr, {
            "jsonrpc": "2.0", "id": 201, "method": "tools/call",
            "params": {"name": "get_recent_messages", "arguments": {"group_id": "g1@chatroom", "limit": "invalid"}},
        })
        self.assertFalse(r_lim["result"].get("isError"))

        # 2. Inverted time range returns clear Chinese validation error.
        r_inv = handle_mcp_request(mgr, {
            "jsonrpc": "2.0", "id": 202, "method": "tools/call",
            "params": {
                "name": "get_recent_messages",
                "arguments": {
                    "group_id": "g1@chatroom",
                    "start": "2026-09-18T12:00:00",
                    "end": "2026-09-17T12:00:00",
                },
            },
        })
        self.assertTrue(r_inv["result"].get("isError"))
        self.assertIn("结束时间必须晚于开始时间", r_inv["result"]["content"][0]["text"])

        # 3. Tool exceptions scrub secrets and local Windows user paths before returning to MCP clients.
        def leaky_read(*_a, **_kw):
            raise RuntimeError(r"读取 C:\Users\Bob\secret.db 失败 key=sk-proj-1234567890abcdef http://u:pass123@127.0.0.1:7890")

        mgr.reader.read_range = leaky_read
        r_err = handle_mcp_request(mgr, {
            "jsonrpc": "2.0", "id": 203, "method": "tools/call",
            "params": {"name": "get_recent_messages", "arguments": {"group_id": "g1@chatroom"}},
        })
        err_txt = r_err["result"]["content"][0]["text"]
        self.assertTrue(r_err["result"].get("isError"))
        self.assertNotIn("Bob", err_txt)
        self.assertNotIn("sk-proj-1234567890abcdef", err_txt)
        self.assertNotIn("pass123", err_txt)
        self.assertIn("%USERPROFILE%", err_txt)

    def test_v112_mcp_summarize_group_shares_zero_token_dedup_cache(self):
        mgr = self._make_manager()
        mgr._summary_dedup_cache = {}
        mgr._summary_job_lock = threading.RLock()
        calls = {"n": 0}

        class FakeClient:
            profile = {"model": "deepseek-chat"}

            def chat(self, system_prompt, user_prompt, **_kwargs):
                calls["n"] += 1
                return {
                    "content": json.dumps({
                        "core_summary": "完成发布确认",
                        "topics": [],
                        "decisions": ["确认发布"],
                        "action_items": [],
                        "highlights": [],
                        "links_files": [],
                    }, ensure_ascii=False),
                    "usage": {"total_tokens": 120, "prompt_tokens": 90, "completion_tokens": 30},
                }

        mgr._client = lambda _pid, require_model=True: FakeClient()
        req = {
            "jsonrpc": "2.0", "id": 301, "method": "tools/call",
            "params": {
                "name": "summarize_group",
                "arguments": {
                    "group_id": "g1@chatroom",
                    "start": "2026-09-17T09:00:00",
                    "end": "2026-09-17T18:00:00",
                },
            },
        }
        r1 = handle_mcp_request(mgr, req)
        self.assertFalse(r1["result"].get("isError"))
        self.assertEqual(calls["n"], 1)
        self.assertEqual(len(mgr._summary_dedup_cache), 1)

        # Second identical call hits shared 0-Token session dedup cache (0 additional LLM calls).
        r2 = handle_mcp_request(mgr, {**req, "id": 302})
        self.assertFalse(r2["result"].get("isError"))
        self.assertEqual(calls["n"], 1)
        self.assertIn("完成发布确认", r2["result"]["content"][0]["text"])

    def test_v113_mcp_date_only_end_notifications_and_days_clamping(self):
        mgr = self._make_manager()
        # 1. Any JSON-RPC 2.0 notification without id returns None (no -32601 error).
        self.assertIsNone(handle_mcp_request(mgr, {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {}}))

        # 2. Date-only start/end ("2026-09-17" to "2026-09-17") expands end to 23:59:59 instead of failing.
        r_day = handle_mcp_request(mgr, {
            "jsonrpc": "2.0", "id": 310, "method": "tools/call",
            "params": {
                "name": "get_recent_messages",
                "arguments": {"group_id": "g1@chatroom", "start": "2026-09-17", "end": "2026-09-17"},
            },
        })
        self.assertFalse(r_day["result"].get("isError"))

        # 3. get_period_stats clamps out-of-range days into [2, 90].
        r_clamp = handle_mcp_request(mgr, {
            "jsonrpc": "2.0", "id": 311, "method": "tools/call",
            "params": {"name": "get_period_stats", "arguments": {"group_id": "g1@chatroom", "days": 999}},
        })
        payload_c = json.loads(r_clamp["result"]["content"][0]["text"])
        self.assertEqual(payload_c["days"], 90)

    def test_v114_mcp_annotations_version_negotiation_batch_limit_and_rwlock(self):
        from core.mcp_server import handle_mcp_payload

        mgr = self._make_manager()
        # 1. All 9 tools declare MCP 2025-03-26 readOnlyHint/destructiveHint/openWorldHint annotations.
        r_tools = handle_mcp_request(mgr, {"jsonrpc": "2.0", "id": 401, "method": "tools/list"})
        tools = r_tools["result"]["tools"]
        self.assertEqual(len(tools), 9)
        for tool in tools:
            ann = tool.get("annotations") or {}
            self.assertTrue(ann.get("readOnlyHint"), tool["name"])
            self.assertFalse(ann.get("destructiveHint"), tool["name"])
            expected_open = tool["name"] in {"ask_group", "summarize_group"}
            self.assertEqual(ann.get("openWorldHint"), expected_open, tool["name"])

        # 2. initialize negotiates supported client protocolVersion (e.g. 2024-11-05).
        r_init = handle_mcp_request(mgr, {
            "jsonrpc": "2.0", "id": 402, "method": "initialize",
            "params": {"protocolVersion": "2024-11-05"},
        })
        self.assertEqual(r_init["result"]["protocolVersion"], "2024-11-05")

        # 3. Any JSON-RPC notification without id returns None; batch > 32 returns -32600 error.
        self.assertIsNone(handle_mcp_request(mgr, {"jsonrpc": "2.0", "method": "custom/ping"}))
        oversized = [{"jsonrpc": "2.0", "id": i, "method": "ping"} for i in range(33)]
        r_batch = handle_mcp_payload(mgr, oversized)
        self.assertEqual(r_batch["error"]["code"], -32600)

    def test_v115_wave31_bool_args_short_dates_datetime_str_and_cjk_secret_scrub(self):
        from core.mcp_server import _parse_bool_arg, _parse_iso_or_default, _scrub_mcp_error

        # 1. CJK-adjacent sk_/AIza/github_pat_ keys scrubbed cleanly.
        scrubbed = _scrub_mcp_error("失败sk_live_1234567890abcdef和AIzaSyA1234567890abcdefghijk测试")
        self.assertNotIn("sk_live_1234567890abcdef", scrubbed)
        self.assertNotIn("AIzaSyA1234567890abcdefghijk", scrubbed)

        # 2. String boolean "false"/"0" parses as False instead of bool("false") == True.
        self.assertFalse(_parse_bool_arg("false", True))
        self.assertFalse(_parse_bool_arg("0", True))
        self.assertTrue(_parse_bool_arg("true", False))

        # 3. Single-digit dates like "2026-9-5" parse cleanly, and get_recent_messages returns full datetime_str.
        dt_end = _parse_iso_or_default("2026-9-5", datetime(2026, 9, 1), is_end=True)
        self.assertEqual(dt_end, datetime(2026, 9, 5, 23, 59, 59))

        mgr = self._make_manager()
        r_msgs = handle_mcp_request(mgr, {
            "jsonrpc": "2.0", "id": 501, "method": "tools/call",
            "params": {
                "name": "get_recent_messages",
                "arguments": {"group_id": "g1@chatroom", "start": "2026-9-1", "end": "2026-9-30"},
            },
        })
        self.assertFalse(r_msgs["result"].get("isError"))
        parsed_msgs = json.loads(r_msgs["result"]["content"][0]["text"])
        if parsed_msgs["messages"]:
            self.assertIn("-", parsed_msgs["messages"][0]["time"])

    def test_v116_wave36_summarize_group_normalizes_and_resolves_auto_template(self):
        from unittest.mock import patch

        mgr = self._make_manager()
        cfg = {
            "selected_groups": [{"id": "g1@chatroom", "name": "研发群"}],
            "active_provider_id": "p1",
            "summary_template": "general",
            "group_templates": {"g1@chatroom": "tech"},
        }
        mgr.settings = SimpleNamespace(get=lambda k, d=None: cfg.get(k, d))
        mgr._valid_template_ids = lambda: {"general", "work", "tech"}
        seen_tpls = []

        def fake_summarize(*_args, **kwargs):
            seen_tpls.append(kwargs.get("template_id"))
            return {
                "group_name": "研发群",
                "overview": "正常完成",
                "topics": [],
                "decisions": [],
                "action_items": [],
                "open_questions": [],
            }

        mgr._client = lambda _pid, require_model=True: SimpleNamespace(profile={"model": "test-m"})
        with patch("core.mcp_server.summarize_messages", side_effect=fake_summarize):
            r_norm = handle_mcp_request(mgr, {
                "jsonrpc": "2.0", "id": 601, "method": "tools/call",
                "params": {
                    "name": "summarize_group",
                    "arguments": {
                        "group_id": "g1@chatroom",
                        "start": "2026-09-17T09:00:00",
                        "end": "2026-09-17T18:00:00",
                        "template_id": " Work ",
                    },
                },
            })
            self.assertFalse(r_norm["result"].get("isError"))

            r_auto = handle_mcp_request(mgr, {
                "jsonrpc": "2.0", "id": 602, "method": "tools/call",
                "params": {
                    "name": "summarize_group",
                    "arguments": {
                        "group_id": "g1@chatroom",
                        "start": "2026-09-17T09:00:00",
                        "end": "2026-09-17T18:00:00",
                        "template_id": "auto",
                    },
                },
            })
            self.assertFalse(r_auto["result"].get("isError"))
        self.assertEqual(seen_tpls, ["work", "tech"])

    def test_v29_wave48_mcp_missing_method_single_digit_daily_date_and_single_provider_fallback(self):
        # 1. Missing/empty method returns JSON-RPC -32600 Invalid Request (not -32601).
        r_bad = handle_mcp_request(SimpleNamespace(), {"jsonrpc": "2.0", "id": 701, "method": ""})
        self.assertEqual(r_bad["error"]["code"], -32600)

        # 2. get_daily_stats normalizes single-digit date ("2026-9-5" / "2026/9/5") to "2026-09-05".
        seen_days = []
        mgr = SimpleNamespace(
            refresh_stats=lambda gid, day: (seen_days.append((gid, day)) or {"group_id": gid, "date": day}),
            settings=SimpleNamespace(
                get=lambda k, d=None: "" if k == "active_provider_id" else d,
                list_providers=lambda: [{"id": "sole-provider", "name": "DeepSeek"}],
            ),
            ask_messages=lambda gids, s, e, pid, q, redact_pii=True: {"provider_id": pid, "question": q},
        )
        r_day = handle_mcp_request(mgr, {
            "jsonrpc": "2.0", "id": 702, "method": "tools/call",
            "params": {"name": "get_daily_stats", "arguments": {"group_id": "g1@chatroom", "date": "2026-9-5"}},
        })
        self.assertFalse(r_day["result"].get("isError"))
        self.assertEqual(seen_days, [("g1@chatroom", "2026-09-05")])

        # 3. ask_group falls back to the single configured provider when active_provider_id is empty.
        r_ask = handle_mcp_request(mgr, {
            "jsonrpc": "2.0", "id": 703, "method": "tools/call",
            "params": {"name": "ask_group", "arguments": {"question": "今天结论", "group_ids": ["g1@chatroom"]}},
        })
        self.assertFalse(r_ask["result"].get("isError"))
        parsed = json.loads(r_ask["result"]["content"][0]["text"])
        self.assertEqual(parsed["provider_id"], "sole-provider")


if __name__ == "__main__":
    unittest.main()
