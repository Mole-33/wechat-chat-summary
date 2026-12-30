"""Zero-dependency local read-only MCP (Model Context Protocol) JSON-RPC 2.0 handler."""

from __future__ import annotations

import copy
import json
import re
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional

from config import APP_NAME, APP_VERSION
from core.summarizer import (
    anonymize_summary,
    compute_summary_fingerprint,
    extract_shared_resources,
    redact_sensitive_text,
    summarize_messages,
    summary_to_markdown,
    summary_to_wechat_text,
)


MCP_PROTOCOL_VERSION = "2025-03-26"
_MCP_SCRUB_PATTERNS = (
    (
        re.compile(
            r"(?<![A-Za-z0-9_\-])(?:sk[-_][A-Za-z0-9_\-]{12,}|ghp_[A-Za-z0-9]{16,}|"
            r"github_pat_[A-Za-z0-9_]{16,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_\-]{20,})(?![A-Za-z0-9_\-])"
        ),
        "[已脱敏密钥]",
    ),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._\-~+/=]{8,}"), r"\1[已脱敏令牌]"),
    (re.compile(r"(?i)(/hook/)[A-Za-z0-9._\-]{8,}"), r"\1[已脱敏令牌]"),
    (re.compile(r"(?i)([?&](?:token|key|sign|access_token|secret)=)[^&\s\"']+"), r"\1[已脱敏]"),
    (re.compile(r"(https?://)([^:@\s/]+):([^@\s/]+)@"), r"\1\2:[已脱敏]@"),
    (re.compile(r"(?i)[A-Za-z]:\\Users\\[^\\/\s\"']+"), "%USERPROFILE%"),
    (re.compile(r"(?i)(?:/Users|/home)/[^/\s\"']+"), "~"),
)


def _parse_bool_arg(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    low = str(value).strip().lower()
    if low in {"1", "true", "yes", "on"}:
        return True
    if low in {"0", "false", "no", "off", ""}:
        return False
    return default


_SHORT_DATE_RE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})(?:([T\s])(\d{1,2})(:\d{2}(?::\d{2})?.*))?$")


def _scrub_mcp_error(exc: Any) -> str:
    text = str(exc or "")
    for pat, repl in _MCP_SCRUB_PATTERNS:
        text = pat.sub(repl, text)
    return text


def _clamp_int_arg(value: Any, default: int, *, low: int, high: int) -> int:
    try:
        parsed = int(value) if value not in (None, "") else default
    except (TypeError, ValueError):
        parsed = default
    return max(low, min(parsed, high))

_SUPPORTED_MCP_PROTOCOL_VERSIONS = frozenset({"2025-03-26", "2024-11-05"})
_LOCAL_READONLY_ANNOTATIONS: Dict[str, Any] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}
_LLM_READONLY_ANNOTATIONS: Dict[str, Any] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": True,
}


def _db_read_ctx(manager: Any):
    """Enter shared-read RWLock guard on GUIStateManager, falling back to legacy _db_lock in test doubles."""
    guard = getattr(manager, "_db_read_guard", None)
    if callable(guard):
        return guard()
    return manager._db_lock


