"""Token-aware concurrent map / hierarchical reduce summarization with a fixed Chinese schema."""

from __future__ import annotations

import concurrent.futures
import html
import json
import re
import threading
import time
import urllib.parse
from datetime import datetime
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from core.ai_client import APIClientCancelledError, APIClientError, CompatibleAIClient
from core.models import ChatMessage


CHUNK_TOKEN_LIMIT = 12_000
DEFAULT_MAX_WORKERS = 3
MAX_ALLOWED_WORKERS = 8

_CJK_RE = re.compile(r"[\u3400-\u9fff]+")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")
_THINK_CLOSED_RE = re.compile(r"<think>.*?</think>", re.S | re.I)
_THINK_UNCLOSED_RE = re.compile(r"<think>.*$", re.S | re.I)
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(\{.*\})\s*```", re.S | re.I)


class SummaryCancelledError(RuntimeError):
    """Raised when a running summary job is cancelled by the user or app exit."""
    pass


SYSTEM_PROMPT = """你是严谨的微信群聊分析助手。只根据提供的消息总结，不得补充不存在的事实。
所有关键结论、待办事项和未解决问题必须给出发送人、时间和不超过40字的原文依据。
如果无法确认负责人、截止时间或结论，明确写“未明确”，不要猜测。
只输出合法 JSON，不要使用 Markdown 代码围栏。"""


SCHEMA_INSTRUCTION = """返回以下固定结构：
{
  "core_summary": "核心摘要",
  "topics": [{"title":"话题","summary":"概述","evidence":[{"sender":"发送人","time":"YYYY-MM-DD HH:MM:SS","quote":"原文"}]}],
  "decisions": [{"text":"关键结论","evidence":[{"sender":"发送人","time":"时间","quote":"原文"}]}],
  "action_items": [{"task":"待办","owner":"负责人或未明确","deadline":"截止时间或未明确","evidence":[{"sender":"发送人","time":"时间","quote":"原文"}]}],
  "links_files": [{"type":"链接或文件","value":"内容","sender":"发送人","time":"时间"}],
  "open_questions": [{"question":"未解决问题","evidence":[{"sender":"发送人","time":"时间","quote":"原文"}]}],
  "active_members": [{"name":"成员","contribution":"主要贡献"}]
}"""


def estimate_tokens(text: str) -> int:
    if not text:
        return 1
    non_cjk = len(_CJK_RE.sub("", text))
    chinese = len(text) - non_cjk
    return max(1, int(chinese * 1.15 + non_cjk / 3.8))


def format_message(message: ChatMessage) -> str:
    clean = _MULTI_NEWLINE_RE.sub("\n\n", message.content.replace("\x00", "").strip())
    return f"[{message.timestamp:%Y-%m-%d %H:%M:%S}] {message.sender_nickname}: {clean}"


def _split_oversized_line(line: str, safe_limit: int) -> List[str]:
    """Split a single abnormally long message so it never exceeds safe_limit."""
    if safe_limit < 200 or estimate_tokens(line) + 2 <= safe_limit:
        return [line]
    # Keep header prefix on continuation pieces so sender/time context is preserved.
    sep_idx = line.find(": ")
    prefix = line[: sep_idx + 2] if 0 < sep_idx < 120 else ""
    body = line[len(prefix):] if prefix else line
    prefix_tokens = estimate_tokens(prefix) + 4 if prefix else 4
    budget = max(64, safe_limit - prefix_tokens)
    # Conservative char slice (~0.85 chars per token for CJK) refined by token estimate.
    parts: List[str] = []
    pos = 0
    total_len = len(body)
    while pos < total_len:
        step = max(64, int(budget * 1.5))
        piece = body[pos : pos + step]
        while len(piece) > 32 and estimate_tokens(piece) > budget:
            step = max(32, int(step * 0.75))
            piece = body[pos : pos + step]
        parts.append(f"{prefix}{piece}" if prefix else piece)
        pos += len(piece)
    return parts


def chunk_messages(messages: Iterable[ChatMessage], limit: int = CHUNK_TOKEN_LIMIT) -> List[str]:
    safe_limit = max(1, int(limit or CHUNK_TOKEN_LIMIT))
    chunks: List[str] = []
    current: List[str] = []
    current_tokens = 0
    for message in messages:
        if not (message.content or "").replace("\x00", "").strip():
            continue
        for line in _split_oversized_line(format_message(message), safe_limit):
            cost = estimate_tokens(line) + 2
            if current and current_tokens + cost > safe_limit:
                chunks.append("\n".join(current))
                current, current_tokens = [], 0
            current.append(line)
            current_tokens += cost
    if current:
        chunks.append("\n".join(current))
    return chunks


def _strip_reasoning_blocks(content: str) -> str:
    text = (content or "").strip()
    # Discard closed <think>...</think> blocks and any truncated trailing <think> block.
    text = _THINK_CLOSED_RE.sub("", text).strip()
    text = _THINK_UNCLOSED_RE.sub("", text).strip()
    return text


_SUMMARY_KEYS = frozenset({
    "core_summary",
    "topics",
    "decisions",
    "action_items",
    "links_files",
    "open_questions",
    "active_members",
})
_LIST_ITEM_TEXT_KEYS = {
    "topics": ("title", "summary"),
    "decisions": ("text",),
    "action_items": ("task",),
    "links_files": ("value", "type"),
    "open_questions": ("question",),
    "active_members": ("name", "contribution"),
}


def _is_meaningful_item(key: str, item) -> bool:
    if item is None:
        return False
    if isinstance(item, str):
        return bool(item.strip())
    if isinstance(item, dict):
        primary_keys = _LIST_ITEM_TEXT_KEYS.get(key)
        if primary_keys:
            return any(str(item.get(k) or "").strip() for k in primary_keys)
        return any(str(v or "").strip() for v in item.values())
    return True


def _normalize_summary_dict(parsed: Dict | None, fallback_text: str = "") -> Dict:
    defaults: Dict = {
        "core_summary": "",
        "topics": [],
        "decisions": [],
        "action_items": [],
        "links_files": [],
        "open_questions": [],
        "active_members": [],
    }
    if isinstance(parsed, dict):
        defaults.update(parsed)
    elif fallback_text:
        defaults["core_summary"] = fallback_text
    if not isinstance(defaults["core_summary"], str):
        defaults["core_summary"] = str(defaults["core_summary"] or "")
    for key in defaults:
        if key != "core_summary":
            raw_list = defaults[key]
            if not isinstance(raw_list, list):
                defaults[key] = []
            else:
                defaults[key] = [item for item in raw_list if _is_meaningful_item(key, item)]
    return defaults


def _scan_summary_json(text: str) -> Optional[Dict]:
    decoder = json.JSONDecoder()
    pos = 0
    while True:
        idx = text.find("{", pos)
        if idx < 0:
            return None
        try:
            candidate, _end = decoder.raw_decode(text, idx)
            if isinstance(candidate, dict) and _SUMMARY_KEYS.intersection(candidate):
                return candidate
        except json.JSONDecodeError:
            pass
        pos = idx + 1


def _try_parse_json(content: str) -> Tuple[Dict, bool]:
    cleaned = _strip_reasoning_blocks(content)
    text = cleaned.lstrip("\ufeff")
    fenced = _FENCED_JSON_RE.search(text)
    if fenced:
        text = fenced.group(1).strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return _normalize_summary_dict(parsed), True
    except json.JSONDecodeError:
        pass

    # Tolerate leading/trailing prose or notes around a valid JSON object without
    # modifying string contents or spending an extra repair API call; require at
    # least one schema key so an inner topic/evidence sub-dict never hijacks it.
    candidate = _scan_summary_json(text)
    if candidate is not None:
        return _normalize_summary_dict(candidate), True

    # Fallback: strip common LLM trailing commas inside objects/arrays, then re-parse.
    repaired = _TRAILING_COMMA_RE.sub(r"\1", text)
    if repaired != text:
        try:
            parsed = json.loads(repaired)
            if isinstance(parsed, dict) and (not parsed or _SUMMARY_KEYS.intersection(parsed)):
                return _normalize_summary_dict(parsed), True
        except json.JSONDecodeError:
            pass
        candidate = _scan_summary_json(repaired)
        if candidate is not None:
            return _normalize_summary_dict(candidate), True

    return _normalize_summary_dict(None, fallback_text=cleaned), False


def _parse_json(content: str) -> Dict:
    parsed, _ = _try_parse_json(content)
    return parsed


def _accumulate_usage(target: Dict[str, int], usage: Dict | None) -> None:
    target["api_calls"] += 1
    if not isinstance(usage, dict):
        return
    prompt_tokens = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
    completion_tokens = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
    total_tokens = int(usage.get("total_tokens") or (prompt_tokens + completion_tokens))
    target["prompt_tokens"] += max(0, prompt_tokens)
    target["completion_tokens"] += max(0, completion_tokens)
    target["total_tokens"] += max(0, total_tokens)


def _invoke_chat(
    client: CompatibleAIClient,
    system_prompt: str,
    user_prompt: str,
    cancel_event: Optional[threading.Event] = None,
) -> Dict:
    if cancel_event is not None and cancel_event.is_set():
        raise SummaryCancelledError("总结任务已取消")
    try:
        if cancel_event is not None and isinstance(client, CompatibleAIClient):
            return client.chat(system_prompt, user_prompt, cancel_event=cancel_event)
        return client.chat(system_prompt, user_prompt)
    except APIClientCancelledError as exc:
        raise SummaryCancelledError("总结任务已取消") from exc


def _call_and_parse(
    client: CompatibleAIClient,
    user_prompt: str,
    usage_totals: Dict[str, int],
    usage_lock: threading.Lock,
    cancel_event: Optional[threading.Event] = None,
) -> Dict:
    response = _invoke_chat(client, SYSTEM_PROMPT, user_prompt, cancel_event=cancel_event)
    with usage_lock:
        _accumulate_usage(usage_totals, response.get("usage"))
    content = str(response.get("content") or "")
    parsed, ok = _try_parse_json(content)
    if ok:
        return parsed
    if cancel_event is not None and cancel_event.is_set():
        raise SummaryCancelledError("总结任务已取消")
    cleaned = _strip_reasoning_blocks(content)
    if not cleaned:
        return parsed
    repair_prompt = (
        "上一次输出未能解析为合法 JSON。请仅将以下内容修复并转换为符合要求的合法 JSON，"
        "不得新增事实，不要包含解释或 Markdown 代码围栏。\n"
        f"{SCHEMA_INSTRUCTION}\n\n待修复内容：\n{cleaned[:24_000]}"
    )
    try:
        repair_resp = _invoke_chat(client, SYSTEM_PROMPT, repair_prompt, cancel_event=cancel_event)
    except APIClientError:
        return parsed
    with usage_lock:
        usage_totals["repair_calls"] = usage_totals.get("repair_calls", 0) + 1
        _accumulate_usage(usage_totals, repair_resp.get("usage"))
    repaired, repair_ok = _try_parse_json(str(repair_resp.get("content") or ""))
    return repaired if repair_ok else parsed


def _group_partials_by_token_limit(partials: List[Dict], limit: int) -> List[List[Dict]]:
    """Pack partial summaries into token-bounded batches, ensuring strict reduction."""
    safe_limit = max(1_000, int(limit or CHUNK_TOKEN_LIMIT))
    groups: List[List[Dict]] = []
    current: List[Dict] = []
    current_tokens = 0
    for partial in partials:
        serialized = json.dumps(partial, ensure_ascii=False, separators=(",", ":"))
        cost = estimate_tokens(serialized) + 8
        if current and current_tokens + cost > safe_limit:
            groups.append(current)
            current, current_tokens = [], 0
        current.append(partial)
        current_tokens += cost
    if current:
        groups.append(current)
    # Guarantee progress even if every single partial exceeds safe_limit.
    if len(groups) == len(partials) and len(partials) > 1:
        groups = [partials[i : i + 2] for i in range(0, len(partials), 2)]
    return groups


def _estimate_reduce_calls(num_partials: int, sample_groups: List[List[Dict]]) -> int:
    """Estimate total reduce calls for smooth progress reporting."""
    if num_partials <= 1:
        return 0
    calls = sum(1 for g in sample_groups if len(g) > 1)
    remaining = len(sample_groups)
    while remaining > 1:
        next_remaining = (remaining + 1) // 2
        calls += remaining // 2
        remaining = next_remaining
    return max(1, calls)


def _resolve_int_setting(
    explicit: Optional[int], profile: Dict, key: str, default: int, *, low: int, high: int
) -> int:
    raw = explicit if explicit is not None else profile.get(key)
    try:
        value = int(raw) if raw not in (None, "") else default
    except (TypeError, ValueError):
        value = default
    return max(low, min(value, high))


def _run_parallel_indexed(
    fn: Callable[[Any, Optional[threading.Event]], Tuple[int, Dict]],
    items: List[Any],
    max_workers: int,
    cancel_event: Optional[threading.Event],
) -> List[Dict]:
    """Run indexed worker tasks concurrently with responsive cancel and sibling abort."""
    results: List[Optional[Dict]] = [None] * len(items)
    worker_cancel = threading.Event()
    if cancel_event is not None and cancel_event.is_set():
        worker_cancel.set()
        raise SummaryCancelledError("总结任务已取消")

    executor = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers)
    pending = {executor.submit(fn, item, worker_cancel) for item in items}
    try:
        while pending:
            if cancel_event is not None and cancel_event.is_set():
                worker_cancel.set()
                raise SummaryCancelledError("总结任务已取消")
            wait_timeout = 0.2 if cancel_event is not None else None
            done, pending = concurrent.futures.wait(
                pending,
                timeout=wait_timeout,
                return_when=concurrent.futures.FIRST_COMPLETED,
            )
            for future in done:
                if cancel_event is not None and cancel_event.is_set():
                    worker_cancel.set()
                    raise SummaryCancelledError("总结任务已取消")
                slot, value = future.result()
                results[slot] = value
    except BaseException:
        worker_cancel.set()
        executor.shutdown(wait=False, cancel_futures=True)
        raise
    else:
        executor.shutdown(wait=True)
    return [item for item in results if item is not None]


def summarize_messages(
    client: CompatibleAIClient,
    group_name: str,
    start: datetime,
    end: datetime,
    messages: List[ChatMessage],
    progress: Optional[Callable[[int, int, str], None]] = None,
    *,
    chunk_token_limit: Optional[int] = None,
    merge_token_limit: Optional[int] = None,
    max_workers: Optional[int] = None,
    cancel_event: Optional[threading.Event] = None,
) -> Dict:
    non_empty = [m for m in (messages or []) if (m.content or "").replace("\x00", "").strip()]
    if not non_empty:
        raise ValueError("所选时间范围内没有文字消息")
    if cancel_event is not None and cancel_event.is_set():
        raise SummaryCancelledError("总结任务已取消")

    started_at = time.monotonic()
    profile = getattr(client, "profile", {}) or {}
    effective_chunk_limit = _resolve_int_setting(
        chunk_token_limit, profile, "chunk_token_limit", CHUNK_TOKEN_LIMIT, low=1_000, high=200_000
    )
    effective_merge_limit = _resolve_int_setting(
        merge_token_limit, profile, "merge_token_limit", effective_chunk_limit, low=1_000, high=200_000
    )
    workers = _resolve_int_setting(
        max_workers, profile, "max_concurrency", DEFAULT_MAX_WORKERS, low=1, high=MAX_ALLOWED_WORKERS
    )

    chunks = chunk_messages(non_empty, limit=effective_chunk_limit)
    total_chunks = len(chunks)
    total_calls = total_chunks + (1 if total_chunks > 1 else 0)
    completed_calls = 0

    progress_lock = threading.Lock()
    usage_lock = threading.Lock()
    usage_totals = {
        "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
        "api_calls": 0, "repair_calls": 0,
    }

    def check_cancelled(active_cancel: Optional[threading.Event] = None) -> None:
        if (cancel_event is not None and cancel_event.is_set()) or (
            active_cancel is not None and active_cancel.is_set()
        ):
            raise SummaryCancelledError("总结任务已取消")

    def emit_progress(step: int, total: int, text: str) -> None:
        if progress:
            progress(min(step, total), total, text)

    def summarize_chunk(
        index: int, chunk: str, active_cancel: Optional[threading.Event] = None,
    ) -> Tuple[int, Dict]:
        nonlocal completed_calls
        effective_cancel = active_cancel if active_cancel is not None else cancel_event
        check_cancelled(effective_cancel)
        with progress_lock:
            emit_progress(completed_calls, total_calls, f"正在调用 AI 总结第 {index}/{total_chunks} 段")
        prompt = (
            f"群聊：{group_name}\n时间范围：{start:%Y-%m-%d %H:%M:%S} 至 {end:%Y-%m-%d %H:%M:%S}\n"
            f"这是第 {index}/{total_chunks} 段消息。\n{SCHEMA_INSTRUCTION}\n\n消息：\n{chunk}"
        )
        parsed = _call_and_parse(client, prompt, usage_totals, usage_lock, cancel_event=effective_cancel)
        with progress_lock:
            completed_calls += 1
            emit_progress(completed_calls, total_calls, f"已完成第 {index}/{total_chunks} 段")
        return index - 1, parsed

    if total_chunks == 1 or workers == 1:
        partials: List[Optional[Dict]] = [None] * total_chunks
        for index, chunk in enumerate(chunks, 1):
            slot, parsed = summarize_chunk(index, chunk, cancel_event)
            partials[slot] = parsed
        current_level: List[Dict] = [item for item in partials if item is not None]
    else:
        pool_size = min(workers, total_chunks)
        current_level = _run_parallel_indexed(
            lambda item, ev: summarize_chunk(item[0], item[1], ev),
            list(enumerate(chunks, 1)),
            pool_size,
            cancel_event,
        )

    # Hierarchical reduce: keep every merge payload within effective_merge_limit.
    round_num = 0
    while len(current_level) > 1:
        check_cancelled()
        round_num += 1
        batches = _group_partials_by_token_limit(current_level, effective_merge_limit)
        if round_num == 1:
            est_reduce = _estimate_reduce_calls(len(current_level), batches)
            total_calls = max(total_calls, completed_calls + est_reduce)
        else:
            round_calls = sum(1 for b in batches if len(b) > 1)
            total_calls = max(total_calls, completed_calls + round_calls)

        is_final_merge = len(batches) == 1

        def merge_batch(
            batch_index: int, batch: List[Dict], active_cancel: Optional[threading.Event] = None,
        ) -> Tuple[int, Dict]:
            nonlocal completed_calls
            if len(batch) == 1:
                return batch_index, batch[0]
            effective_cancel = active_cancel if active_cancel is not None else cancel_event
            check_cancelled(effective_cancel)
            label = (
                "正在调用 AI 合并分段总结"
                if is_final_merge
                else f"正在进行第 {round_num} 轮分层合并（第 {batch_index + 1}/{len(batches)} 组）"
            )
            with progress_lock:
                emit_progress(completed_calls, total_calls, label)
            merge_prompt = (
                f"请将以下 {len(batch)} 份分段结果合并为一份去重后的群聊总结。"
                "不得新增分段结果中不存在的事实，保留原文依据。\n"
                f"群聊：{group_name}\n时间范围：{start:%Y-%m-%d %H:%M:%S} 至 {end:%Y-%m-%d %H:%M:%S}\n"
                f"{SCHEMA_INSTRUCTION}\n\n分段结果：\n"
                f"{json.dumps(batch, ensure_ascii=False, separators=(',', ':'))}"
            )
            merged = _call_and_parse(client, merge_prompt, usage_totals, usage_lock, cancel_event=effective_cancel)
            done_label = (
                "分段总结合并完成"
                if is_final_merge
                else f"已完成第 {round_num} 轮分层合并（第 {batch_index + 1}/{len(batches)} 组）"
            )
            with progress_lock:
                completed_calls += 1
                emit_progress(completed_calls, total_calls, done_label)
            return batch_index, merged

        mergeable_count = sum(1 for b in batches if len(b) > 1)
        if mergeable_count <= 1 or workers == 1:
            next_level: List[Optional[Dict]] = [None] * len(batches)
            for idx, batch in enumerate(batches):
                slot, merged = merge_batch(idx, batch, cancel_event)
                next_level[slot] = merged
            current_level = [item for item in next_level if item is not None]
        else:
            pool_size = min(workers, mergeable_count)
            current_level = _run_parallel_indexed(
                lambda item, ev: merge_batch(item[0], item[1], ev),
                list(enumerate(batches)),
                pool_size,
                cancel_event,
            )

    result = current_level[0]
    result["group_name"] = group_name
    result["start"] = start.isoformat(sep=" ", timespec="seconds")
    result["end"] = end.isoformat(sep=" ", timespec="seconds")
    result["message_count"] = len(non_empty)
    result["chunk_count"] = total_chunks
    result["elapsed_seconds"] = round(max(0.0, time.monotonic() - started_at), 1)
    result["usage"] = usage_totals
    return result


def summary_to_markdown(summary: Dict) -> str:
    def evidence_text(items) -> str:
        if not isinstance(items, list):
            return str(items).strip() if items else ""
        parts = []
        for item in items:
            if isinstance(item, dict):
                parts.append(
                    f"{item.get('sender', '未知')} · {item.get('time', '')}：“{item.get('quote', '')}”"
                )
            elif item:
                parts.append(str(item))
        return "；".join(parts)

    meta_parts = [
        f"时间：{summary.get('start', '')} 至 {summary.get('end', '')}",
        f"{summary.get('message_count', 0)} 条文字消息",
    ]
    usage = summary.get("usage")
    if isinstance(usage, dict) and int(usage.get("total_tokens") or 0) > 0:
        prompt_t = int(usage.get("prompt_tokens") or 0)
        comp_t = int(usage.get("completion_tokens") or 0)
        detail = f"（输入 {prompt_t:,} / 输出 {comp_t:,}）" if (prompt_t or comp_t) else ""
        meta_parts.append(f"消耗 {int(usage['total_tokens']):,} Tokens{detail}")
    elapsed = summary.get("elapsed_seconds")
    if isinstance(elapsed, (int, float)) and elapsed > 0:
        meta_parts.append(f"耗时 {elapsed}s")

    lines = [
        f"# {summary.get('group_name', '')} 群聊总结",
        "",
        "> " + " · ".join(meta_parts),
        "",
        "## 核心摘要",
        "",
        summary.get("core_summary") or "暂无",
    ]
    sections = [
        ("主要话题", "topics", lambda x: f"**{x.get('title', '话题')}**：{x.get('summary', '')}"),
        ("关键结论", "decisions", lambda x: str(x.get("text", ""))),
        (
            "待办事项",
            "action_items",
            lambda x: f"{x.get('task', '')}（负责人：{x.get('owner', '未明确')}；截止：{x.get('deadline', '未明确')}）",
        ),
        (
            "重要链接/文件",
            "links_files",
            lambda x: f"{x.get('type', '内容')}：{x.get('value', '')}（{x.get('sender', '')} {x.get('time', '')}）",
        ),
        ("未解决问题", "open_questions", lambda x: str(x.get("question", ""))),
        ("活跃成员", "active_members", lambda x: f"{x.get('name', '')}：{x.get('contribution', '')}"),
    ]
    for title, key, formatter in sections:
        lines.extend(["", f"## {title}", ""])
        items = summary.get(key) or []
        if not items:
            lines.append("- 暂无")
            continue
        for item in items:
            if isinstance(item, dict):
                line = formatter(item)
                evidence = evidence_text(item.get("evidence", []))
            else:
                line = str(item)
                evidence = ""
            lines.append(f"- {line}" + (f"\n  - 依据：{evidence}" if evidence else ""))
    return "\n".join(lines).strip() + "\n"


def _safe_html_link(value: object) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    if raw.lower().startswith(("http://", "https://")) and not any(ch.isspace() for ch in raw):
        parsed = urllib.parse.urlsplit(raw)
        if parsed.scheme in {"http", "https"} and parsed.netloc:
            escaped = html.escape(raw, quote=True)
            return f'<a href="{escaped}" target="_blank" rel="noopener noreferrer">{escaped}</a>'
    return html.escape(raw, quote=True)


def summary_to_html(summary: Dict) -> str:
    """Render a self-contained, XSS-safe, print-ready DeepSeek-styled HTML summary report."""
    esc = lambda v: html.escape(str(v or ""), quote=True)

    def evidence_html(items) -> str:
        if not isinstance(items, list):
            return f'<div class="ev">依据：{esc(items)}</div>' if items else ""
        out = []
        for item in items:
            if isinstance(item, dict):
                out.append(
                    f'<div class="ev">依据：{esc(item.get("sender", "未知"))} · '
                    f'{esc(item.get("time", ""))}：“{esc(item.get("quote", ""))}”</div>'
                )
            elif item:
                out.append(f'<div class="ev">依据：{esc(item)}</div>')
        return "".join(out)

    meta_parts = [
        f"时间：{esc(summary.get('start', ''))} 至 {esc(summary.get('end', ''))}",
        f"{int(summary.get('message_count') or 0):,} 条文字消息",
    ]
    usage = summary.get("usage")
    if isinstance(usage, dict) and int(usage.get("total_tokens") or 0) > 0:
        prompt_t = int(usage.get("prompt_tokens") or 0)
        comp_t = int(usage.get("completion_tokens") or 0)
        detail = f"（输入 {prompt_t:,} / 输出 {comp_t:,}）" if (prompt_t or comp_t) else ""
        meta_parts.append(f"消耗 {int(usage['total_tokens']):,} Tokens{detail}")
    elapsed = summary.get("elapsed_seconds")
    if isinstance(elapsed, (int, float)) and elapsed > 0:
        meta_parts.append(f"耗时 {elapsed}s")

    sections_spec = [
        ("主要话题", "topics", lambda x: f"<strong>{esc(x.get('title', '话题'))}</strong>：{esc(x.get('summary', ''))}"),
        ("关键结论", "decisions", lambda x: esc(x.get("text", ""))),
        (
            "待办事项",
            "action_items",
            lambda x: (
                f"{esc(x.get('task', ''))}"
                f'<span class="pill">负责人：{esc(x.get("owner", "未明确"))}</span>'
                f'<span class="pill">截止：{esc(x.get("deadline", "未明确"))}</span>'
            ),
        ),
        (
            "重要链接/文件",
            "links_files",
            lambda x: (
                f"{esc(x.get('type', '内容'))}：{_safe_html_link(x.get('value', ''))}"
                f"（{esc(x.get('sender', ''))} {esc(x.get('time', ''))}）"
            ),
        ),
        ("未解决问题", "open_questions", lambda x: esc(x.get("question", ""))),
        ("活跃成员", "active_members", lambda x: f"<strong>{esc(x.get('name', ''))}</strong>：{esc(x.get('contribution', ''))}"),
    ]

    section_blocks = []
    for title, key, formatter in sections_spec:
        items = summary.get(key) or []
        if not items:
            body = '<p class="muted">暂无</p>'
        else:
            li_parts = []
            for item in items:
                if isinstance(item, dict):
                    li_parts.append(f"<li>{formatter(item)}{evidence_html(item.get('evidence', []))}</li>")
                else:
                    li_parts.append(f"<li>{esc(item)}</li>")
            body = f"<ul>{''.join(li_parts)}</ul>"
        section_blocks.append(f"<section><h2>{esc(title)}</h2>{body}</section>")

    group_title = esc(summary.get("group_name") or "群聊")
    core_summary = esc(summary.get("core_summary") or "暂无")
    meta_html = " · ".join(meta_parts)

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{group_title} 群聊总结</title>
<style>
  :root{{--bg:#f6f8fd;--card:#ffffff;--ink:#1b2234;--soft:#424e6b;--muted:#677494;--blue:#4d6bfe;--line:#e2e8f6;}}
  *{{box-sizing:border-box}}
  body{{margin:0;padding:28px 16px;background:var(--bg);color:var(--ink);font:14px/1.7 "Segoe UI","Microsoft YaHei UI",system-ui,sans-serif}}
  main{{max-width:860px;margin:auto;background:var(--card);border:1px solid var(--line);border-radius:20px;padding:28px 32px;box-shadow:0 12px 32px rgba(37,63,135,.07)}}
  header{{border-bottom:1px solid var(--line);padding-bottom:16px;margin-bottom:20px}}
  h1{{margin:0;font-size:22px;color:var(--blue)}}
  .meta{{margin:6px 0 0;font-size:12px;color:var(--muted)}}
  .hero{{padding:14px 18px;background:#f4f7fe;border:1px solid var(--line);border-left:4px solid var(--blue);border-radius:12px;margin:12px 0 22px;white-space:pre-wrap}}
  h2{{margin:20px 0 8px;font-size:15px;color:var(--blue)}}
  ul{{margin:6px 0;padding-left:20px}}
  li{{margin:8px 0}}
  .pill{{display:inline-block;margin-left:6px;padding:1px 8px;border-radius:999px;background:#eef2ff;color:#334899;font-size:12px}}
  .ev{{margin-top:4px;padding-left:10px;border-left:2px solid #cbd5f5;color:var(--muted);font-size:12px}}
  .muted{{color:var(--muted)}}
  a{{color:var(--blue);word-break:break-all}}
  @media print{{body{{background:#fff;padding:0}}main{{box-shadow:none;border:0;padding:0}}}}
</style>
</head>
<body>
<main>
  <header>
    <h1>{group_title} 群聊总结</h1>
    <p class="meta">{meta_html}</p>
  </header>
  <section>
    <h2>核心摘要</h2>
    <div class="hero">{core_summary}</div>
  </section>
  {"".join(section_blocks)}
</main>
</body>
</html>
"""
