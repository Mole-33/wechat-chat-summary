"""Token-aware concurrent map / hierarchical reduce summarization with a fixed Chinese schema."""

from __future__ import annotations

import concurrent.futures
import json
import re
import threading
from datetime import datetime
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from core.ai_client import CompatibleAIClient
from core.models import ChatMessage


CHUNK_TOKEN_LIMIT = 12_000
DEFAULT_MAX_WORKERS = 3
MAX_ALLOWED_WORKERS = 8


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
    chinese = len(re.findall(r"[\u3400-\u9fff]", text))
    other = max(0, len(text) - chinese)
    return max(1, int(chinese * 1.15 + other / 3.8))


def format_message(message: ChatMessage) -> str:
    clean = message.content.replace("\x00", "").strip()
    return f"[{message.timestamp:%Y-%m-%d %H:%M:%S}] {message.sender_nickname}: {clean}"


def chunk_messages(messages: Iterable[ChatMessage], limit: int = CHUNK_TOKEN_LIMIT) -> List[str]:
    safe_limit = max(1, int(limit or CHUNK_TOKEN_LIMIT))
    chunks: List[str] = []
    current: List[str] = []
    current_tokens = 0
    for message in messages:
        line = format_message(message)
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
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S | re.I).strip()
    text = re.sub(r"<think>.*$", "", text, flags=re.S | re.I).strip()
    return text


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
        if key != "core_summary" and not isinstance(defaults[key], list):
            defaults[key] = []
    return defaults


def _try_parse_json(content: str) -> Tuple[Dict, bool]:
    cleaned = _strip_reasoning_blocks(content)
    text = cleaned
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S)
    if fenced:
        text = fenced.group(1)
    if not text.startswith("{"):
        match = re.search(r"\{.*\}", text, re.S)
        if match:
            text = match.group(0)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return _normalize_summary_dict(None, fallback_text=cleaned), False
    if not isinstance(parsed, dict):
        return _normalize_summary_dict(None, fallback_text=cleaned), False
    return _normalize_summary_dict(parsed), True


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