MCP_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "list_chats",
        "description": "列出当前已连接微信的群聊（以及开启后的私聊会话）与已选列表，仅返回名称、ID 和成员数，不返回正文。",
        "annotations": _LOCAL_READONLY_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "selected_only": {"type": "boolean", "description": "是否仅返回用户在看板中已勾选的会话"},
                "query": {"type": "string", "description": "按名称关键字筛选会话"},
            },
        },
    },
    {
        "name": "get_recent_messages",
        "description": "按时间范围只读获取指定微信会话的文字/富消息记录（自动过滤系统消息；若启用 MCP 脱敏则遮蔽手机号/邮箱/证件号）。",
        "annotations": _LOCAL_READONLY_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "会话 ID（如 xxx@chatroom 或联系人 wxid）"},
                "start": {"type": "string", "description": "开始时间 ISO 格式，默认近 24 小时"},
                "end": {"type": "string", "description": "结束时间 ISO 格式，默认当前时间"},
                "limit": {"type": "integer", "description": "最大返回条数（1-300，默认 100）"},
            },
            "required": ["group_id"],
        },
    },
    {
        "name": "search_messages",
        "description": "在已选或指定会话中按关键词与/或发言人纯内存搜索消息（空格=且，| =或）。",
        "annotations": _LOCAL_READONLY_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "搜索关键词（支持空格且、| 或；填写 sender 时可留空）"},
                "sender": {"type": "string", "description": "可选：按发送人昵称子串筛选"},
                "group_ids": {"type": "array", "items": {"type": "string"}, "description": "会话 ID 列表，留空默认搜索已选会话"},
                "start": {"type": "string", "description": "开始时间 ISO 格式，默认近 7 天"},
                "end": {"type": "string", "description": "结束时间 ISO 格式，默认当前时间"},
                "limit": {"type": "integer", "description": "最大返回条数（1-200，默认 50）"},
            },
        },
    },
    {
        "name": "get_daily_stats",
        "description": "获取指定群聊某日的发言排行榜、24 小时活跃分布、高频热词与互动关系榜。",
        "annotations": _LOCAL_READONLY_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "群聊 ID"},
                "date": {"type": "string", "description": "日期 YYYY-MM-DD，默认今天"},
            },
            "required": ["group_id"],
        },
    },
    {
        "name": "get_period_stats",
        "description": "获取指定群聊最近 N 天（如 7 天周榜、30 天月榜）的累计发言排行榜与活跃时段分布。",
        "annotations": _LOCAL_READONLY_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "群聊 ID"},
                "days": {"type": "integer", "description": "统计天数（2-90，默认 7）"},
            },
            "required": ["group_id"],
        },
    },
    {
        "name": "ask_group",
        "description": "使用已配置的 AI 模型针对指定会话的聊天记录回答自然语言问题，返回带原文依据的结构化答案。",
        "annotations": _LLM_READONLY_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "要提问的内容"},
                "group_ids": {"type": "array", "items": {"type": "string"}, "description": "会话 ID 列表，留空默认使用已选会话"},
                "start": {"type": "string", "description": "开始时间 ISO 格式，默认今天 00:00"},
                "end": {"type": "string", "description": "结束时间 ISO 格式，默认当前时间"},
            },
            "required": ["question"],
        },
    },
    {
        "name": "summarize_group",
        "description": "使用已配置的 AI 模型对单个会话生成结构化群聊总结（含核心摘要、与我相关、话题、决策、待办与金句）。",
        "annotations": _LLM_READONLY_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "会话 ID"},
                "start": {"type": "string", "description": "开始时间 ISO 格式，默认今天 00:00"},
                "end": {"type": "string", "description": "结束时间 ISO 格式，默认当前时间"},
                "template_id": {"type": "string", "description": "场景模板：general/work/tech/info/study/casual/concise（极简省流）或自定义模板 ID"},
                "anonymize": {"type": "boolean", "description": "是否对输出中的成员昵称与敏感字段进行脱敏匿名化（成员A/B）"},
            },
            "required": ["group_id"],
        },
    },
    {
        "name": "extract_resources",
        "description": "零 AI 费用纯内存提取指定会话中分享的网页链接、群文件、小程序、群公告与转发记录清单。",
        "annotations": _LOCAL_READONLY_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "group_ids": {"type": "array", "items": {"type": "string"}, "description": "会话 ID 列表，留空默认使用已选会话"},
                "start": {"type": "string", "description": "开始时间 ISO 格式，默认近 7 天"},
                "end": {"type": "string", "description": "结束时间 ISO 格式，默认当前时间"},
                "resource_type": {"type": "string", "description": "筛选类型：all/link/file/miniprogram/notice/forward，默认 all"},
                "limit": {"type": "integer", "description": "最大返回条数（1-300，默认 100）"},
            },
        },
    },
    {
        "name": "search_topic_history",
        "description": "基于本地 SQLite 聚合热词索引（零正文落盘）离线检索历史上讨论过某话题的群聊与日期。",
        "annotations": _LOCAL_READONLY_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "话题/热词关键字（留空返回最近高频话题）"},
                "group_id": {"type": "string", "description": "可选：限定指定群聊 ID"},
                "limit": {"type": "integer", "description": "最大返回条数（1-100，默认 30）"},
            },
        },
    },
]

MCP_PROMPTS: List[Dict[str, Any]] = [
    {
        "name": "daily_briefing",
        "description": "生成今日已选微信群聊的高管速览日报（含核心结论、待办与资源链接）",
        "arguments": [
            {"name": "focus", "description": "可选：重点关注的话题或项目关键词", "required": False},
        ],
    },
    {
        "name": "action_items_audit",
        "description": "排查近 24 小时微信群聊中与我相关及未明确负责人的待办事项",
        "arguments": [
            {"name": "owner", "description": "可选：筛选特定负责人姓名", "required": False},
        ],
    },
    {
        "name": "weekly_review",
        "description": "结合近 7 天周榜统计与群内共享资源整理本周群聊复盘",
        "arguments": [
            {"name": "group_name", "description": "可选：指定群聊名称关键字", "required": False},
        ],
    },
]


def _parse_iso_or_default(
    value: Any, fallback: datetime, *, field_name: str = "时间", is_end: bool = False,
) -> datetime:
    raw = str(value or "").strip()
    if not raw:
        return fallback
    norm = raw.replace("/", "-")
    m = _SHORT_DATE_RE.match(norm)
    if m:
        yr, mo, dy, sep, hr, rest = m.groups()
        if sep and hr is not None:
            norm = f"{yr}-{int(mo):02d}-{int(dy):02d}{sep}{int(hr):02d}{rest or ''}"
        else:
            norm = f"{yr}-{int(mo):02d}-{int(dy):02d}"
    try:
        parsed = datetime.fromisoformat(norm)
    except ValueError:
        raise ValueError(f"参数 {field_name} 格式无效，请使用 ISO 格式（如 2026-09-17T09:00:00）") from None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone().replace(tzinfo=None)
    # When agents pass date-only end="2026-09-17", expand to 23:59:59 so the whole end day is included.
    if is_end and len(norm) <= 10 and ":" not in norm:
        parsed = parsed.replace(hour=23, minute=59, second=59)
    return parsed


def _rpc_result(req_id: Any, result: Dict[str, Any]) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _rpc_error(req_id: Any, code: int, message: str) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _tool_text(payload: Any, *, is_error: bool = False) -> Dict[str, Any]:
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, indent=2)
    out: Dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if is_error:
        out["isError"] = True
    return out


def handle_mcp_request(
    manager: Any,
    payload: Dict[str, Any],
    *,
    redact_pii: bool = True,
) -> Optional[Dict[str, Any]]:
    """Handle one MCP JSON-RPC 2.0 request dict against GUIStateManager."""
    if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
        return _rpc_error(payload.get("id") if isinstance(payload, dict) else None, -32600, "Invalid JSON-RPC 2.0 request")
    req_id = payload.get("id")
    raw_method = payload.get("method")
    if not isinstance(raw_method, str) or not raw_method.strip():
        return None if "id" not in payload else _rpc_error(req_id, -32600, "Invalid JSON-RPC 2.0 request: missing method")
    method = raw_method.strip()
    params = payload.get("params") if isinstance(payload.get("params"), dict) else {}

    if method == "notifications/initialized" or "id" not in payload:
        return None
    if method == "ping":
        return _rpc_result(req_id, {})
    if method == "initialize":
        requested_ver = str(params.get("protocolVersion") or "").strip()
        negotiated_ver = (
            requested_ver
            if requested_ver in _SUPPORTED_MCP_PROTOCOL_VERSIONS
            else MCP_PROTOCOL_VERSION
        )
        return _rpc_result(req_id, {
            "protocolVersion": negotiated_ver,
            "capabilities": {
                "tools": {"listChanged": False},
                "prompts": {"listChanged": False},
            },
            "serverInfo": {"name": "wechat-ai-summary", "title": APP_NAME, "version": APP_VERSION},
        })
    if method == "tools/list":
        return _rpc_result(req_id, {"tools": MCP_TOOLS})
    if method == "prompts/list":
        return _rpc_result(req_id, {"prompts": MCP_PROMPTS})
    if method == "prompts/get":
        p_name = str(params.get("name") or "").strip()
        p_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        return _handle_prompt_get(req_id, p_name, p_args)
    if method != "tools/call":
        return _rpc_error(req_id, -32601, f"Method not found: {method}")

    tool_name = str(params.get("name") or "").strip()
    args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
    try:
        data = _dispatch_tool(manager, tool_name, args, redact_pii=bool(redact_pii))
        return _rpc_result(req_id, _tool_text(data))
    except Exception as exc:
        return _rpc_result(req_id, _tool_text(f"Error: {_scrub_mcp_error(exc)}", is_error=True))