def _call_and_parse(
    client: CompatibleAIClient,
    user_prompt: str,
    usage_totals: Dict[str, int],
    usage_lock: threading.Lock,
) -> Dict:
    response = client.chat(SYSTEM_PROMPT, user_prompt)
    with usage_lock:
        _accumulate_usage(usage_totals, response.get("usage"))
    content = str(response.get("content") or "")
    parsed, ok = _try_parse_json(content)
    if ok:
        return parsed
    cleaned = _strip_reasoning_blocks(content)
    if not cleaned:
        return parsed
    repair_prompt = (
        "上一次输出未能解析为合法 JSON。请仅将以下内容修复并转换为符合要求的合法 JSON，"
        "不得新增事实，不要包含解释或 Markdown 代码围栏。\n"
        f"{SCHEMA_INSTRUCTION}\n\n待修复内容：\n{cleaned}"
    )
    repair_resp = client.chat(SYSTEM_PROMPT, repair_prompt)
    with usage_lock:
        _accumulate_usage(usage_totals, repair_resp.get("usage"))
    repaired, _ = _try_parse_json(str(repair_resp.get("content") or ""))
    return repaired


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
) -> Dict:
    if not messages:
        raise ValueError("所选时间范围内没有文字消息")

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

    chunks = chunk_messages(messages, limit=effective_chunk_limit)
    total_chunks = len(chunks)
    total_calls = total_chunks + (1 if total_chunks > 1 else 0)
    completed_calls = 0

    progress_lock = threading.Lock()
    usage_lock = threading.Lock()
    usage_totals = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "api_calls": 0}

    def emit_progress(step: int, total: int, text: str) -> None:
        if progress:
            progress(min(step, total), total, text)

    def summarize_chunk(index: int, chunk: str) -> Tuple[int, Dict]:
        nonlocal completed_calls
        with progress_lock:
            emit_progress(completed_calls, total_calls, f"正在调用 AI 总结第 {index}/{total_chunks} 段")
        prompt = (
            f"群聊：{group_name}\n时间范围：{start:%Y-%m-%d %H:%M:%S} 至 {end:%Y-%m-%d %H:%M:%S}\n"
            f"这是第 {index}/{total_chunks} 段消息。\n{SCHEMA_INSTRUCTION}\n\n消息：\n{chunk}"
        )
        parsed = _call_and_parse(client, prompt, usage_totals, usage_lock)
        with progress_lock:
            completed_calls += 1
            emit_progress(completed_calls, total_calls, f"已完成第 {index}/{total_chunks} 段")
        return index - 1, parsed

    partials: List[Optional[Dict]] = [None] * total_chunks
    if total_chunks == 1 or workers == 1:
        for index, chunk in enumerate(chunks, 1):
            slot, parsed = summarize_chunk(index, chunk)
            partials[slot] = parsed
    else:
        pool_size = min(workers, total_chunks)
        with concurrent.futures.ThreadPoolExecutor(max_workers=pool_size) as executor:
            futures = [
                executor.submit(summarize_chunk, index, chunk)
                for index, chunk in enumerate(chunks, 1)
            ]
            try:
                for future in concurrent.futures.as_completed(futures):
                    slot, parsed = future.result()
                    partials[slot] = parsed
            except Exception:
                for pending in futures:
                    pending.cancel()
                raise

    current_level: List[Dict] = [item for item in partials if item is not None]

    # Hierarchical reduce: keep every merge payload within effective_merge_limit.
    round_num = 0
    while len(current_level) > 1:
        round_num += 1
        batches = _group_partials_by_token_limit(current_level, effective_merge_limit)
        if round_num == 1:
            est_reduce = _estimate_reduce_calls(len(current_level), batches)
            total_calls = max(total_calls, completed_calls + est_reduce)
        else:
            round_calls = sum(1 for b in batches if len(b) > 1)
            total_calls = max(total_calls, completed_calls + round_calls)

        is_final_merge = len(batches) == 1

        def merge_batch(batch_index: int, batch: List[Dict]) -> Tuple[int, Dict]:
            nonlocal completed_calls
            if len(batch) == 1:
                return batch_index, batch[0]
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
            merged = _call_and_parse(client, merge_prompt, usage_totals, usage_lock)
            done_label = (
                "分段总结合并完成"
                if is_final_merge
                else f"已完成第 {round_num} 轮分层合并（第 {batch_index + 1}/{len(batches)} 组）"
            )
            with progress_lock:
                completed_calls += 1
                emit_progress(completed_calls, total_calls, done_label)
            return batch_index, merged

        next_level: List[Optional[Dict]] = [None] * len(batches)
        mergeable_count = sum(1 for b in batches if len(b) > 1)
        if mergeable_count <= 1 or workers == 1:
            for idx, batch in enumerate(batches):
                slot, merged = merge_batch(idx, batch)
                next_level[slot] = merged
        else:
            pool_size = min(workers, mergeable_count)
            with concurrent.futures.ThreadPoolExecutor(max_workers=pool_size) as executor:
                futures = [
                    executor.submit(merge_batch, idx, batch)
                    for idx, batch in enumerate(batches)
                ]
                try:
                    for future in concurrent.futures.as_completed(futures):
                        slot, merged = future.result()
                        next_level[slot] = merged
                except Exception:
                    for pending in futures:
                        pending.cancel()
                    raise

        current_level = [item for item in next_level if item is not None]

    result = current_level[0]
    result["group_name"] = group_name
    result["start"] = start.isoformat(sep=" ", timespec="seconds")
    result["end"] = end.isoformat(sep=" ", timespec="seconds")
    result["message_count"] = len(messages)
    result["chunk_count"] = total_chunks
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

    lines = [
        f"# {summary.get('group_name', '')} 群聊总结",
        "",
        f"> 时间：{summary.get('start', '')} 至 {summary.get('end', '')} · {summary.get('message_count', 0)} 条文字消息",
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