def _handle_prompt_get(req_id: Any, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    if name == "daily_briefing":
        focus = str(args.get("focus") or "").strip()
        extra = f"，重点聚焦「{focus}」相关进展" if focus else ""
        text = (
            f"请依次调用 list_chats(selected_only=true)、summarize_group 与 extract_resources，"
            f"为我整理今天已选微信群聊的高管速览日报{extra}，输出核心结论、待办负责人与重要链接清单。"
        )
        return _rpc_result(req_id, {
            "description": "今日已选微信群聊高管速览日报",
            "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
        })
    if name == "action_items_audit":
        owner = str(args.get("owner") or "").strip()
        who = f"「{owner}」" if owner else "我与团队成员"
        text = (
            f"请调用 list_chats(selected_only=true) 和 ask_group，盘点近 24 小时微信群聊中涉及{who}的全部待办事项、"
            "截止时间与风险卡点，并标注每条待办的原文依据。"
        )
        return _rpc_result(req_id, {
            "description": "近 24 小时群聊待办排查",
            "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
        })
    if name == "weekly_review":
        gname = str(args.get("group_name") or "").strip()
        scope = f"名称包含「{gname}」的群聊" if gname else "已选群聊"
        text = (
            f"请调用 list_chats、get_period_stats(days=7) 与 extract_resources(resource_type='all')，"
            f"为{scope}汇总近 7 天活跃趋势、核心贡献成员与群内分享的关键文档/链接清单。"
        )
        return _rpc_result(req_id, {
            "description": "近 7 天群聊周度复盘",
            "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
        })
    return _rpc_error(req_id, -32602, f"Unknown prompt: {name}")


def handle_mcp_payload(
    manager: Any,
    payload: Any,
    *,
    redact_pii: bool = True,
) -> Optional[Any]:
    """Handle either a single JSON-RPC 2.0 request dict or a JSON-RPC 2.0 batch list."""
    if isinstance(payload, list):
        if not payload:
            return _rpc_error(None, -32600, "Invalid empty JSON-RPC 2.0 batch")
        if len(payload) > 32:
            return _rpc_error(None, -32600, "JSON-RPC 2.0 batch exceeds maximum size of 32")
        responses = []
        for item in payload:
            resp = handle_mcp_request(manager, item, redact_pii=redact_pii)
            if resp is not None:
                responses.append(resp)
        return responses if responses else None
    return handle_mcp_request(manager, payload, redact_pii=redact_pii)


def _resolve_active_provider_id(manager: Any) -> str:
    pid = str(manager.settings.get("active_provider_id", "") or "").strip()
    if pid:
        return pid
    list_fn = getattr(manager.settings, "list_providers", None)
    if callable(list_fn):
        providers = list_fn() or []
        if len(providers) == 1 and isinstance(providers[0], dict):
            return str(providers[0].get("id") or "").strip()
    return ""


def _resolve_group_ids(manager: Any, raw_ids: Any) -> List[str]:
    if isinstance(raw_ids, list) and raw_ids:
        return [str(x).strip() for x in raw_ids if str(x or "").strip()]
    return [
        str(item.get("id") or "").strip()
        for item in (manager.settings.get("selected_groups", []) or [])
        if isinstance(item, dict) and str(item.get("id") or "").strip()
    ]


def _dispatch_tool(
    manager: Any,
    tool_name: str,
    args: Dict[str, Any],
    *,
    redact_pii: bool,
) -> Any:
    now = datetime.now()
    if tool_name == "list_chats":
        selected_only = _parse_bool_arg(args.get("selected_only"), False)
        query = str(args.get("query") or "").strip().casefold()
        with manager._lock:
            all_chats = list(manager.groups.values())
        selected = list(manager.settings.get("selected_groups", []) or [])
        selected_ids = {str(item.get("id") or "") for item in selected}
        items = [c for c in all_chats if (not selected_only or c.get("id") in selected_ids)]
        if not items and selected:
            items = selected
        if query:
            items = [c for c in items if query in str(c.get("name") or "").casefold() or query in str(c.get("id") or "").casefold()]
        return {
            "connected": bool(getattr(manager.reader, "connected", False)),
            "count": len(items),
            "chats": items[:100],
        }

    if tool_name == "get_recent_messages":
        if not getattr(manager.reader, "connected", False):
            raise RuntimeError("请先在看板中连接微信账号")
        gid = str(args.get("group_id") or "").strip()
        if not gid:
            raise ValueError("缺少必填参数 group_id")
        group = manager._group(gid)
        end = _parse_iso_or_default(args.get("end"), now, field_name="end", is_end=True)
        start = _parse_iso_or_default(args.get("start"), end - timedelta(hours=24), field_name="start")
        if end <= start:
            raise ValueError("结束时间必须晚于开始时间")
        limit = _clamp_int_arg(args.get("limit"), 100, low=1, high=300)
        with _db_read_ctx(manager):
            if not getattr(manager.reader, "connected", False):
                raise RuntimeError("请先在看板中连接微信账号")
            msgs = manager.reader.read_range(gid, group["name"], start, end)
        try:
            engine = getattr(manager, "engine", None)
            if engine is not None:
                msgs = [m for m in msgs if not engine.is_system_message(m.content, m.msg_type)]
            noise_filter = getattr(manager, "_apply_noise_filters", None)
            if callable(noise_filter):
                msgs = noise_filter(msgs)
            tail = msgs[-limit:]
            return {
                "group_id": gid,
                "group_name": group["name"],
                "total_in_range": len(msgs),
                "returned": len(tail),
                "redacted_pii": redact_pii,
                "messages": [
                    {
                        "time": getattr(m, "datetime_str", m.time_str),
                        "sender": m.sender_nickname,
                        "type": m.msg_type,
                        "content": redact_sensitive_text(m.content) if redact_pii else m.content,
                    }
                    for m in tail
                ],
            }
        finally:
            msgs.clear()

    if tool_name == "search_messages":
        keyword = str(args.get("keyword") or "").strip()
        sender = str(args.get("sender") or "").strip()
        group_ids = _resolve_group_ids(manager, args.get("group_ids"))
        end = _parse_iso_or_default(args.get("end"), now, field_name="end", is_end=True)
        start = _parse_iso_or_default(args.get("start"), end - timedelta(days=7), field_name="start")
        if end <= start:
            raise ValueError("结束时间必须晚于开始时间")
        limit = _clamp_int_arg(args.get("limit"), 50, low=1, high=200)
        try:
            res = manager.search_messages(group_ids, start, end, keyword, sender=sender, limit=limit)
        except TypeError:
            res = manager.search_messages(group_ids, start, end, keyword, limit=limit)
        if redact_pii:
            for row in res.get("results", []):
                row["content"] = redact_sensitive_text(str(row.get("content") or ""))
        return res

    if tool_name == "get_daily_stats":
        gid = str(args.get("group_id") or "").strip()
        if not gid:
            raise ValueError("缺少必填参数 group_id")
        raw_day = str(args.get("date") or "").strip()
        day = (
            _parse_iso_or_default(raw_day, now, field_name="date").strftime("%Y-%m-%d")
            if raw_day
            else date.today().isoformat()
        )
        return manager.refresh_stats(gid, day)

    if tool_name == "get_period_stats":
        gid = str(args.get("group_id") or "").strip()
        if not gid:
            raise ValueError("缺少必填参数 group_id")
        days = _clamp_int_arg(args.get("days"), 7, low=2, high=90)
        return manager.period_stats(gid, days=days)

    if tool_name == "ask_group":
        question = str(args.get("question") or "").strip()
        group_ids = _resolve_group_ids(manager, args.get("group_ids"))
        provider_id = _resolve_active_provider_id(manager)
        end = _parse_iso_or_default(args.get("end"), now, field_name="end", is_end=True)
        start = _parse_iso_or_default(args.get("start"), datetime.combine(end.date(), datetime.min.time()), field_name="start")
        if end <= start:
            raise ValueError("结束时间必须晚于开始时间")
        return manager.ask_messages(group_ids, start, end, provider_id, question, redact_pii=redact_pii)

    if tool_name == "summarize_group":
        if not getattr(manager.reader, "connected", False):
            raise RuntimeError("请先在看板中连接微信账号")
        gid = str(args.get("group_id") or "").strip()
        if not gid:
            raise ValueError("缺少必填参数 group_id")
        group = manager._group(gid)
        provider_id = _resolve_active_provider_id(manager)
        client = manager._client(provider_id, require_model=True)
        end = _parse_iso_or_default(args.get("end"), now, field_name="end", is_end=True)
        start = _parse_iso_or_default(args.get("start"), datetime.combine(end.date(), datetime.min.time()), field_name="start")
        if end <= start:
            raise ValueError("结束时间必须晚于开始时间")
        tpl = str(args.get("template_id") or manager.settings.get("summary_template", "general") or "general").strip().lower()
        valid_ids_fn = getattr(manager, "_valid_template_ids", None)
        valid_ids = set(valid_ids_fn()) if callable(valid_ids_fn) else None
        if tpl == "auto":
            gt = manager.settings.get("group_templates", {}) or {}
            bound = str(gt.get(gid) or "").strip().lower()
            fallback_tpl = str(manager.settings.get("summary_template", "general") or "general").strip().lower()
            if bound and (valid_ids is None or bound in valid_ids):
                tpl = bound
            elif fallback_tpl and fallback_tpl != "auto" and (valid_ids is None or fallback_tpl in valid_ids):
                tpl = fallback_tpl
            else:
                tpl = "general"
        elif valid_ids is not None and tpl not in valid_ids:
            tpl = "general"
        with _db_read_ctx(manager):
            if not getattr(manager.reader, "connected", False):
                raise RuntimeError("请先在看板中连接微信账号")
            msgs = manager.reader.read_range(gid, group["name"], start, end)
            self_names_fn = getattr(manager, "_self_names_for_group", None)
            self_names = self_names_fn(gid) if callable(self_names_fn) else []
        try:
            engine = getattr(manager, "engine", None)
            if engine is not None:
                msgs = [m for m in msgs if not engine.is_system_message(m.content, m.msg_type)]
            noise_filter = getattr(manager, "_apply_noise_filters", None)
            if callable(noise_filter):
                msgs = noise_filter(msgs)
            custom_tpls_fn = getattr(manager, "_custom_templates", None)
            custom_tpls = custom_tpls_fn() if callable(custom_tpls_fn) else None
            ensure_state = getattr(manager, "_ensure_summary_job_state", None)
            if callable(ensure_state):
                ensure_state()
            model_name = str((getattr(client, "profile", {}) or {}).get("model") or "").strip()
            dedup_cache = getattr(manager, "_summary_dedup_cache", None)
            dedup_lock = getattr(manager, "_summary_job_lock", None)
            dedup_key = (
                compute_summary_fingerprint(
                    gid, start, end, msgs,
                    template_id=tpl, redact_pii=redact_pii, model=model_name,
                )
                if isinstance(dedup_cache, dict) and dedup_lock is not None
                else ""
            )
            result = None
            if dedup_key:
                with dedup_lock:
                    cached = dedup_cache.get(dedup_key)
                    if isinstance(cached, dict) and isinstance(cached.get("summary"), dict):
                        result = copy.deepcopy(cached["summary"])
                        result["deduplicated"] = True
            if result is None:
                result = summarize_messages(
                    client,
                    group["name"],
                    start,
                    end,
                    msgs,
                    template_id=tpl,
                    redact_pii=redact_pii,
                    self_names=self_names,
                    custom_templates=custom_tpls,
                    chunk_cache=getattr(manager, "_chunk_checkpoint_cache", None),
                    chunk_cache_lock=getattr(manager, "_chunk_checkpoint_lock", None),
                    cancel_event=getattr(manager, "_exit_event", None),
                )
                if dedup_key and not result.get("partial_failures"):
                    fresh_entry = {
                        "summary": copy.deepcopy(result),
                        "markdown": summary_to_markdown(result),
                        "wechat_text": summary_to_wechat_text(result),
                    }
                    with dedup_lock:
                        dedup_cache[dedup_key] = fresh_entry
                        while len(dedup_cache) > 64:
                            dedup_cache.pop(next(iter(dedup_cache)), None)
            if _parse_bool_arg(args.get("anonymize"), False):
                result = anonymize_summary(result)
            return summary_to_markdown(result)
        finally:
            msgs.clear()

    if tool_name == "search_topic_history":
        q = str(args.get("query") or "").strip()
        gid = str(args.get("group_id") or "").strip()
        limit = _clamp_int_arg(args.get("limit"), 30, low=1, high=100)
        storage = getattr(manager, "storage", None)
        rows = (
            storage.search_topic_history(q, group_id=gid, limit=limit)
            if storage is not None and callable(getattr(storage, "search_topic_history", None))
            else []
        )
        return {"query": q, "count": len(rows), "topics": rows}

    if tool_name == "extract_resources":
        group_ids = _resolve_group_ids(manager, args.get("group_ids"))
        end = _parse_iso_or_default(args.get("end"), now, field_name="end", is_end=True)
        start = _parse_iso_or_default(args.get("start"), end - timedelta(days=7), field_name="start")
        if end <= start:
            raise ValueError("结束时间必须晚于开始时间")
        rtype = str(args.get("resource_type") or "all").strip().lower()
        limit = _clamp_int_arg(args.get("limit"), 100, low=1, high=300)
        extractor = getattr(manager, "extract_resources", None)
        if callable(extractor):
            return extractor(group_ids, start, end, resource_type=rtype, limit=limit, redact_pii=redact_pii)
        if not getattr(manager.reader, "connected", False):
            raise RuntimeError("请先在看板中连接微信账号")
        if not group_ids:
            raise ValueError("请至少选择一个会话或传入 group_ids")
        collected = []
        try:
            for gid in group_ids:
                group = manager._group(gid)
                with _db_read_ctx(manager):
                    collected.extend(manager.reader.read_range(gid, group["name"], start, end))
            engine = getattr(manager, "engine", None)
            if engine is not None:
                collected = [m for m in collected if not engine.is_system_message(m.content, m.msg_type)]
            noise_filter = getattr(manager, "_apply_noise_filters", None)
            if callable(noise_filter):
                collected = noise_filter(collected)
            return extract_shared_resources(collected, resource_type=rtype, redact_pii=redact_pii, limit=limit)
        finally:
            collected.clear()

    raise ValueError(f"Unknown MCP tool: {tool_name}")
