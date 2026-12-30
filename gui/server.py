"""Local-only HTTP API and static dashboard server."""

from __future__ import annotations

import concurrent.futures
import copy
import csv
import ctypes
import gzip
import hashlib
import heapq
import hmac
import io
import json
import logging
import mimetypes
mimetypes.add_type("image/webp", ".webp")
import os
import re
import secrets
import socket
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
from contextlib import contextmanager
from datetime import date, datetime, time as dt_time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional

from config import APP_NAME, APP_VERSION, DEFAULT_CONFIG, LOGS_DIR, REPORTS_DIR
try:
    from config import ensure_app_dirs
except ImportError:  # pragma: no cover
    def ensure_app_dirs() -> None:
        pass
from core.ai_client import APIClientCancelledError, APIClientError, CompatibleAIClient
from core.autostart import autostart_status, set_autostart
from core.notifications import notify
from core.secure_settings import SettingsStore
from core.stats_engine import StatsEngine, extract_hot_words, extract_interactions
from core.storage import StorageManager
from core.summarizer import (
    SUMMARY_TEMPLATES,
    SummaryCancelledError,
    _strip_reasoning_blocks,
    anonymize_summary,
    ask_group_messages,
    combine_group_summaries,
    compute_summary_fingerprint,
    extract_shared_resources,
    filter_messages_by_keyword,
    filter_noise_messages,
    list_summary_templates,
    parse_pasted_chat_text,
    resolve_template_meta,
    summaries_to_html,
    summarize_messages,
    summary_to_html,
    summary_to_markdown,
    summary_to_obsidian_markdown,
    summary_to_wechat_text,
)
from core.webhook import WEBHOOK_KINDS, WebhookError, send_webhook
from listeners.wechat4_reader import WeChat4Reader, _ShardRWLock

try:
    from core.ai_client import _allows_empty_api_key
except ImportError:  # pragma: no cover - backwards compatibility with older ai_client
    def _allows_empty_api_key(_profile: Dict[str, Any], _url: str) -> bool:
        return False


LOGGER = logging.getLogger("wechat_ai_summary")
SESSION_COOKIE_NAME = "wechat_ai_session"
_SENSITIVE_SCRUB_PATTERNS = (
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


def _scrub_sensitive_text(value: object) -> str:
    """Redact secrets, webhook tokens, proxy passwords, and local user profile paths from API/diagnostics output."""
    text = str(value or "")
    for pattern, repl in _SENSITIVE_SCRUB_PATTERNS:
        text = pattern.sub(repl, text)
    return text
SESSION_HEADER_NAME = "X-Session-Token"
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
_PUBLIC_API_PATHS = {"/api/heartbeat"}


if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
    STATIC_DIR = (Path(sys._MEIPASS) / "gui" / "static").resolve()
else:
    STATIC_DIR = (Path(__file__).resolve().parent / "static").resolve()

_STATIC_COMPRESSIBLE_MIMES = frozenset({
    "text/html", "text/css", "text/javascript", "text/plain",
    "application/javascript", "application/x-javascript",
    "application/json", "image/svg+xml",
})
_STATIC_CACHE_LOCK = threading.Lock()
_STATIC_ASSET_CACHE: Dict[str, tuple[int, int, str, str, bytes, Optional[bytes]]] = {}


def _load_static_asset_cached(file_path: Path) -> tuple[str, str, bytes, Optional[bytes]]:
    """Cache static dashboard files + pre-compressed gzip bytes in RAM keyed by (mtime_ns, size)."""
    stat = file_path.stat()
    key = str(file_path)
    mtime_ns, size = stat.st_mtime_ns, stat.st_size
    with _STATIC_CACHE_LOCK:
        cached = _STATIC_ASSET_CACHE.get(key)
        if cached is not None and cached[0] == mtime_ns and cached[1] == size:
            return cached[2], cached[3], cached[4], cached[5]
    etag = f'W/"{mtime_ns:x}-{size:x}"'
    mime = mimetypes.guess_type(key)[0] or "application/octet-stream"
    content_type = (
        f"{mime}; charset=utf-8"
        if mime.startswith("text/") or mime in _STATIC_COMPRESSIBLE_MIMES
        else mime
    )
    raw = file_path.read_bytes()
    gz = (
        gzip.compress(raw, compresslevel=6)
        if (len(raw) >= 1024 and (mime.startswith("text/") or mime in _STATIC_COMPRESSIBLE_MIMES))
        else None
    )
    with _STATIC_CACHE_LOCK:
        if len(_STATIC_ASSET_CACHE) >= 64:
            _STATIC_ASSET_CACHE.clear()
        _STATIC_ASSET_CACHE[key] = (mtime_ns, size, etag, content_type, raw, gz)
    return etag, content_type, raw, gz


def _parse_datetime(value: str, field: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        raise ValueError(f"{field}格式无效") from None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone().replace(tzinfo=None)
    return parsed


def _sanitize_filename_part(value: str, fallback: str = "群聊") -> str:
    cleaned = re.sub(r'[\x00-\x1f\\/:*?"<>|]+', "_", str(value or "").strip())
    cleaned = cleaned.strip(" ._")
    return cleaned[:48] or fallback


def _fast_dt_str(ts: datetime) -> str:
    """Zero-strftime YYYY-MM-DD HH:MM:SS formatter (~4x faster on 50K+ message exports)."""
    return f"{ts.year:04d}-{ts.month:02d}-{ts.day:02d} {ts.hour:02d}:{ts.minute:02d}:{ts.second:02d}"


def _markdown_to_plain_text(text: str) -> str:
    """Strip common Markdown formatting for clean .txt export."""
    plain = re.sub(r"(?m)^#{1,6}\s+", "", text)
    plain = re.sub(r"(?m)^>\s?", "", plain)
    plain = re.sub(r"\*\*(.+?)\*\*", r"\1", plain)
    plain = re.sub(r"`([^`]+)`", r"\1", plain)
    return plain


def _parse_watch_keywords(raw: Any) -> List[str]:
    """Normalize comma/semicolon/newline-separated watch keywords into a clean unique list."""
    if isinstance(raw, list):
        candidates = [str(item or "") for item in raw]
    else:
        candidates = re.split(r"[,，;；\r\n]+", str(raw or ""))
    seen: set = set()
    cleaned: List[str] = []
    for item in candidates:
        term = item.replace("\x00", "").strip()[:40]
        if not term:
            continue
        key = term.casefold()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(term)
        if len(cleaned) >= 30:
            break
    return cleaned


def _match_watch_keywords(sender: str, content: str, keywords: List[str]) -> List[str]:
    if not keywords:
        return []
    haystack = f"{sender or ''}\n{content or ''}".casefold()
    return [kw for kw in keywords if kw and kw.casefold() in haystack]


_LOCAL_LLM_PROBES = (
    ("Ollama (本机)", "http://127.0.0.1:11434/v1"),
    ("LM Studio (本机)", "http://127.0.0.1:1234/v1"),
    ("vLLM / LocalAI (本机)", "http://127.0.0.1:8000/v1"),
)


def discover_local_llms(timeout: float = 1.2) -> List[Dict[str, Any]]:
    """Fast loopback probe for locally running OpenAI-compatible LLM servers (Ollama/LM Studio/vLLM)."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _probe(entry: tuple[str, str]) -> Optional[Dict[str, Any]]:
        name, base_url = entry
        req = urllib.request.Request(
            f"{base_url}/models",
            method="GET",
            headers={"Accept": "application/json", "User-Agent": f"WeChatAISummary/{APP_VERSION}"},
        )
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read(262_144).decode("utf-8", errors="replace")
            parsed = json.loads(raw)
            raw_models = parsed.get("data") if isinstance(parsed, dict) else []
            models = [
                str(m.get("id")).strip()
                for m in (raw_models if isinstance(raw_models, list) else [])
                if isinstance(m, dict) and str(m.get("id") or "").strip()
            ]
            if not models and ":11434/" in base_url:
                raise ValueError("fallback to ollama /api/tags")
            return {"name": name, "base_url": base_url, "models": models[:50]}
        except Exception:
            if ":11434/" in base_url:
                try:
                    tag_req = urllib.request.Request(
                        "http://127.0.0.1:11434/api/tags",
                        method="GET",
                        headers={"Accept": "application/json", "User-Agent": f"WeChatAISummary/{APP_VERSION}"},
                    )
                    with opener.open(tag_req, timeout=timeout) as resp:
                        raw = resp.read(262_144).decode("utf-8", errors="replace")
                    parsed = json.loads(raw)
                    raw_models = parsed.get("models") if isinstance(parsed, dict) else []
                    models = [
                        str(m.get("name")).strip()
                        for m in (raw_models if isinstance(raw_models, list) else [])
                        if isinstance(m, dict) and str(m.get("name") or "").strip()
                    ]
                    return {"name": name, "base_url": base_url, "models": models[:50]}
                except Exception:
                    return None
            return None

    found: List[Dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(_LOCAL_LLM_PROBES)) as pool:
        for res in pool.map(_probe, _LOCAL_LLM_PROBES):
            if res is not None:
                found.append(res)
    return found


def _parse_host_header(host_header: str) -> tuple[str, Optional[int]]:
    raw = str(host_header or "").strip().lower()
    if not raw or "/" in raw or "@" in raw or " " in raw:
        return "", None
    parsed = urllib.parse.urlsplit(f"http://{raw}")
    try:
        port = parsed.port
    except ValueError:
        return "", None
    return (parsed.hostname or "").lower(), port


def _is_allowed_loopback_origin(origin: str, server_port: int) -> bool:
    raw = str(origin or "").strip()
    if not raw or raw.lower() == "null":
        return False
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme != "http":
        return False
    hostname = (parsed.hostname or "").lower()
    if hostname not in _LOOPBACK_HOSTS:
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    return port == server_port


def _summary_json(summary, self_nickname: str = "", self_wxid: str = "") -> Dict[str, Any]:
    if summary is None:
        return {}
    self_member_key = (
        hashlib.sha256(f"id:{self_wxid.strip()}".encode("utf-8")).hexdigest()
        if str(self_wxid or "").strip()
        else ""
    )
    members = list(summary.member_stats or [])
    earliest_time = min((m.first_msg_time for m in members if m.first_msg_time), default="")
    latest_night_time = max(
        (m.last_msg_time for m in members if m.last_msg_time and m.last_msg_time >= "22:00:00"),
        default="",
    )
    long_writer_candidates = [m for m in members if m.message_count >= 3 and m.avg_words_per_msg >= 15]
    top_avg_words = max((m.avg_words_per_msg for m in long_writer_candidates), default=0.0)

    leaderboard = []
    for item in members:
        badges: List[str] = []
        if item.rank == 1 and item.message_count >= 3:
            badges.append("话痨冠军")
        if top_avg_words > 0 and item.message_count >= 3 and item.avg_words_per_msg == top_avg_words:
            badges.append("长文王")
        if earliest_time and item.first_msg_time == earliest_time and len(members) >= 2:
            badges.append("早起")
        if latest_night_time and item.last_msg_time == latest_night_time:
            badges.append("夜猫子")
        leaderboard.append({
            "rank": item.rank,
            "nickname": item.nickname,
            "count": item.message_count,
            "ratio": round(item.ratio * 100, 1),
            "words": item.total_words,
            "avg_words": item.avg_words_per_msg,
            "first_time": item.first_msg_time or "",
            "last_time": item.last_msg_time or "",
            "badges": badges,
            "is_self": bool(
                (self_member_key and item.member_key == self_member_key)
                or (not self_member_key and self_nickname and item.nickname == self_nickname)
            ),
        })
    return {
        "group_name": summary.group_name,
        "date": summary.date_str,
        "total_messages": summary.total_messages,
        "total_members": summary.total_members_spoke,
        "total_words": summary.total_words,
        "peak_hour": summary.peak_hour,
        "peak_hour_count": summary.peak_hour_count,
        "leaderboard": leaderboard,
        "hourly_distribution": [summary.hourly_distribution.get(hour, 0) for hour in range(24)],
    }


class GUIStateManager:
    def __init__(self, *, start_scheduler: bool = False):
        ensure_app_dirs()
        self.settings = SettingsStore()
        self.storage = StorageManager()
        self._reporter = None
        self.engine = StatsEngine(filter_system_messages=True)
        self.reader = WeChat4Reader()
        self.account_info: Dict[str, Any] = {}
        self.groups: Dict[str, Dict[str, Any]] = {}
        self.live_messages: List[Dict[str, Any]] = []
        self.live_version = 0
        self.monitor_watermarks: Dict[str, int] = {}
        self.monitor_failures: Dict[str, int] = {}
        self.monitor_retry_after: Dict[str, float] = {}
        self._watch_last_notified: Dict[tuple[str, str], float] = {}
        self.monitor_error = ""
        self.is_monitoring = False
        self._exit_event = threading.Event()
        self.startup_state = "idle"
        self.startup_message = ""
        self._startup_restore_started = False
        self._startup_restore_thread: Optional[threading.Thread] = None
        self._connecting = False
        self._conn_generation = 0
        self._stop_monitor = threading.Event()
        self._stop_scheduler = threading.Event()
        self._monitor_thread: Optional[threading.Thread] = None
        self._lock = threading.RLock()
        self._db_lock = threading.RLock()
        self._db_rwlock = _ShardRWLock()
        self.summary_jobs: Dict[str, Dict[str, Any]] = {}
        self._summary_cancel_events: Dict[str, threading.Event] = {}
        self._summary_job_lock = threading.RLock()
        self._current_summary_job_id = ""
        self._updater = None
        self._scheduler_thread: Optional[threading.Thread] = None
        if start_scheduler:
            self.ensure_scheduler_started()

    @contextmanager
    def _db_read_guard(self):
        """Acquire shared reader access to self.reader (concurrent reads allowed; exclusive with connect/close)."""
        rw = getattr(self, "_db_rwlock", None)
        if rw is not None:
            rw.acquire_read()
            try:
                yield
            finally:
                rw.release_read()
            return
        with self._db_lock:
            yield

    @contextmanager
    def _db_write_guard(self):
        """Acquire exclusive lifecycle access to self.reader for connect/close."""
        rw = getattr(self, "_db_rwlock", None)
        if rw is not None:
            rw.acquire_write()
            try:
                yield
            finally:
                rw.release_write()
            return
        with self._db_lock:
            yield

    @property
    def reporter(self):
        rep = getattr(self, "_reporter", None)
        if rep is None:
            from core.reporter import ReportGenerator
            rep = ReportGenerator()
            self._reporter = rep
        return rep

    @reporter.setter
    def reporter(self, value) -> None:
        self._reporter = value

    @property
    def updater(self):
        upd = getattr(self, "_updater", None)
        if upd is None:
            from core.updater import UpdateManager
            upd = UpdateManager(proxy_provider=self.settings.proxy_config)
            self._updater = upd
        return upd

    @updater.setter
    def updater(self, value) -> None:
        self._updater = value

    def ensure_scheduler_started(self) -> None:
        with self._lock:
            if self._scheduler_thread is not None and self._scheduler_thread.is_alive():
                return
            self._scheduler_thread = threading.Thread(target=self._scheduler_loop, daemon=True)
            self._scheduler_thread.start()

    def status(self) -> Dict[str, Any]:
        selected = self.settings.get("selected_groups", [])
        with self._lock:
            live_count = len(self.live_messages)
            account = dict(self.account_info)
            is_monitoring = self.is_monitoring
            monitor_error = self.monitor_error
        return {
            "app_name": APP_NAME,
            "version": APP_VERSION,
            "wechat_running": self.reader.is_wechat_running(),
            "connected": self.reader.connected,
            "connecting": bool(getattr(self, "_connecting", False)),
            "account": account,
            "is_monitoring": is_monitoring,
            "monitor_error": _scrub_sensitive_text(monitor_error),
            "startup_state": self.startup_state,
            "startup_message": _scrub_sensitive_text(self.startup_message),
            "selected_groups": selected,
            "live_message_count": live_count,
            "schedule_enabled": bool(self.settings.get("schedule_enabled", False)),
            "active_summary_job_id": self.active_summary_job_id(),
            "latest_summary_job_id": self.latest_summary_job_id(),
        }

    @property
    def should_exit(self) -> bool:
        ev = getattr(self, "_exit_event", None)
        if ev is not None:
            return ev.is_set()
        return bool(self.__dict__.get("_should_exit_fallback", False))

    @should_exit.setter
    def should_exit(self, value: bool) -> None:
        ev = getattr(self, "_exit_event", None)
        if ev is None:
            ev = threading.Event()
            self._exit_event = ev
        if value:
            ev.set()
        else:
            ev.clear()

    def wait_for_exit(self, timeout: Optional[float] = None) -> bool:
        """Block efficiently until shutdown is requested (eliminates 2Hz busy-sleep wakeups)."""
        ev = getattr(self, "_exit_event", None)
        if ev is None:
            return False
        return ev.wait(timeout)

    def _ensure_summary_job_state(self) -> None:
        if not hasattr(self, "summary_jobs"):
            self.summary_jobs = {}
        if not hasattr(self, "_summary_cancel_events"):
            self._summary_cancel_events = {}
        if not hasattr(self, "_summary_job_lock"):
            self._summary_job_lock = threading.RLock()
        if not hasattr(self, "_current_summary_job_id"):
            self._current_summary_job_id = ""
        if not hasattr(self, "_chunk_checkpoint_cache"):
            self._chunk_checkpoint_cache: Dict[str, Dict] = {}
        if not hasattr(self, "_chunk_checkpoint_lock"):
            self._chunk_checkpoint_lock = threading.Lock()
        if not hasattr(self, "_summary_dedup_cache"):
            self._summary_dedup_cache: Dict[str, Dict[str, Any]] = {}
        if not hasattr(self, "_preflight_ok_cache"):
            self._preflight_ok_cache: Dict[str, float] = {}

    def get_summary_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        self._ensure_summary_job_state()
        with self._summary_job_lock:
            job = self.summary_jobs.get(job_id)
            if job is None:
                return None
            # Each job["results"][gid] entry is replaced atomically and never mutated in place;
            # strip _-prefixed internal keys and shallow-copy top-level containers cleanly.
            snap = {k: v for k, v in job.items() if not str(k).startswith("_")}
            snap["results"] = dict(job.get("results") or {})
            snap["errors"] = dict(job.get("errors") or {})
            snap["group_names"] = list(job.get("group_names") or [])
            return snap

    def get_summary_job_status(self, job_id: str) -> Optional[Dict[str, Any]]:
        """Lightweight status-only snapshot for scheduler polling without copying summary payloads."""
        self._ensure_summary_job_state()
        with self._summary_job_lock:
            job = self.summary_jobs.get(job_id)
            if job is None:
                return None
            return {
                "status": job.get("status"),
                "errors": dict(job.get("errors") or {}),
            }

    def get_summary_result(self, job_id: str, group_id: str) -> Optional[Dict[str, Any]]:
        self._ensure_summary_job_state()
        with self._summary_job_lock:
            job = self.summary_jobs.get(job_id)
            if not job:
                return None
            result = job.get("results", {}).get(group_id)
            return copy.deepcopy(result) if result is not None else None

    def active_summary_job_id(self) -> str:
        self._ensure_summary_job_state()
        with self._summary_job_lock:
            job = self.summary_jobs.get(self._current_summary_job_id)
            if job and job.get("status") in {"queued", "running", "cancelling"}:
                return self._current_summary_job_id
            self._current_summary_job_id = ""
            return ""

    def latest_summary_job_id(self) -> str:
        self._ensure_summary_job_state()
        with self._summary_job_lock:
            if not self.summary_jobs:
                return ""
            return max(
                self.summary_jobs,
                key=lambda job_id: self.summary_jobs[job_id].get("created_at") or "",
            )

    def list_summary_jobs(self) -> List[Dict[str, Any]]:
        """Return privacy-safe metadata for in-memory summary jobs from this session."""
        self._ensure_summary_job_state()
        with self._summary_job_lock:
            items = []
            for job in self.summary_jobs.values():
                group_names = list(job.get("group_names") or [])
                if not group_names:
                    for item in (job.get("results") or {}).values():
                        name = (item.get("summary") or {}).get("group_name")
                        if name:
                            group_names.append(str(name))
                items.append({
                    "id": job.get("id", ""),
                    "status": job.get("status", ""),
                    "progress": job.get("progress", 0),
                    "message": job.get("message", ""),
                    "created_at": job.get("created_at", ""),
                    "finished_at": job.get("finished_at", ""),
                    "automatic": bool(job.get("automatic", False)),
                    "group_names": group_names,
                    "result_count": len(job.get("results") or {}),
                    "error_count": len(job.get("errors") or {}),
                })
            items.sort(key=lambda item: item.get("created_at") or "", reverse=True)
            return items

    def _prune_summary_jobs(self, keep: int = 20) -> None:
        finished = sorted(
            (
                job_id for job_id, job in self.summary_jobs.items()
                if job.get("status") not in {"queued", "running", "cancelling"}
            ),
            key=lambda job_id: self.summary_jobs[job_id].get("finished_at")
            or self.summary_jobs[job_id].get("created_at") or "",
        )
        while len(self.summary_jobs) >= keep and finished:
            removed_id = finished.pop(0)
            self.summary_jobs.pop(removed_id, None)
            self._summary_cancel_events.pop(removed_id, None)

    def cancel_summary_job(self, job_id: str = "") -> Dict[str, Any]:
        """Request cooperative cancellation of the active or specified summary job."""
        self._ensure_summary_job_state()
        with self._summary_job_lock:
            target_id = str(job_id or "").strip() or self._current_summary_job_id
            job = self.summary_jobs.get(target_id) if target_id else None
            if not job or job.get("status") not in {"queued", "running", "cancelling"}:
                return {"success": False, "message": "当前没有正在运行的总结任务"}
            event = self._summary_cancel_events.get(target_id)
            if event is not None:
                event.set()
            job["status"] = "cancelling"
            job["message"] = "正在取消总结任务…"
            return {"success": True, "job_id": target_id, "message": "已发送取消请求"}

    def restore_saved_session_async(self) -> bool:
        """Reconnect the saved account and resume live reads once per launch."""
        account = str(self.settings.get("selected_account", "") or "").strip()
        selected = list(self.settings.get("selected_groups", []) or [])
        if not account or not selected:
            self.startup_state = "idle"
            self.startup_message = ""
            return False
        with self._lock:
            if self._startup_restore_started:
                return False
            self._startup_restore_started = True
            self.startup_state = "connecting"
            self.startup_message = "正在自动连接微信并开启实时读取"
            self._startup_restore_thread = threading.Thread(
                target=self._restore_saved_session_worker,
                args=(account, selected),
                daemon=True,
            )
            self._startup_restore_thread.start()
        return True

    def _restore_saved_session_worker(self, account: str, selected: List[Dict[str, str]]) -> None:
        try:
            if self.should_exit:
                return
            try:
                self.connect(account, auto_start_monitor=False)
            except TypeError:
                self.connect(account)
            conn_gen = getattr(self, "_conn_generation", 0)
            available = {
                item["id"]: {"id": item["id"], "name": item["name"]}
                for item in self.groups.values()
                if item.get("id")
            }
            restored = [available[item.get("id")] for item in selected if item.get("id") in available]
            if not restored:
                raise RuntimeError("上次选择的群聊已不存在，请重新选择群聊")
            if restored != selected:
                self.settings.set("selected_groups", restored)
            reader = getattr(self, "reader", None)
            if (
                self.should_exit
                or getattr(self, "_conn_generation", 0) != conn_gen
                or (reader is not None and not getattr(reader, "connected", True))
            ):
                return
            self.startup_state = "starting_monitor"
            self.startup_message = "已连接微信，正在初始化实时读取"
            result = self.start_monitoring()
            if self.should_exit or getattr(self, "_conn_generation", 0) != conn_gen:
                return
            self.startup_state = "monitoring"
            self.startup_message = result.get("message", "实时读取已自动开启")
        except Exception as exc:
            if self.should_exit:
                return
            self.startup_state = "error"
            self.startup_message = f"自动开启实时读取失败：{exc}"

    def _schedule_auto_monitor_after_connect(self, conn_gen: int) -> bool:
        """Start live monitoring in the background right after connecting when groups are selected."""
        if getattr(self, "should_exit", False) or getattr(self, "is_monitoring", False):
            return False
        reader = getattr(self, "reader", None)
        if reader is None or not getattr(reader, "connected", False):
            return False
        settings = getattr(self, "settings", None)
        if settings is None or not callable(getattr(settings, "get", None)):
            return False
        selected = list(settings.get("selected_groups", []) or [])
        if not selected:
            return False
        available = {
            item["id"]: {"id": item["id"], "name": item["name"]}
            for item in getattr(self, "groups", {}).values()
            if isinstance(item, dict) and item.get("id")
        }
        restored = [available[item.get("id")] for item in selected if item.get("id") in available]
        if not restored:
            return False
        if restored != selected and callable(getattr(settings, "set", None)):
            settings.set("selected_groups", restored)
        self.startup_state = "starting_monitor"
        self.startup_message = "已连接微信，正在自动开启实时读取"

        def _worker() -> None:
            try:
                if (
                    getattr(self, "should_exit", False)
                    or getattr(self, "_conn_generation", 0) != conn_gen
                    or getattr(self, "is_monitoring", False)
                    or not getattr(self.reader, "connected", False)
                ):
                    return
                result = self.start_monitoring()
                if (
                    not getattr(self, "should_exit", False)
                    and getattr(self, "_conn_generation", 0) == conn_gen
                ):
                    self.startup_state = "monitoring"
                    self.startup_message = result.get("message", "实时读取已自动开启")
            except Exception as exc:
                LOGGER.warning("连接后自动开启实时读取失败：%s", exc)
                if (
                    not getattr(self, "should_exit", False)
                    and getattr(self, "_conn_generation", 0) == conn_gen
                ):
                    self.startup_state = "error"
                    self.startup_message = f"自动开启实时读取失败：{exc}"

        threading.Thread(target=_worker, name="wx-auto-monitor", daemon=True).start()
        return True

    def _get_lifecycle_lock(self) -> threading.RLock:
        lck = getattr(self, "_lifecycle_lock", None)
        if lck is None:
            lck = threading.RLock()
            self._lifecycle_lock = lck
        return lck

    def connect(self, account: str, *, auto_start_monitor: bool = True) -> Dict[str, Any]:
        if not str(account or "").strip():
            raise ValueError("请选择微信账号")
        with self._get_lifecycle_lock():
            self.stop_monitoring()
            lock = getattr(self, "_lock", None)
            if lock is not None:
                with lock:
                    conn_gen = getattr(self, "_conn_generation", 0) + 1
                    self._conn_generation = conn_gen
                    self._connecting = True
                    monitor_thread = getattr(self, "_monitor_thread", None)
            else:
                conn_gen = getattr(self, "_conn_generation", 0) + 1
                self._conn_generation = conn_gen
                self._connecting = True
                monitor_thread = getattr(self, "_monitor_thread", None)
            if (
                monitor_thread is not None
                and monitor_thread is not threading.current_thread()
                and monitor_thread.is_alive()
            ):
                monitor_thread.join(timeout=1.5)
            try:
                settings_obj = getattr(self, "settings", None)
                inc_priv = bool(
                    settings_obj.get("include_private_chats", False)
                    if settings_obj is not None and callable(getattr(settings_obj, "get", None))
                    else False
                )
                with self._db_write_guard():
                    info = self.reader.connect(account)
                    try:
                        groups = self.reader.groups(include_private=inc_priv)
                    except TypeError:
                        groups = self.reader.groups()
                    if not groups:
                        raise RuntimeError(
                            "已读取账号数据库，但没有找到群聊。请确认微信中至少有一个群聊；"
                            "若群聊确实存在，请发送日志目录中的 app.log 以便继续兼容。"
                        )
            except Exception:
                if getattr(self, "_conn_generation", conn_gen) == conn_gen:
                    with self._db_write_guard():
                        self.reader.close()
                    if lock is not None:
                        with lock:
                            self.account_info = {}
                            self.groups = {}
                            self._connecting = False
                    else:
                        self.account_info = {}
                        self.groups = {}
                        self._connecting = False
                raise
            if getattr(self, "_conn_generation", conn_gen) != conn_gen or self.should_exit:
                with self._db_write_guard():
                    self.reader.close()
                raise RuntimeError("连接已被断开或新连接取代")
            prev_account = str((getattr(self, "account_info", None) or {}).get("account") or "")
            if lock is not None:
                with lock:
                    self.account_info = info
                    self.groups = {item["id"]: item for item in groups}
                    self._connecting = False
                    if prev_account and prev_account != str(info.get("account") or account):
                        self.live_messages.clear()
                        self.live_version = getattr(self, "live_version", 0) + 1
                        self.monitor_error = ""
                        for attr in ("monitor_watermarks", "monitor_failures", "monitor_retry_after", "_watch_last_notified"):
                            mapping = getattr(self, attr, None)
                            if isinstance(mapping, dict):
                                mapping.clear()
            else:
                self.account_info = info
                self.groups = {item["id"]: item for item in groups}
                self._connecting = False
            if prev_account and prev_account != str(info.get("account") or account):
                if hasattr(self, "_summary_job_lock") and hasattr(self, "_summary_dedup_cache"):
                    with self._summary_job_lock:
                        self._summary_dedup_cache.clear()
                if hasattr(self, "_chunk_checkpoint_lock") and hasattr(self, "_chunk_checkpoint_cache"):
                    with self._chunk_checkpoint_lock:
                        self._chunk_checkpoint_cache.clear()
            self.settings.set("selected_account", account)
            auto_monitor_started = False
            if auto_start_monitor:
                auto_monitor_started = self._schedule_auto_monitor_after_connect(conn_gen)
            return {
                "success": True,
                "account": info,
                "groups": groups,
                "auto_monitor_started": auto_monitor_started,
            }

    def disconnect(self) -> None:
        with self._get_lifecycle_lock():
            self.stop_monitoring()
            with self._lock:
                self._conn_generation = getattr(self, "_conn_generation", 0) + 1
                self._connecting = False
                monitor_thread = getattr(self, "_monitor_thread", None)
            if (
                monitor_thread is not None
                and monitor_thread is not threading.current_thread()
                and monitor_thread.is_alive()
            ):
                monitor_thread.join(timeout=1.5)
            with self._db_write_guard():
                close_fn = getattr(getattr(self, "reader", None), "close", None)
                if callable(close_fn):
                    close_fn()
            with self._lock:
                self.account_info = {}
                self.groups = {}
                self.live_messages.clear()
                self.live_version = getattr(self, "live_version", 0) + 1
                self.monitor_error = ""
                for attr in ("monitor_watermarks", "monitor_failures", "monitor_retry_after", "_watch_last_notified"):
                    mapping = getattr(self, attr, None)
                    if isinstance(mapping, dict):
                        mapping.clear()
            if hasattr(self, "_summary_job_lock") and hasattr(self, "_summary_dedup_cache"):
                with self._summary_job_lock:
                    self._summary_dedup_cache.clear()
            if hasattr(self, "_chunk_checkpoint_lock") and hasattr(self, "_chunk_checkpoint_cache"):
                with self._chunk_checkpoint_lock:
                    self._chunk_checkpoint_cache.clear()

    def select_groups(self, groups: List[Dict[str, str]]) -> None:
        clean = []
        for item in groups:
            group_id = str(item.get("id") or "")
            if group_id in self.groups:
                clean.append({"id": group_id, "name": self.groups[group_id]["name"]})
        if self.is_monitoring:
            selected_ids = {item["id"] for item in clean}
            with self._lock:
                existing_ids = set(self.monitor_watermarks.keys())
            new_ids = [item["id"] for item in clean if item["id"] not in existing_ids]
            new_watermarks: Dict[str, int] = {}
            if new_ids:
                with self._db_read_guard():
                    if getattr(self.reader, "connected", True):
                        for gid in new_ids:
                            new_watermarks[gid] = self.reader.latest_sequence(gid)
            with self._lock:
                if self.is_monitoring:
                    merged = {
                        group_id: seq for group_id, seq in self.monitor_watermarks.items()
                        if group_id in selected_ids
                    }
                    for gid, seq in new_watermarks.items():
                        merged.setdefault(gid, seq)
                    self.monitor_watermarks = merged
                self.monitor_retry_after = {
                    group_id: retry_at
                    for group_id, retry_at in getattr(self, "monitor_retry_after", {}).items()
                    if group_id in selected_ids
                }
                monitor_failures = getattr(self, "monitor_failures", None)
                if isinstance(monitor_failures, dict):
                    self.monitor_failures = {
                        group_id: count
                        for group_id, count in monitor_failures.items()
                        if group_id in selected_ids
                    }
                    if not self.monitor_failures:
                        self.monitor_error = ""
        self.settings.set("selected_groups", clean)
        if (
            clean
            and not getattr(self, "is_monitoring", False)
            and getattr(getattr(self, "reader", None), "connected", False)
        ):
            self._schedule_auto_monitor_after_connect(getattr(self, "_conn_generation", 0))

    def _group(self, group_id: str) -> Dict[str, Any]:
        item = self.groups.get(group_id)
        if item:
            return item
        for saved in self.settings.get("selected_groups", []):
            if saved.get("id") == group_id:
                return saved
        storage = getattr(self, "storage", None)
        if storage is not None:
            for stored in storage.get_all_groups():
                if stored.get("group_id") == group_id:
                    return {"id": stored["group_id"], "name": stored["group_name"]}
        raise ValueError("未找到所选群聊，请重新连接微信并选择群聊")

    def start_monitoring(self) -> Dict[str, Any]:
        if not self.reader.connected:
            raise RuntimeError("请先连接微信账号")
        selected = self.settings.get("selected_groups", [])
        if not selected:
            raise ValueError("请至少选择一个群聊")
        with self._db_read_guard():
            if not self.reader.connected:
                raise RuntimeError("请先连接微信账号")
            with self._lock:
                if self.is_monitoring:
                    return {"success": True, "message": "实时读取已在运行"}
            watermarks = {
                group["id"]: self.reader.latest_sequence(group["id"])
                for group in selected
            }
            with self._lock:
                if self.is_monitoring:
                    return {"success": True, "message": "实时读取已在运行"}
                self.monitor_watermarks = watermarks
                self.monitor_failures = {}
                self.monitor_retry_after = {}
                self.monitor_error = ""
                stop_event = threading.Event()
                self._stop_monitor = stop_event
                self.is_monitoring = True
                self._monitor_thread = threading.Thread(
                    target=self._monitor_loop, args=(stop_event,), daemon=True,
                )
                self._monitor_thread.start()
        return {"success": True, "message": f"已开始读取 {len(selected)} 个群的新文字消息"}

    def stop_monitoring(self) -> Dict[str, Any]:
        with self._lock:
            stop_ev = getattr(self, "_stop_monitor", None)
            if stop_ev is not None:
                stop_ev.set()
            self.is_monitoring = False
        return {"success": True, "message": "实时读取已停止"}

    def _monitor_failed(self, group_id: str, name: str, exc: Exception) -> None:
        with self._lock:
            failures = self.monitor_failures.get(group_id, 0) + 1
            self.monitor_failures[group_id] = failures
            retry_after = getattr(self, "monitor_retry_after", None)
            if retry_after is None:
                self.monitor_retry_after = {}
            # Database checkpoint/permission failures should not cause a tight
            # decrypt loop. Retry quickly once, then back off up to 30 seconds.
            delay = min(30.0, float(2 ** min(failures - 1, 5)))
            self.monitor_retry_after[group_id] = time.monotonic() + delay
            if failures >= 3:
                self.monitor_error = f"【{name}】连续读取失败：{exc}"
        if failures in {1, 3}:
            LOGGER.warning("实时读取【%s】连续失败 %s 次：%s", name, failures, exc)

    def _accept_monitor_batch(
        self, group_id: str, name: str, batch: Dict[str, Any],
        event: threading.Event,
    ) -> None:
        settings = getattr(self, "settings", None)
        watch_keywords: List[str] = []
        watch_desktop = True
        watch_webhook = False
        watch_cooldown = 60.0
        if settings is not None and callable(getattr(settings, "get", None)):
            raw_kw = settings.get("watch_keywords", [])
            if isinstance(raw_kw, list):
                watch_keywords = [str(k).strip() for k in raw_kw if isinstance(k, str) and k.strip()]
            watch_desktop = bool(settings.get("watch_notify_desktop", True))
            watch_webhook = bool(settings.get("watch_notify_webhook", False))
            try:
                watch_cooldown = float(max(10, min(int(settings.get("watch_cooldown_seconds", 60) or 60), 3600)))
            except (TypeError, ValueError):
                watch_cooldown = 60.0

        alerts_to_send: List[Dict[str, Any]] = []
        with self._lock:
            if event.is_set() or group_id not in self.monitor_watermarks:
                return
            self.monitor_failures.pop(group_id, None)
            getattr(self, "monitor_retry_after", {}).pop(group_id, None)
            if not self.monitor_failures:
                self.monitor_error = ""
            self.monitor_watermarks[group_id] = int(batch["latest_seq"])
            self_wxid = str(self.account_info.get("wxid") or "").strip()
            last_notified = getattr(self, "_watch_last_notified", None)
            if last_notified is None:
                last_notified = {}
                self._watch_last_notified = last_notified
            now_mono = time.monotonic()

            for message in batch["messages"]:
                is_self = bool(self_wxid and message.sender_id == self_wxid)
                matched = _match_watch_keywords(message.sender_nickname, message.content, watch_keywords)
                self.live_messages.append({
                    "time": message.timestamp.strftime("%H:%M:%S"),
                    "timestamp": message.timestamp.isoformat(timespec="seconds"),
                    "sender": message.sender_nickname,
                    "content": message.content,
                    "group": name,
                    "is_self": is_self,
                    "matched_keywords": matched,
                })
                if matched and not is_self:
                    fresh = [
                        kw for kw in matched
                        if now_mono - last_notified.get((group_id, kw.casefold()), -1e9) >= watch_cooldown
                    ]
                    if fresh:
                        for kw in fresh:
                            last_notified[(group_id, kw.casefold())] = now_mono
                        if len(last_notified) > 256:
                            expire_before = now_mono - max(watch_cooldown * 2.0, 120.0)
                            for old_key in [k for k, ts in last_notified.items() if ts < expire_before]:
                                last_notified.pop(old_key, None)
                        alerts_to_send.append({
                            "group": name,
                            "sender": message.sender_nickname,
                            "time": message.timestamp.strftime("%Y-%m-%d %H:%M:%S"),
                            "content": message.content,
                            "keywords": fresh,
                        })
            if batch["messages"]:
                self.live_messages.sort(
                    key=lambda item: item.get("timestamp", ""), reverse=True,
                )
                del self.live_messages[500:]
                self.live_version = getattr(self, "live_version", 0) + 1

        if alerts_to_send:
            for alert in alerts_to_send:
                kw_label = "、".join(alert["keywords"][:3])
                if watch_desktop:
                    notify(
                        f"关键词提醒 · {alert['group']}",
                        f"[{kw_label}] {alert['sender']}: {alert['content'][:120]}",
                    )
                if watch_webhook and settings is not None and callable(getattr(settings, "webhook_config", None)):
                    wh_cfg = settings.webhook_config()
                    if wh_cfg.get("url"):
                        self._dispatch_webhook_async(
                            title=f"关键词提醒 · {alert['group']}（{kw_label}）",
                            markdown=(
                                f"### 🔔 微信群聊关键词提醒\n\n"
                                f"- **群聊**：{alert['group']}\n"
                                f"- **命中词**：`{kw_label}`\n"
                                f"- **发言人**：{alert['sender']}（{alert['time']}）\n\n"
                                f"> {alert['content'][:400]}"
                            ),
                            plain_text=f"【关键词提醒｜{alert['group']}】命中「{kw_label}」\n{alert['sender']} ({alert['time']}): {alert['content'][:400]}",
                            group_name=alert["group"],
                            event="alert",
                        )

    def _dispatch_webhook_async(
        self,
        *,
        title: str,
        markdown: str,
        plain_text: str = "",
        group_name: str = "",
        event: str = "summary",
    ) -> None:
        """Queue async webhook dispatches through one paced worker to prevent burst QPS rate-limit drops."""
        import queue as _queue

        with self._lock:
            wq = getattr(self, "_webhook_queue", None)
            if wq is None:
                wq = _queue.Queue(maxsize=64)
                self._webhook_queue = wq

                def _drain() -> None:
                    while not getattr(self, "should_exit", False):
                        try:
                            item = wq.get(timeout=1.0)
                        except _queue.Empty:
                            continue
                        try:
                            self.push_webhook(
                                item["title"],
                                item["markdown"],
                                plain_text=item["plain_text"],
                                group_name=item["group_name"],
                                event=item["event"],
                            )
                        except Exception as exc:
                            LOGGER.warning("后台 Webhook 推送失败（已忽略）：%s", _scrub_sensitive_text(exc))
                        finally:
                            wq.task_done()
                        if not wq.empty() and not getattr(self, "should_exit", False):
                            time.sleep(0.4)

                threading.Thread(target=_drain, name="wx-webhook-worker", daemon=True).start()
        try:
            wq.put_nowait({
                "title": title,
                "markdown": markdown,
                "plain_text": plain_text,
                "group_name": group_name,
                "event": event,
            })
        except _queue.Full:
            LOGGER.warning("后台 Webhook 推送队列已满（64 条），丢弃最新一条以防止积压")

    def push_webhook(
        self,
        title: str,
        markdown: str,
        *,
        plain_text: str = "",
        group_name: str = "",
        event: str = "summary",
    ) -> Dict[str, Any]:
        settings = getattr(self, "settings", None)
        if settings is None or not callable(getattr(settings, "webhook_config", None)):
            raise ValueError("尚未初始化 Webhook 配置")
        cfg = settings.webhook_config()
        if not cfg.get("url"):
            raise ValueError("请先在“AI 与代理设置”中配置并保存 Webhook 地址")
        proxy_provider = getattr(settings, "proxy_config", None)
        return send_webhook(
            cfg.get("kind", "wecom"),
            cfg["url"],
            title,
            markdown,
            plain_text=plain_text,
            secret=cfg.get("secret", ""),
            group_name=group_name,
            event=event,
            proxy_provider=proxy_provider if callable(proxy_provider) else None,
        )

    def push_summary_to_webhook(self, job_id: str, group_id: str) -> Dict[str, Any]:
        result = self.get_summary_result(job_id, group_id)
        if not result:
            raise ValueError("未找到可推送的总结")
        summary_meta = result.get("summary") or {}
        group_name = str(summary_meta.get("group_name") or "群聊")
        title = f"{group_name} · 群聊总结"
        markdown = str(result.get("markdown") or summary_to_markdown(summary_meta))
        wechat_text = str(result.get("wechat_text") or summary_to_wechat_text(summary_meta))
        return self.push_webhook(
            title,
            markdown,
            plain_text=wechat_text,
            group_name=group_name,
            event="summary",
        )

    def combine_summary_job(
        self, job_id: str, provider_id: str = "", custom_prompt: str = "", *, force_refresh: bool = False,
    ) -> Dict[str, Any]:
        """Generate and attach a cross-group consolidated executive briefing (0-Token dedup on repeat calls)."""
        job = self.get_summary_job(job_id)
        if not job:
            raise ValueError("未找到总结任务")
        results = job.get("results") or {}
        source_pairs = [
            (gid, item.get("summary"))
            for gid, item in results.items()
            if gid != "__combined__" and isinstance(item, dict) and isinstance(item.get("summary"), dict)
        ]
        source_summaries = [s for _, s in source_pairs]
        if len(source_summaries) < 2:
            raise ValueError("当前任务至少需要 2 个群聊总结才能生成跨群联合总览")
        effective_provider = (
            str(provider_id or "").strip()
            or str(job.get("provider_id") or "").strip()
            or str(self.settings.get("active_provider_id", "") or "").strip()
        )
        client = self._client(effective_provider, require_model=True)
        model_tag = str((getattr(client, "profile", {}) or {}).get("model") or "").strip()
        combine_key = (
            tuple(sorted(gid for gid, _ in source_pairs)),
            str(custom_prompt or "").strip(),
            model_tag,
        )
        if not force_refresh:
            with self._summary_job_lock:
                live_job = self.summary_jobs.get(job_id)
                existing_comb = (live_job.get("results") or {}).get("__combined__") if live_job else None
                if existing_comb and live_job.get("_combine_key") == combine_key:
                    reused = copy.deepcopy(existing_comb)
                    if isinstance(reused.get("summary"), dict):
                        reused["summary"]["deduplicated"] = True
                    return {"success": True, "group_id": "__combined__", "deduplicated": True, "result": reused}
        merged = combine_group_summaries(
            client, source_summaries, custom_prompt=custom_prompt,
            cancel_event=getattr(self, "_exit_event", None),
        )
        entry = {
            "summary": merged,
            "markdown": summary_to_markdown(merged),
            "wechat_text": summary_to_wechat_text(merged),
        }
        with self._summary_job_lock:
            live_job = self.summary_jobs.get(job_id)
            if live_job is not None:
                live_job.setdefault("results", {})["__combined__"] = entry
                live_job["_combine_key"] = combine_key
        return {"success": True, "group_id": "__combined__", "result": copy.deepcopy(entry)}

    def retry_summary_group(self, job_id: str, group_id: str) -> Dict[str, Any]:
        """Retry one failed group inside an existing completed/failed summary job without re-running succeeded groups."""
        gid = str(group_id or "").strip()
        if not gid or gid in {"_global", "__combined__", "__paste__"}:
            raise ValueError("不支持针对该条目单独重试")
        job = self.get_summary_job(job_id)
        if not job:
            raise ValueError("未找到对应的总结任务")
        if job.get("status") in {"queued", "running", "cancelling"}:
            raise ValueError("当前任务仍在运行中，请等待结束后再重试失败群")
        if not self.reader.connected:
            raise RuntimeError("请先连接微信账号")
        start_raw = str(job.get("start") or "").strip()
        end_raw = str(job.get("end") or "").strip()
        if not start_raw or not end_raw:
            raise ValueError("该历史任务缺少起止时间信息，请重新发起总结")
        start_dt = _parse_datetime(start_raw, "开始时间")
        end_dt = _parse_datetime(end_raw, "结束时间")
        group = self._group(gid)
        provider_id = str(job.get("provider_id") or self.settings.get("active_provider_id", "") or "").strip()
        client = self._client(provider_id, require_model=True)
        custom_tpls = self._custom_templates()
        valid_tpl_ids = self._valid_template_ids()
        tpl_id = str(job.get("template_id") or self.settings.get("summary_template", "general") or "general").strip().lower()
        if tpl_id == "auto":
            gt = self.settings.get("group_templates", {}) or {}
            bound = str(gt.get(gid) or "").strip().lower()
            fallback = str(self.settings.get("summary_template", "general") or "general").strip().lower()
            tpl_id = bound if bound in valid_tpl_ids else (fallback if fallback in valid_tpl_ids else "general")
        elif tpl_id not in valid_tpl_ids:
            tpl_id = "general"

        with self._db_read_guard():
            if not self.reader.connected:
                raise RuntimeError("微信数据库已断开，请重新连接")
            messages = self.reader.read_range(gid, group["name"], start_dt, end_dt)
            self_names = self._self_names_for_group(gid)
        try:
            engine = getattr(self, "engine", None)
            if engine is not None:
                messages = [m for m in messages if not engine.is_system_message(m.content, m.msg_type)]
            messages = self._apply_noise_filters(messages)
            self._ensure_summary_job_state()
            result = summarize_messages(
                client,
                group["name"],
                start_dt,
                end_dt,
                messages,
                template_id=tpl_id,
                custom_prompt=str(job.get("custom_prompt") or ""),
                keyword=str(job.get("keyword") or ""),
                recent_limit=job.get("recent_limit"),
                redact_pii=bool(job.get("redact_pii", False)),
                self_names=self_names,
                custom_templates=custom_tpls,
                chunk_cache=self._chunk_checkpoint_cache,
                chunk_cache_lock=self._chunk_checkpoint_lock,
                cancel_event=getattr(self, "_exit_event", None),
            )
        finally:
            messages.clear()

        entry = {
            "summary": result,
            "markdown": summary_to_markdown(result),
            "wechat_text": summary_to_wechat_text(result),
        }
        with self._summary_job_lock:
            live_job = self.summary_jobs.get(job_id)
            if live_job is not None:
                prev_partial = bool(
                    ((live_job.get("results") or {}).get(gid) or {})
                    .get("summary", {})
                    .get("partial_failures")
                )
                live_job.setdefault("results", {})[gid] = entry
                live_job.pop("_combine_key", None)
                if isinstance(live_job.get("errors"), dict):
                    live_job["errors"].pop(gid, None)
                live_job["status"] = "completed"
                live_job["stage"] = "completed"
                live_job["progress"] = 100
                live_job["message"] = "断点补全完成" if prev_partial else "单群重试完成"
                updated_snapshot = None
            else:
                updated_snapshot = copy.deepcopy(job)
        if updated_snapshot is None:
            updated_snapshot = self.get_summary_job(job_id) or copy.deepcopy(job)
        storage = getattr(self, "storage", None)
        if storage is not None:
            storage.set_meta(f"last_manual_summary_end:{gid}", end_dt.isoformat())
        return {"success": True, "group_id": gid, "job": updated_snapshot}

    def extract_resources(
        self,
        group_ids: List[str],
        start: datetime,
        end: datetime,
        *,
        resource_type: str = "all",
        limit: int = 200,
        redact_pii: bool = False,
    ) -> Dict[str, Any]:
        """Pure-memory zero-LLM resource net extracting shared URLs, files, mini-programs & notices."""
        if end <= start:
            raise ValueError("结束时间必须晚于开始时间")
        clean_gids = list(dict.fromkeys(str(gid).strip() for gid in (group_ids or []) if str(gid or "").strip()))
        if not clean_gids:
            raise ValueError("请至少选择一个会话")
        if not self.reader.connected:
            raise RuntimeError("请先连接微信账号")
        collected: List[Any] = []
        engine = getattr(self, "engine", None)
        try:
            for gid in clean_gids:
                group = self._group(gid)
                with self._db_read_guard():
                    if not self.reader.connected:
                        raise RuntimeError("微信数据库已断开，请重新连接")
                    msgs = self.reader.read_range(gid, group["name"], start, end)
                if engine is not None:
                    msgs = [m for m in msgs if not engine.is_system_message(m.content, m.msg_type)]
                msgs = self._apply_noise_filters(msgs)
                collected.extend(msgs)
            res = extract_shared_resources(
                collected,
                resource_type=resource_type,
                redact_pii=bool(redact_pii),
                limit=limit,
            )
            res["success"] = True
            res["scanned_messages"] = len(collected)
            return res
        finally:
            collected.clear()

    def _self_names_for_group(self, group_id: str) -> List[str]:
        names: List[str] = []
        reader = getattr(self, "reader", None)
        getter = getattr(reader, "self_display_names", None)
        if callable(getter):
            try:
                names.extend(getter(group_id))
            except Exception:
                pass
        acct = getattr(self, "account_info", {}) or {}
        acct_nick = str(acct.get("nickname") or "").strip()
        acct_wxid = str(acct.get("wxid") or "").strip()
        if acct_nick and acct_nick != acct_wxid:
            names.append(acct_nick)
        return list(dict.fromkeys(n for n in names if n))

    def summarize_pasted_text(
        self,
        raw_text: str,
        title: str,
        provider_id: str,
        *,
        template_id: str = "",
        custom_prompt: str = "",
        redact_pii: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Summarize pasted chat text or meeting notes in memory without requiring WeChat connection."""
        clean_title = str(title or "").replace("\x00", "").strip()[:60] or "粘贴文本"
        messages = parse_pasted_chat_text(raw_text, title=clean_title)
        engine = getattr(self, "engine", None)
        if engine is not None:
            messages = [m for m in messages if not engine.is_system_message(m.content, m.msg_type)]
        messages = self._apply_noise_filters(messages)
        if not messages:
            raise ValueError("过滤系统提示与噪声后没有可总结的有效内容")
        self._ensure_summary_job_state()
        client = self._client(provider_id, require_model=True)
        settings = getattr(self, "settings", None)
        custom_tpls = self._custom_templates()
        valid_tpl_ids = self._valid_template_ids()
        raw_tpl = str(
            template_id
            or (settings.get("summary_template", "general") if settings and callable(getattr(settings, "get", None)) else "general")
            or "general"
        ).strip().lower()
        effective_template = raw_tpl if raw_tpl in valid_tpl_ids else "general"
        effective_redact = (
            bool(redact_pii)
            if redact_pii is not None
            else bool(
                settings.get("redact_pii", False)
                if settings and callable(getattr(settings, "get", None))
                else False
            )
        )
        timestamps = [m.timestamp for m in messages]
        start_dt, end_dt = min(timestamps), max(timestamps)
        try:
            result = summarize_messages(
                client,
                clean_title,
                start_dt,
                end_dt,
                messages,
                template_id=effective_template,
                custom_prompt=str(custom_prompt or "").strip()[:1000],
                redact_pii=effective_redact,
                custom_templates=custom_tpls,
                chunk_cache=self._chunk_checkpoint_cache,
                chunk_cache_lock=self._chunk_checkpoint_lock,
                cancel_event=getattr(self, "_exit_event", None),
            )
        finally:
            messages.clear()

        job_id = uuid.uuid4().hex
        now_iso = datetime.now().isoformat(timespec="seconds")
        entry = {
            "summary": result,
            "markdown": summary_to_markdown(result),
            "wechat_text": summary_to_wechat_text(result),
        }
        job = {
            "id": job_id,
            "status": "completed",
            "stage": "completed",
            "progress": 100,
            "message": "文本总结完成",
            "results": {"__paste__": entry},
            "errors": {},
            "group_names": [clean_title],
            "provider_id": provider_id,
            "template_id": effective_template,
            "keyword": "",
            "created_at": now_iso,
            "finished_at": now_iso,
            "automatic": False,
        }
        with self._summary_job_lock:
            self._prune_summary_jobs()
            self.summary_jobs[job_id] = job
        return {"success": True, "job_id": job_id, "job": copy.deepcopy(job)}

    def save_summary_to_vault(
        self, job_id: str, group_id: str, vault_dir_override: str = "",
    ) -> Dict[str, Any]:
        """Explicitly archive one summary as an Obsidian-formatted Markdown note in a user-chosen folder."""
        result = self.get_summary_result(job_id, group_id)
        if not result:
            raise ValueError("未找到可归档的总结")
        settings = getattr(self, "settings", None)
        raw_dir = str(
            vault_dir_override
            or (settings.get("vault_dir", "") if settings and callable(getattr(settings, "get", None)) else "")
            or ""
        ).strip()
        if not raw_dir:
            raise ValueError("请先在“AI 与代理设置”中填写并保存 Obsidian / 笔记库归档目录")
        vault_path = Path(raw_dir).expanduser().resolve()
        if not vault_path.exists() or not vault_path.is_dir():
            raise ValueError(f"归档目录不存在或不是有效文件夹：{vault_path}")
        summary_meta = result.get("summary") or {}
        group_part = _sanitize_filename_part(summary_meta.get("group_name", ""), "群聊总结")
        day_part = str(summary_meta.get("end") or summary_meta.get("start") or "")[:10] or date.today().isoformat()
        filename = f"{day_part}_{group_part}_群聊总结.md"
        target = (vault_path / filename).resolve()
        if vault_path not in target.parents:
            raise ValueError("非法的归档文件路径")
        content = summary_to_obsidian_markdown(summary_meta)
        tmp = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_text(content, encoding="utf-8")
            for attempt in range(4):
                try:
                    os.replace(tmp, target)
                    break
                except PermissionError:
                    if attempt >= 3:
                        raise
                    time.sleep(0.03 * (2 ** attempt))
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
        return {
            "success": True,
            "path": str(target),
            "display_path": _scrub_sensitive_text(target),
            "filename": target.name,
            "message": f"已归档至笔记库：{target.name}",
        }

    def _monitor_loop(self, stop_event: Optional[threading.Event] = None) -> None:
        event = stop_event or self._stop_monitor
        current_thread = threading.current_thread()
        try:
            while not event.wait(float(DEFAULT_CONFIG["poll_interval_seconds"])):
                selected = list(self.settings.get("selected_groups", []))
                active = []
                now = time.monotonic()
                with self._lock:
                    retry_after = getattr(self, "monitor_retry_after", {})
                    for group in selected:
                        group_id = group["id"]
                        if (
                            group_id in self.monitor_watermarks
                            and retry_after.get(group_id, 0.0) <= now
                        ):
                            active.append(group)
                    watermarks = {
                        group["id"]: self.monitor_watermarks[group["id"]]
                        for group in active
                    }
                if not active or event.is_set():
                    continue

                read_many = getattr(self.reader, "read_new_many", None)
                if callable(read_many):
                    try:
                        with self._db_read_guard():
                            if event.is_set() or not getattr(self.reader, "connected", True):
                                break
                            batches = read_many(active, watermarks)
                    except Exception as exc:
                        if event.is_set():
                            break
                        for group in active:
                            self._monitor_failed(group["id"], group["name"], exc)
                        continue
                    for group in active:
                        batch = batches.get(group["id"], {
                            "messages": [], "latest_seq": watermarks[group["id"]],
                        })
                        self._accept_monitor_batch(
                            group["id"], group["name"], batch, event,
                        )
                    continue

                # Compatibility path for tests and third-party reader adapters.
                for group in active:
                    if event.is_set():
                        break
                    group_id, name = group["id"], group["name"]
                    try:
                        with self._db_read_guard():
                            if event.is_set() or not getattr(self.reader, "connected", True):
                                break
                            batch = self.reader.read_new(
                                group_id, name, watermarks[group_id],
                            )
                        self._accept_monitor_batch(group_id, name, batch, event)
                    except Exception as exc:
                        if event.is_set():
                            break
                        self._monitor_failed(group_id, name, exc)
        finally:
            with self._lock:
                # 退出的旧线程不能把后来新线程的运行状态改成“已停止”。
                if self._monitor_thread is current_thread:
                    self.is_monitoring = False
                    self._monitor_thread = None

    def refresh_stats(self, group_id: str, day: str) -> Dict[str, Any]:
        group = self._group(group_id)
        target = date.fromisoformat(day)
        start = datetime.combine(target, dt_time.min)
        end = datetime.combine(target, dt_time.max)
        summary = None
        hot_words: List[Dict[str, Any]] = []
        interactions: List[Dict[str, Any]] = []
        messages: Optional[List[Any]] = None
        with self._db_read_guard():
            if self.reader.connected:
                messages = self.reader.read_range(group_id, group["name"], start, end)
        # Release shared reader guard before CPU-heavy stats/hot-words/interactions computation.
        if messages is not None:
            try:
                is_sys = self.engine.is_system_message
                valid_msgs = self._apply_noise_filters([
                    m for m in messages if not is_sys(m.content, m.msg_type)
                ])
                summary = self.engine.compute_daily_summary(
                    valid_msgs, group["name"], day, assume_filtered=True,
                )
                hot_words = extract_hot_words(valid_msgs, top_n=12)
                interactions = extract_interactions(valid_msgs, top_n=8)
                try:
                    self.storage.replace_daily_summary(
                        group_id, summary, hot_words=hot_words or None,
                    )
                except TypeError:
                    self.storage.replace_daily_summary(group_id, summary)
                    if hot_words and hasattr(self.storage, "replace_daily_topics"):
                        self.storage.replace_daily_topics(group_id, day, hot_words)
            finally:
                messages.clear()
        if summary is None:
            summary = self.storage.get_daily_summary(group_id, day)
        if summary is None:
            return {
                "group_name": group["name"], "date": day, "total_messages": 0,
                "total_members": 0, "total_words": 0, "peak_hour": None,
                "peak_hour_count": 0, "leaderboard": [], "hourly_distribution": [0] * 24,
                "hot_words": [], "interactions": [], "text_brief": "",
            }
        payload = _summary_json(
            summary,
            self.account_info.get("nickname", ""),
            self.account_info.get("wxid", ""),
        )
        payload["hot_words"] = hot_words
        payload["interactions"] = interactions
        reporter = getattr(self, "reporter", None)
        payload["text_brief"] = (
            reporter.generate_text_brief(summary)
            if reporter is not None and summary.total_messages > 0
            else ""
        )
        return payload

    def period_stats(self, group_id: str, days: int = 7) -> Dict[str, Any]:
        """Return multi-day cumulative aggregate leaderboard (e.g. 7-day weekly / 30-day monthly)."""
        group = self._group(group_id)
        cap = max(2, min(int(days or 7), 90))
        # Ensure today's cache is fresh when WeChat is connected so weekly/monthly boards include live activity.
        if getattr(self.reader, "connected", False):
            try:
                self.refresh_stats(group_id, date.today().isoformat())
            except Exception:
                pass
        summary, covered = self.storage.get_period_summary(
            group_id, days=cap, fallback_group_name=group["name"],
        )
        if summary is None:
            return {
                "group_name": group["name"], "date": f"近 {cap} 天", "days_covered": 0,
                "total_messages": 0, "total_members": 0, "total_words": 0,
                "peak_hour": None, "peak_hour_count": 0,
                "leaderboard": [], "hourly_distribution": [0] * 24,
                "hot_words": [], "interactions": [], "text_brief": "",
            }
        payload = _summary_json(
            summary,
            self.account_info.get("nickname", ""),
            self.account_info.get("wxid", ""),
        )
        payload["days_covered"] = covered
        hot_words_loader = getattr(self.storage, "get_period_hot_words", None)
        payload["hot_words"] = (
            hot_words_loader(group_id, days=cap, top_n=12)
            if callable(hot_words_loader)
            else []
        )
        payload["interactions"] = []
        reporter = getattr(self, "reporter", None)
        payload["text_brief"] = (
            reporter.generate_text_brief(summary)
            if reporter is not None and summary.total_messages > 0
            else ""
        )
        return payload

    def _custom_templates(self) -> List[Dict[str, Any]]:
        settings = getattr(self, "settings", None)
        if settings is None or not callable(getattr(settings, "get", None)):
            return []
        raw = settings.get("custom_templates", [])
        return [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []

    def _valid_template_ids(self) -> set:
        ids = set(SUMMARY_TEMPLATES.keys())
        for item in self._custom_templates():
            tid = str(item.get("id") or "").strip().lower()
            if tid:
                ids.add(tid)
        return ids

    def _apply_noise_filters(self, messages: List[Any]) -> List[Any]:
        settings = getattr(self, "settings", None)
        if settings is None or not callable(getattr(settings, "get", None)):
            return messages
        ignored_senders = settings.get("ignored_senders", []) or []
        ignored_keywords = settings.get("ignored_keywords", []) or []
        if not ignored_senders and not ignored_keywords:
            return messages
        return filter_noise_messages(messages, ignored_senders, ignored_keywords)

    def _client(self, provider_id: str, require_model: bool = False) -> CompatibleAIClient:
        profile = self.settings.provider_with_secret(provider_id)
        if not profile:
            raise ValueError("请选择有效的 AI 平台配置")
        base_url = str(profile.get("base_url") or "")
        if not str(profile.get("api_key") or "").strip() and not _allows_empty_api_key(profile, base_url):
            raise ValueError("该平台尚未保存 API Key，请先打开“AI 与代理设置”填写并保存")
        if require_model and not str(profile.get("model") or "").strip():
            raise ValueError("该平台尚未选择模型，请先自动获取或手动填写模型名称并保存")
        return CompatibleAIClient(
            profile,
            proxy_url=self.settings.get("proxy_url", ""),
            proxy_username=self.settings.get("proxy_username", ""),
            proxy_password=profile.get("proxy_password", ""),
        )

    def get_summary_bookmarks(self) -> Dict[str, str]:
        """Return the latest recorded summary end timestamp per group (metadata only)."""
        storage = getattr(self, "storage", None)
        if storage is None:
            return {}
        group_ids: List[str] = []
        with self._lock:
            for gid in getattr(self, "groups", {}):
                if gid:
                    group_ids.append(str(gid))
        settings = getattr(self, "settings", None)
        if settings is not None and callable(getattr(settings, "get", None)):
            for item in settings.get("selected_groups", []) or []:
                gid = str(item.get("id") or "")
                if gid:
                    group_ids.append(gid)
        bookmarks: Dict[str, str] = {}
        unique_gids = list(dict.fromkeys(group_ids))
        if not unique_gids:
            return bookmarks
        batch_loader = getattr(storage, "get_meta_by_prefixes", None)
        if callable(batch_loader):
            meta_map = batch_loader(("last_manual_summary_end:", "last_summary_success:")) or {}
            for gid in unique_gids:
                c1 = str(meta_map.get(f"last_manual_summary_end:{gid}", "") or "").strip()
                c2 = str(meta_map.get(f"last_summary_success:{gid}", "") or "").strip()
                best = c1 if c1 >= c2 else c2
                if best:
                    bookmarks[gid] = best
            return bookmarks
        for gid in unique_gids:
            candidates = [
                str(storage.get_meta(f"last_manual_summary_end:{gid}", "") or "").strip(),
                str(storage.get_meta(f"last_summary_success:{gid}", "") or "").strip(),
            ]
            valid = [c for c in candidates if c]
            if valid:
                bookmarks[gid] = max(valid)
        return bookmarks

    def search_messages(
        self,
        group_ids: List[str],
        start: datetime,
        end: datetime,
        keyword: str,
        *,
        sender: str = "",
        limit: int = 200,
    ) -> Dict[str, Any]:
        """Search local group messages in memory by keyword and/or sender without persisting message bodies."""
        clean_keyword = str(keyword or "").replace("\x00", "").strip()
        clean_sender = str(sender or "").replace("\x00", "").strip()
        if not clean_keyword and not clean_sender:
            raise ValueError("请输入搜索关键词或发送人筛选条件")
        if end <= start:
            raise ValueError("结束时间必须晚于开始时间")
        group_ids = list(dict.fromkeys(str(gid).strip() for gid in (group_ids or []) if str(gid or "").strip()))
        if not group_ids:
            raise ValueError("请至少选择一个群聊")
        if not self.reader.connected:
            raise RuntimeError("请先连接微信账号")
        cap = max(1, min(int(limit or 200), 300))
        # Maintain a bounded min-heap of size `cap` so 50K+ hits only format & allocate dicts for top `cap` rows.
        top_heap: List[tuple] = []
        seq = 0
        total_matched = 0
        sender_counts: Dict[str, int] = {}
        sender_needle = clean_sender.casefold()
        self_wxid = str(self.account_info.get("wxid") or "").strip()
        engine = getattr(self, "engine", None)
        is_sys = engine.is_system_message if engine is not None else None
        for gid in group_ids:
            group = self._group(gid)
            gname = group["name"]
            with self._db_read_guard():
                if not self.reader.connected:
                    raise RuntimeError("微信数据库已断开，请重新连接")
                messages = self.reader.read_range(gid, gname, start, end)
            try:
                if is_sys is not None and sender_needle:
                    messages = [
                        m for m in messages
                        if not is_sys(m.content, m.msg_type)
                        and sender_needle in str(m.sender_nickname or "").casefold()
                    ]
                elif is_sys is not None:
                    messages = [m for m in messages if not is_sys(m.content, m.msg_type)]
                elif sender_needle:
                    messages = [m for m in messages if sender_needle in str(m.sender_nickname or "").casefold()]
                messages = self._apply_noise_filters(messages)
                hits = filter_messages_by_keyword(messages, clean_keyword) if clean_keyword else messages
                for msg in hits:
                    nick = str(msg.sender_nickname or "未知成员")
                    sender_counts[nick] = sender_counts.get(nick, 0) + 1
                    total_matched += 1
                    seq += 1
                    entry = (msg.timestamp, seq, gid, gname, nick, msg.content, msg.sender_id)
                    if len(top_heap) < cap:
                        heapq.heappush(top_heap, entry)
                    elif entry[:2] > top_heap[0][:2]:
                        heapq.heapreplace(top_heap, entry)
            finally:
                messages.clear()
        top_heap.sort(key=lambda item: (item[0], item[1]), reverse=True)
        matched_rows = [
            {
                "group_id": gid,
                "group": gname,
                "time": _fast_dt_str(ts),
                "timestamp": f"{ts.year:04d}-{ts.month:02d}-{ts.day:02d}T{ts.hour:02d}:{ts.minute:02d}:{ts.second:02d}",
                "sender": nick,
                "content": content,
                "is_self": bool(self_wxid and sid == self_wxid),
            }
            for ts, _s, gid, gname, nick, content, sid in top_heap
        ]
        top_senders = [
            {"sender": name, "count": cnt}
            for name, cnt in sorted(sender_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:12]
        ]
        return {
            "success": True,
            "keyword": clean_keyword,
            "sender": clean_sender,
            "total_matched": total_matched,
            "truncated": total_matched > cap,
            "senders": top_senders,
            "results": matched_rows,
        }

    def ask_messages(
        self,
        group_ids: List[str],
        start: datetime,
        end: datetime,
        provider_id: str,
        question: str,
        *,
        redact_pii: bool = False,
        history: Optional[List[Dict[str, str]]] = None,
    ) -> Dict[str, Any]:
        """Interactive Q&A (supports multi-turn follow-up) over selected groups in memory with verbatim quotes."""
        clean_question = str(question or "").replace("\x00", "").strip()
        if not clean_question:
            raise ValueError("请输入要提问的内容")
        if end <= start:
            raise ValueError("结束时间必须晚于开始时间")
        group_ids = list(dict.fromkeys(str(gid).strip() for gid in (group_ids or []) if str(gid or "").strip()))
        if not group_ids:
            raise ValueError("请至少选择一个群聊")
        if not self.reader.connected:
            raise RuntimeError("请先连接微信账号")
        client = self._client(provider_id, require_model=True)
        combined = []
        group_names = []
        engine = getattr(self, "engine", None)
        try:
            for gid in group_ids:
                group = self._group(gid)
                group_names.append(group["name"])
                with self._db_read_guard():
                    if not self.reader.connected:
                        raise RuntimeError("微信数据库已断开，请重新连接")
                    msgs = self.reader.read_range(gid, group["name"], start, end)
                if engine is not None:
                    msgs = [m for m in msgs if not engine.is_system_message(m.content, m.msg_type)]
                msgs = self._apply_noise_filters(msgs)
                combined.extend(msgs)
            combined.sort(key=lambda m: (m.timestamp, m.id or 0))
            scope = "、".join(group_names[:3]) + (f" 等{len(group_names)}群" if len(group_names) > 3 else "")
            result = ask_group_messages(
                client, scope, start, end, combined, clean_question,
                redact_pii=bool(redact_pii), history=history,
                cancel_event=getattr(self, "_exit_event", None),
            )
            return {"success": True, **result}
        finally:
            combined.clear()

    def export_messages_text(
        self,
        group_ids: List[str],
        start: datetime,
        end: datetime,
        *,
        fmt: str = "md",
        keyword: str = "",
        sender: str = "",
    ) -> tuple[str, str, str, str]:
        """Build an on-demand chat log export in memory without writing to persistent storage."""
        if end <= start:
            raise ValueError("结束时间必须晚于开始时间")
        group_ids = list(dict.fromkeys(str(gid).strip() for gid in (group_ids or []) if str(gid or "").strip()))
        if not group_ids:
            raise ValueError("请至少选择一个群聊")
        if not self.reader.connected:
            raise RuntimeError("请先连接微信账号")
        engine = getattr(self, "engine", None)
        clean_keyword = str(keyword or "").replace("\x00", "").strip()
        clean_sender = str(sender or "").replace("\x00", "").strip()
        sender_needle = clean_sender.casefold()
        is_sys = engine.is_system_message if engine is not None else None
        rows = []
        names = []
        try:
            for gid in group_ids:
                group = self._group(gid)
                names.append(group["name"])
                with self._db_read_guard():
                    if not self.reader.connected:
                        raise RuntimeError("微信数据库已断开，请重新连接")
                    msgs = self.reader.read_range(gid, group["name"], start, end)
                # Fuse system-message + sender filters into a single pass before noise/keyword checks.
                if is_sys is not None and sender_needle:
                    msgs = [
                        m for m in msgs
                        if not is_sys(m.content, m.msg_type)
                        and sender_needle in str(m.sender_nickname or "").casefold()
                    ]
                elif is_sys is not None:
                    msgs = [m for m in msgs if not is_sys(m.content, m.msg_type)]
                elif sender_needle:
                    msgs = [m for m in msgs if sender_needle in str(m.sender_nickname or "").casefold()]
                msgs = self._apply_noise_filters(msgs)
                if clean_keyword:
                    msgs = filter_messages_by_keyword(msgs, clean_keyword)
                rows.extend(msgs)
                msgs.clear()
            if not rows:
                raise ValueError("当前条件下没有可导出的文字消息")
            if len(group_ids) > 1 or any(
                (rows[i].timestamp, rows[i].id or 0) < (rows[i - 1].timestamp, rows[i - 1].id or 0)
                for i in range(1, len(rows))
            ):
                rows.sort(key=lambda m: (m.timestamp, m.id or 0))
            title = names[0] if len(names) == 1 else f"{names[0]}等{len(names)}群"
            safe_part = _sanitize_filename_part(title, "聊天记录")
            date_tag = f"{start:%Y-%m-%d}_{end:%Y-%m-%d}"
            fmt_clean = str(fmt or "md").strip().lower()
            fmt_dt = _fast_dt_str
            if fmt_clean == "csv":
                from core.reporter import _sanitize_excel_text

                buf = io.StringIO()
                buf.write("\ufeff")  # UTF-8 BOM so Windows Excel opens Chinese text without garbling.
                writer = csv.writer(buf, lineterminator="\r\n")
                writer.writerow(["序号", "发送时间", "群聊", "发言人", "消息类型", "消息内容", "字数"])
                sanitize = _sanitize_excel_text
                group_cache: Dict[str, str] = {}
                nick_cache: Dict[str, str] = {}
                type_cache: Dict[str, str] = {"text": "text", "quote": "quote", "link": "link", "file": "file"}

                def _csv_rows():
                    for idx, m in enumerate(rows, 1):
                        g = group_cache.get(m.group_name)
                        if g is None:
                            g = sanitize(m.group_name)
                            group_cache[m.group_name] = g
                        n = nick_cache.get(m.sender_nickname)
                        if n is None:
                            n = sanitize(m.sender_nickname)
                            nick_cache[m.sender_nickname] = n
                        t = type_cache.get(m.msg_type)
                        if t is None:
                            t = sanitize(m.msg_type)
                            type_cache[m.msg_type] = t
                        yield (idx, fmt_dt(m.timestamp), g, n, t, sanitize(m.content), m.word_count)

                writer.writerows(_csv_rows())
                return buf.getvalue(), "csv", "text/csv; charset=utf-8", f"{safe_part}_{date_tag}_记录.csv"
            if fmt_clean == "jsonl":
                dumps = json.dumps
                ndjson = "\n".join(
                    dumps(
                        {
                            "group": m.group_name,
                            "time": fmt_dt(m.timestamp),
                            "sender": m.sender_nickname,
                            "type": m.msg_type,
                            "content": m.content,
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    for m in rows
                )
                return ndjson + "\n", "jsonl", "application/x-ndjson; charset=utf-8", f"{safe_part}_{date_tag}_记录.jsonl"
            if fmt_clean == "json":
                payload = {
                    "groups": names,
                    "start": fmt_dt(start),
                    "end": fmt_dt(end),
                    "keyword": clean_keyword,
                    "sender": clean_sender,
                    "count": len(rows),
                    "messages": [
                        {
                            "group": m.group_name,
                            "time": fmt_dt(m.timestamp),
                            "sender": m.sender_nickname,
                            "content": m.content,
                        }
                        for m in rows
                    ],
                }
                if len(rows) > 5000:
                    rendered = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
                else:
                    rendered = json.dumps(payload, ensure_ascii=False, indent=2)
                return rendered + "\n", "json", "application/json; charset=utf-8", f"{safe_part}_{date_tag}_记录.json"
            multi_grp = len(names) > 1
            if fmt_clean == "txt":
                lines = [
                    f"【{title} 聊天记录】",
                    f"时间：{fmt_dt(start)} ~ {fmt_dt(end)}（共 {len(rows)} 条）",
                ]
                if clean_keyword:
                    lines.append(f"筛选关键词：{clean_keyword}")
                if clean_sender:
                    lines.append(f"筛选发言人：{clean_sender}")
                lines.append("")
                if multi_grp:
                    lines.extend(
                        f"[{fmt_dt(m.timestamp)}] [{m.group_name}] {m.sender_nickname}: {m.content}"
                        for m in rows
                    )
                else:
                    lines.extend(
                        f"[{fmt_dt(m.timestamp)}] {m.sender_nickname}: {m.content}"
                        for m in rows
                    )
                return "\n".join(lines) + "\n", "txt", "text/plain; charset=utf-8", f"{safe_part}_{date_tag}_记录.txt"
            lines = [
                f"# {title} 聊天记录",
                "",
                f"> 时间：{fmt_dt(start)} 至 {fmt_dt(end)} · 共 {len(rows)} 条"
                + (f" · 关键词：{clean_keyword}" if clean_keyword else "")
                + (f" · 发言人：{clean_sender}" if clean_sender else ""),
                "",
            ]
            if multi_grp:
                lines.extend(
                    f"- `{fmt_dt(m.timestamp)}` **[{m.group_name}] {m.sender_nickname}**：{m.content}"
                    for m in rows
                )
            else:
                lines.extend(
                    f"- `{fmt_dt(m.timestamp)}` **{m.sender_nickname}**：{m.content}"
                    for m in rows
                )
            return "\n".join(lines) + "\n", "md", "text/markdown; charset=utf-8", f"{safe_part}_{date_tag}_记录.md"
        finally:
            rows.clear()

    def export_messages_bytes(
        self,
        group_ids: List[str],
        start: datetime,
        end: datetime,
        *,
        fmt: str = "md",
        keyword: str = "",
        sender: str = "",
        accept_gzip: bool = False,
    ) -> tuple[bytes, str, str, str, bool]:
        """Stream-serialize chat log export directly into UTF-8 or gzip bytes without multi-copy RAM spikes."""
        fmt_clean = str(fmt or "md").strip().lower()
        if end <= start:
            raise ValueError("结束时间必须晚于开始时间")
        group_ids = list(dict.fromkeys(str(gid).strip() for gid in (group_ids or []) if str(gid or "").strip()))
        if not group_ids:
            raise ValueError("请至少选择一个群聊")
        if not self.reader.connected:
            raise RuntimeError("请先连接微信账号")
        engine = getattr(self, "engine", None)
        clean_keyword = str(keyword or "").replace("\x00", "").strip()
        clean_sender = str(sender or "").replace("\x00", "").strip()
        sender_needle = clean_sender.casefold()
        is_sys = engine.is_system_message if engine is not None else None
        rows = []
        names = []
        try:
            for gid in group_ids:
                group = self._group(gid)
                names.append(group["name"])
                with self._db_read_guard():
                    if not self.reader.connected:
                        raise RuntimeError("微信数据库已断开，请重新连接")
                    msgs = self.reader.read_range(gid, group["name"], start, end)
                if is_sys is not None and sender_needle:
                    msgs = [
                        m for m in msgs
                        if not is_sys(m.content, m.msg_type)
                        and sender_needle in str(m.sender_nickname or "").casefold()
                    ]
                elif is_sys is not None:
                    msgs = [m for m in msgs if not is_sys(m.content, m.msg_type)]
                elif sender_needle:
                    msgs = [m for m in msgs if sender_needle in str(m.sender_nickname or "").casefold()]
                msgs = self._apply_noise_filters(msgs)
                if clean_keyword:
                    msgs = filter_messages_by_keyword(msgs, clean_keyword)
                rows.extend(msgs)
                msgs.clear()
            if not rows:
                raise ValueError("当前条件下没有可导出的文字消息")
            if len(group_ids) > 1 or any(
                (rows[i].timestamp, rows[i].id or 0) < (rows[i - 1].timestamp, rows[i - 1].id or 0)
                for i in range(1, len(rows))
            ):
                rows.sort(key=lambda m: (m.timestamp, m.id or 0))
            title = names[0] if len(names) == 1 else f"{names[0]}等{len(names)}群"
            safe_part = _sanitize_filename_part(title, "聊天记录")
            date_tag = f"{start:%Y-%m-%d}_{end:%Y-%m-%d}"
            fmt_dt = _fast_dt_str
            multi_grp = len(names) > 1
            use_stream_gzip = bool(accept_gzip) and len(rows) >= 200
            raw_buf = io.BytesIO()
            stream_ctx = (
                gzip.GzipFile(fileobj=raw_buf, mode="wb", compresslevel=1)
                if use_stream_gzip
                else raw_buf
            )
            try:
                tw = io.TextIOWrapper(stream_ctx, encoding="utf-8", newline="")
                try:
                    if fmt_clean == "csv":
                        from core.reporter import _sanitize_excel_text

                        tw.write("\ufeff")
                        writer = csv.writer(tw, lineterminator="\r\n")
                        writer.writerow(["序号", "发送时间", "群聊", "发言人", "消息类型", "消息内容", "字数"])
                        sanitize = _sanitize_excel_text
                        group_cache: Dict[str, str] = {}
                        nick_cache: Dict[str, str] = {}
                        type_cache: Dict[str, str] = {"text": "text", "quote": "quote", "link": "link", "file": "file"}
                        for idx, m in enumerate(rows, 1):
                            g = group_cache.get(m.group_name)
                            if g is None:
                                g = sanitize(m.group_name)
                                group_cache[m.group_name] = g
                            n = nick_cache.get(m.sender_nickname)
                            if n is None:
                                n = sanitize(m.sender_nickname)
                                nick_cache[m.sender_nickname] = n
                            t = type_cache.get(m.msg_type)
                            if t is None:
                                t = sanitize(m.msg_type)
                                type_cache[m.msg_type] = t
                            writer.writerow((idx, fmt_dt(m.timestamp), g, n, t, sanitize(m.content), m.word_count))
                        ext, mime, safe = "csv", "text/csv; charset=utf-8", f"{safe_part}_{date_tag}_记录.csv"
                    elif fmt_clean == "jsonl":
                        dumps = json.dumps
                        for m in rows:
                            tw.write(dumps(
                                {
                                    "group": m.group_name,
                                    "time": fmt_dt(m.timestamp),
                                    "sender": m.sender_nickname,
                                    "type": m.msg_type,
                                    "content": m.content,
                                },
                                ensure_ascii=False,
                                separators=(",", ":"),
                            ))
                            tw.write("\n")
                        ext, mime, safe = "jsonl", "application/x-ndjson; charset=utf-8", f"{safe_part}_{date_tag}_记录.jsonl"
                    elif fmt_clean == "json":
                        dumps = json.dumps
                        compact = len(rows) > 5000
                        tw.write("{" if compact else "{\n")
                        sep = "," if compact else ",\n"
                        pad = "" if compact else "  "
                        kv_sep = ":" if compact else ": "
                        meta_fields = (
                            ("groups", names),
                            ("start", fmt_dt(start)),
                            ("end", fmt_dt(end)),
                            ("keyword", clean_keyword),
                            ("sender", clean_sender),
                            ("count", len(rows)),
                        )
                        for k, v in meta_fields:
                            val_str = dumps(
                                v,
                                ensure_ascii=False,
                                separators=(",", ":") if compact else None,
                            )
                            tw.write(f"{pad}{dumps(k)}{kv_sep}{val_str}{sep}")
                        tw.write(f'{pad}"messages"{kv_sep}[')
                        if compact:
                            for idx, m in enumerate(rows):
                                if idx:
                                    tw.write(",")
                                tw.write(dumps(
                                    {
                                        "group": m.group_name,
                                        "time": fmt_dt(m.timestamp),
                                        "sender": m.sender_nickname,
                                        "content": m.content,
                                    },
                                    ensure_ascii=False,
                                    separators=(",", ":"),
                                ))
                            tw.write("]}\n")
                        else:
                            tw.write("\n")
                            for idx, m in enumerate(rows):
                                if idx:
                                    tw.write(",\n")
                                tw.write("    " + dumps(
                                    {
                                        "group": m.group_name,
                                        "time": fmt_dt(m.timestamp),
                                        "sender": m.sender_nickname,
                                        "content": m.content,
                                    },
                                    ensure_ascii=False,
                                ))
                            tw.write("\n  ]\n}\n")
                        ext, mime, safe = "json", "application/json; charset=utf-8", f"{safe_part}_{date_tag}_记录.json"
                    elif fmt_clean == "txt":
                        tw.write(f"【{title} 聊天记录】\n时间：{fmt_dt(start)} ~ {fmt_dt(end)}（共 {len(rows)} 条）\n")
                        if clean_keyword:
                            tw.write(f"筛选关键词：{clean_keyword}\n")
                        if clean_sender:
                            tw.write(f"筛选发言人：{clean_sender}\n")
                        tw.write("\n")
                        if multi_grp:
                            for m in rows:
                                tw.write(f"[{fmt_dt(m.timestamp)}] [{m.group_name}] {m.sender_nickname}: {m.content}\n")
                        else:
                            for m in rows:
                                tw.write(f"[{fmt_dt(m.timestamp)}] {m.sender_nickname}: {m.content}\n")
                        ext, mime, safe = "txt", "text/plain; charset=utf-8", f"{safe_part}_{date_tag}_记录.txt"
                    else:
                        tw.write(f"# {title} 聊天记录\n\n")
                        tw.write(
                            f"> 时间：{fmt_dt(start)} 至 {fmt_dt(end)} · 共 {len(rows)} 条"
                            + (f" · 关键词：{clean_keyword}" if clean_keyword else "")
                            + (f" · 发言人：{clean_sender}" if clean_sender else "")
                            + "\n\n"
                        )
                        if multi_grp:
                            for m in rows:
                                tw.write(f"- `{fmt_dt(m.timestamp)}` **[{m.group_name}] {m.sender_nickname}**：{m.content}\n")
                        else:
                            for m in rows:
                                tw.write(f"- `{fmt_dt(m.timestamp)}` **{m.sender_nickname}**：{m.content}\n")
                        ext, mime, safe = "md", "text/markdown; charset=utf-8", f"{safe_part}_{date_tag}_记录.md"
                    tw.flush()
                finally:
                    tw.detach()
            finally:
                if use_stream_gzip:
                    stream_ctx.close()
            rows.clear()
            return raw_buf.getvalue(), ext, mime, safe, use_stream_gzip
        finally:
            rows.clear()

    def start_summary_job(
        self, group_ids: List[str], start: datetime, end: datetime,
        provider_id: str, automatic: bool = False,
        *, template_id: str = "", custom_prompt: str = "", keyword: str = "",
        recent_limit: Optional[int] = None, redact_pii: Optional[bool] = None,
        force_refresh: bool = False,
    ) -> str:
        group_ids = list(dict.fromkeys(group_ids))
        if not group_ids:
            raise ValueError("请至少选择一个群聊")
        if not self.reader.connected:
            raise RuntimeError("请先连接微信账号")
        self._ensure_summary_job_state()
        if self.active_summary_job_id():
            raise ValueError("已有总结任务正在运行，请等待当前任务完成")
        client = self._client(provider_id, require_model=True)
        settings = getattr(self, "settings", None)
        custom_tpls = self._custom_templates()
        valid_tpl_ids = self._valid_template_ids()
        raw_explicit_tpl = str(template_id or "").strip().lower()
        use_per_group_templates = (raw_explicit_tpl == "auto") or (automatic and not raw_explicit_tpl)
        saved_global_tpl = str(
            (settings.get("summary_template", "general") if settings and callable(getattr(settings, "get", None)) else "general")
            or "general"
        ).strip().lower()
        fallback_template = saved_global_tpl if saved_global_tpl in valid_tpl_ids else "general"
        effective_template = (
            raw_explicit_tpl
            if raw_explicit_tpl in valid_tpl_ids
            else fallback_template
        )
        raw_group_templates = (
            settings.get("group_templates", {})
            if settings and callable(getattr(settings, "get", None))
            else {}
        )
        group_templates = raw_group_templates if isinstance(raw_group_templates, dict) else {}
        effective_custom_prompt = str(
            custom_prompt
            if custom_prompt != ""
            else (
                settings.get("custom_prompt", "")
                if automatic and settings and callable(getattr(settings, "get", None))
                else ""
            )
        ).strip()[:1000]
        clean_keyword = str(keyword or "").replace("\x00", "").strip()[:120]
        effective_recent_limit = None
        if recent_limit not in (None, "", 0, "0"):
            try:
                effective_recent_limit = max(10, min(int(recent_limit), 50_000))
            except (TypeError, ValueError):
                effective_recent_limit = None
        effective_redact = (
            bool(redact_pii)
            if redact_pii is not None
            else bool(
                settings.get("redact_pii", False)
                if settings and callable(getattr(settings, "get", None))
                else False
            )
        )
        resolved_group_names = []
        for gid in group_ids:
            try:
                resolved_group_names.append(str(self._group(gid).get("name") or gid))
            except ValueError:
                resolved_group_names.append(gid)
        job_id = uuid.uuid4().hex
        cancel_event = threading.Event()
        with self._summary_job_lock:
            if self.active_summary_job_id():
                raise ValueError("已有总结任务正在运行，请等待当前任务完成")
            self._prune_summary_jobs()
            self.summary_jobs[job_id] = {
                "id": job_id, "status": "queued", "stage": "queued", "progress": 0,
                "message": "任务已创建，准备读取聊天记录", "results": {}, "errors": {},
                "group_names": resolved_group_names,
                "provider_id": provider_id,
                "template_id": "auto" if use_per_group_templates else effective_template,
                "keyword": clean_keyword,
                "start": start.isoformat(timespec="seconds"),
                "end": end.isoformat(timespec="seconds"),
                "custom_prompt": effective_custom_prompt,
                "recent_limit": effective_recent_limit,
                "redact_pii": effective_redact,
                "created_at": datetime.now().isoformat(timespec="seconds"),
                "automatic": automatic,
            }
            self._summary_cancel_events[job_id] = cancel_event
            self._current_summary_job_id = job_id

        def is_cancelled() -> bool:
            return cancel_event.is_set() or bool(getattr(self, "should_exit", False))

        def mark_cancelled() -> None:
            with self._summary_job_lock:
                job = self.summary_jobs.get(job_id)
                if job is None:
                    return
                result_count = len(job.get("results") or {})
                job["status"] = "cancelled"
                job["stage"] = "cancelled"
                job["progress"] = 100
                job["message"] = (
                    f"总结任务已取消（已完成 {result_count} 个群）"
                    if result_count
                    else "总结任务已取消"
                )
                job["finished_at"] = datetime.now().isoformat(timespec="seconds")

        def worker_body():
            with self._summary_job_lock:
                job = self.summary_jobs.get(job_id)
            if job is None:
                return
            if is_cancelled():
                mark_cancelled()
                return
            with self._summary_job_lock:
                job["status"] = "running"
                job["stage"] = "reading_db"
            provider_kind = getattr(client, "profile", {}).get("kind")
            if provider_kind in {"siliconflow", "minimax"}:
                provider_name = "MiniMax" if provider_kind == "minimax" else "硅基流动"
                key_digest = hashlib.sha256(str(getattr(client, "api_key", "") or "").encode("utf-8")).hexdigest()[:12]
                preflight_key = f"{provider_id}:{provider_kind}:{getattr(client, 'profile', {}).get('base_url', '')}:{key_digest}"
                with self._summary_job_lock:
                    last_ok_ts = self._preflight_ok_cache.get(preflight_key)
                need_preflight = (last_ok_ts is None) or ((time.monotonic() - float(last_ok_ts)) > 600.0)
                if need_preflight:
                    with self._summary_job_lock:
                        job["progress"] = 1
                        job["message"] = f"正在检查 {provider_name} API、Key 与网络连接"
                    try:
                        if isinstance(client, CompatibleAIClient):
                            client.list_models(cancel_event=cancel_event)
                        else:
                            client.list_models()
                        with self._summary_job_lock:
                            self._preflight_ok_cache[preflight_key] = time.monotonic()
                    except (APIClientCancelledError, SummaryCancelledError):
                        mark_cancelled()
                        return
                    except Exception as exc:
                        with self._summary_job_lock:
                            safe_err = _scrub_sensitive_text(exc)
                            for group_id in group_ids:
                                job["errors"][group_id] = safe_err
                            job["status"] = "failed"
                            job["stage"] = "failed"
                            job["progress"] = 100
                            job["message"] = "AI 平台连接检查失败，尚未读取微信消息"
                            job["finished_at"] = datetime.now().isoformat(timespec="seconds")
                        notify("群聊总结失败", f"{provider_name} 连接检查失败：{safe_err}")
                        return
            completed_count = 0
            group_total = len(group_ids)
            group_progress_map: Dict[str, float] = {gid: 0.0 for gid in group_ids}
            group_steps_map: Dict[str, Tuple[int, int]] = {}

            def update_overall_progress(gid: str, frac: float, text: str, *, stage: Optional[str] = None) -> None:
                clamped = max(0.0, min(1.0, float(frac)))
                with self._summary_job_lock:
                    if job.get("status") in {"cancelling", "cancelled"}:
                        return
                    if clamped > group_progress_map.get(gid, 0.0):
                        group_progress_map[gid] = clamped
                    pct = round(sum(group_progress_map.values()) / max(group_total, 1) * 100)
                    job["progress"] = max(job["progress"], pct)
                    job["message"] = text
                    if stage:
                        job["stage"] = stage

            def process_one_group(group_number: int, group_id: str) -> None:
                nonlocal completed_count
                if is_cancelled():
                    return
                messages = []
                try:
                    group = self._group(group_id)
                    update_overall_progress(
                        group_id, 0.02, f"正在读取【{group['name']}】聊天记录（{group_number}/{group_total} 群）",
                        stage="reading_db",
                    )

                    def read_progress(percent, text):
                        if is_cancelled():
                            raise SummaryCancelledError("总结任务已取消")
                        update_overall_progress(
                            group_id,
                            max(0.0, min(percent / 100.0, 1.0)) * 0.25,
                            f"【{group['name']}】{text}（{group_number}/{group_total} 群）",
                            stage="reading_db",
                        )

                    with self._db_read_guard():
                        if is_cancelled():
                            raise SummaryCancelledError("总结任务已取消")
                        messages = self.reader.read_range(
                            group_id, group["name"], start, end, progress=read_progress,
                        )
                        self_names = self._self_names_for_group(group_id)
                    engine = getattr(self, "engine", None)
                    if engine is not None:
                        messages = [
                            m for m in messages
                            if not engine.is_system_message(m.content, m.msg_type)
                        ]
                    messages = self._apply_noise_filters(messages)
                    if is_cancelled():
                        return
                    update_overall_progress(
                        group_id, 0.25, f"【{group['name']}】已读取 {len(messages)} 条，准备调用 AI（{group_number}/{group_total} 群）",
                        stage="summarizing",
                    )

                    def progress(call_index, total_calls, text):
                        call_ratio = max(0.0, min(call_index / max(total_calls, 1), 1.0))
                        next_stage = "merging" if "合并" in str(text or "") else "summarizing"
                        gate = getattr(client, "_concurrency_gate", None)
                        rate_hits = 0
                        in_cooldown = False
                        if gate is not None and callable(getattr(gate, "snapshot", None)):
                            snap = gate.snapshot()
                            rate_hits = int(snap.get("rate_limit_hits") or 0)
                            in_cooldown = bool(
                                rate_hits > 0 and int(snap.get("current_limit") or 1) < int(snap.get("max_limit") or 1)
                            )
                        with self._summary_job_lock:
                            group_steps_map[group_id] = (int(call_index), max(int(total_calls), 1))
                            job["completed_steps"] = sum(pair[0] for pair in group_steps_map.values())
                            job["total_steps"] = sum(pair[1] for pair in group_steps_map.values())
                            if rate_hits > 0:
                                job["rate_limit_hits"] = max(int(job.get("rate_limit_hits") or 0), rate_hits)
                            job["rate_limited"] = in_cooldown
                        update_overall_progress(
                            group_id,
                            0.25 + call_ratio * 0.70,
                            f"【{group['name']}】{text}（{group_number}/{group_total} 群）",
                            stage=next_stage,
                        )

                    per_group_tpl = effective_template
                    if use_per_group_templates:
                        bound = str(group_templates.get(group_id) or "").strip().lower()
                        if bound in valid_tpl_ids:
                            per_group_tpl = bound
                    model_name = str((getattr(client, "profile", {}) or {}).get("model") or "").strip()
                    dedup_key = compute_summary_fingerprint(
                        group_id,
                        start,
                        end,
                        messages,
                        template_id=per_group_tpl,
                        custom_prompt=effective_custom_prompt,
                        keyword=clean_keyword,
                        recent_limit=effective_recent_limit,
                        redact_pii=effective_redact,
                        model=model_name,
                    )
                    cached_entry = None
                    if not force_refresh:
                        with self._summary_job_lock:
                            raw_cached = self._summary_dedup_cache.get(dedup_key)
                            if isinstance(raw_cached, dict):
                                cached_entry = copy.deepcopy(raw_cached)
                    if cached_entry is not None:
                        if is_cancelled():
                            return
                        if isinstance(cached_entry.get("summary"), dict):
                            cached_entry["summary"]["deduplicated"] = True
                            cached_entry["summary"]["elapsed_seconds"] = 0.0
                        with self._summary_job_lock:
                            if is_cancelled():
                                return
                            job["results"][group_id] = cached_entry
                            job["message"] = f"【{group['name']}】命中本次会话去重缓存（0 Token）"
                    else:
                        result = summarize_messages(
                            client, group["name"], start, end, messages, progress,
                            cancel_event=cancel_event,
                            template_id=per_group_tpl,
                            custom_prompt=effective_custom_prompt,
                            keyword=clean_keyword,
                            recent_limit=effective_recent_limit,
                            redact_pii=effective_redact,
                            self_names=self_names,
                            custom_templates=custom_tpls,
                            chunk_cache=self._chunk_checkpoint_cache,
                            chunk_cache_lock=self._chunk_checkpoint_lock,
                            bypass_chunk_cache_read=bool(force_refresh),
                        )
                        if is_cancelled():
                            return
                        fresh_entry = {
                            "summary": result,
                            "markdown": summary_to_markdown(result),
                            "wechat_text": summary_to_wechat_text(result),
                        }
                        with self._summary_job_lock:
                            if is_cancelled():
                                return
                            job["results"][group_id] = fresh_entry
                            if not result.get("partial_failures"):
                                self._summary_dedup_cache[dedup_key] = copy.deepcopy(fresh_entry)
                                while len(self._summary_dedup_cache) > 64:
                                    oldest_fp = next(iter(self._summary_dedup_cache))
                                    self._summary_dedup_cache.pop(oldest_fp, None)
                    if is_cancelled():
                        return
                    storage = getattr(self, "storage", None)
                    if storage is not None:
                        storage.set_meta(f"last_manual_summary_end:{group_id}", end.isoformat())
                        if automatic:
                            storage.set_meta(f"last_summary_success:{group_id}", end.isoformat())
                except SummaryCancelledError:
                    return
                except Exception as exc:
                    if is_cancelled():
                        return
                    with self._summary_job_lock:
                        if is_cancelled():
                            return
                        job["errors"][group_id] = _scrub_sensitive_text(exc)
                finally:
                    messages.clear()
                with self._summary_job_lock:
                    if is_cancelled() or job.get("status") in {"cancelling", "cancelled"}:
                        return
                    completed_count += 1
                    group_progress_map[group_id] = 1.0
                    job["progress"] = max(job["progress"], round(completed_count / group_total * 100))

            group_workers = 2 if (not automatic and group_total >= 2) else 1
            if group_workers == 1:
                for idx, gid in enumerate(group_ids, 1):
                    if is_cancelled():
                        mark_cancelled()
                        return
                    process_one_group(idx, gid)
                    if is_cancelled():
                        mark_cancelled()
                        return
            else:
                pool = concurrent.futures.ThreadPoolExecutor(max_workers=group_workers)
                pending = {pool.submit(process_one_group, idx, gid) for idx, gid in enumerate(group_ids, 1)}
                cancelled_midway = False
                try:
                    while pending:
                        if is_cancelled():
                            cancelled_midway = True
                            break
                        done, pending = concurrent.futures.wait(
                            pending,
                            timeout=0.15,
                            return_when=concurrent.futures.FIRST_COMPLETED,
                        )
                        for fut in done:
                            fut.result()
                finally:
                    if cancelled_midway or is_cancelled():
                        for fut in pending:
                            fut.cancel()
                        pool.shutdown(wait=False, cancel_futures=True)
                    else:
                        pool.shutdown(wait=True)
                if cancelled_midway or is_cancelled():
                    mark_cancelled()
                    return
            with self._summary_job_lock:
                has_results = bool(job["results"])
                result_count = len(job["results"])
                error_count = len(job["errors"])
                job["stage"] = "exporting" if (automatic and has_results) else ("completed" if has_results else "failed")
                job["status"] = "completed" if has_results else "failed"
                job["progress"] = 100
                job["message"] = "总结完成" if has_results else "总结失败"
                job["finished_at"] = datetime.now().isoformat(timespec="seconds")
            notify(
                "群聊总结完成" if has_results else "群聊总结失败",
                f"成功 {result_count} 个群，失败 {error_count} 个群",
            )
            if (
                automatic
                and has_results
                and settings is not None
                and callable(getattr(settings, "webhook_config", None))
            ):
                wh_cfg = settings.webhook_config()
                if wh_cfg.get("auto_schedule") and wh_cfg.get("url"):
                    with self._summary_job_lock:
                        to_push = copy.deepcopy(list(job["results"].values()))
                    for item in to_push:
                        s_meta = item.get("summary") or {}
                        g_name = str(s_meta.get("group_name") or "群聊")
                        self._dispatch_webhook_async(
                            title=f"{g_name} · 每日自动总结",
                            markdown=str(item.get("markdown") or summary_to_markdown(s_meta)),
                            plain_text=str(item.get("wechat_text") or summary_to_wechat_text(s_meta)),
                            group_name=g_name,
                            event="summary",
                        )
            if (
                automatic
                and has_results
                and settings is not None
                and callable(getattr(settings, "get", None))
                and settings.get("vault_auto_schedule", False)
                and str(settings.get("vault_dir", "") or "").strip()
            ):
                with self._summary_job_lock:
                    group_ids_done = list(job["results"].keys())
                for done_gid in group_ids_done:
                    try:
                        self.save_summary_to_vault(job_id, done_gid)
                    except Exception as exc:
                        LOGGER.warning("定时总结自动归档笔记库失败（已忽略）：%s", _scrub_sensitive_text(exc))
            if automatic and has_results:
                with self._summary_job_lock:
                    job["stage"] = "completed"

        def worker():
            try:
                worker_body()
            except Exception as exc:
                LOGGER.exception("总结任务意外失败：%s", job_id)
                with self._summary_job_lock:
                    job = self.summary_jobs.get(job_id)
                    if job is not None:
                        job["errors"]["_global"] = _scrub_sensitive_text(exc)
                        job["status"] = "failed"
                        job["stage"] = "failed"
                        job["progress"] = 100
                        job["message"] = "总结任务意外失败"
                        job["finished_at"] = datetime.now().isoformat(timespec="seconds")
            finally:
                with self._summary_job_lock:
                    if self._current_summary_job_id == job_id:
                        self._current_summary_job_id = ""
                    self._summary_cancel_events.pop(job_id, None)

        threading.Thread(target=worker, daemon=True).start()
        return job_id

    def _scheduler_loop(self) -> None:
        stop_event = getattr(self, "_stop_scheduler", None)
        while not self.should_exit:
            if stop_event is not None:
                if stop_event.wait(15):
                    break
            else:
                time.sleep(15)
            try:
                self._scheduler_tick()
            except Exception:
                LOGGER.exception("定时总结检查失败")

    def _scheduler_tick(self, now: Optional[datetime] = None) -> None:
        if not self.settings.get("schedule_enabled", False) or not self.reader.connected:
            return
        now = now or datetime.now()
        schedule_mode = str(self.settings.get("schedule_mode", "daily") or "daily").strip().lower()
        if schedule_mode == "weekdays" and now.weekday() >= 5:
            return
        if schedule_mode == "weekly":
            try:
                target_wd = int(self.settings.get("schedule_weekday", 4)) % 7
            except (TypeError, ValueError):
                target_wd = 4
            if now.weekday() != target_wd:
                return
        schedule_time_str = str(self.settings.get("daily_summary_time", "23:30") or "23:30")
        try:
            sched_clock = datetime.strptime(schedule_time_str, "%H:%M").time()
        except ValueError:
            return
        scheduled_dt = datetime.combine(now.date(), sched_clock)
        delta_seconds = (now - scheduled_dt).total_seconds()
        # Allow a 15-minute catch-up window after the scheduled minute so brief sleep
        # or event-loop jitter does not silently drop the entire day's summary.
        if delta_seconds < 0 or delta_seconds > 900:
            return
        marker = self.storage.get_meta("schedule_last_fired_day", "")
        if marker == now.strftime("%Y-%m-%d"):
            return
        provider_id = self.settings.get("active_provider_id", "")
        groups = self.settings.get("selected_groups", [])
        first_backfill = self.settings.get("first_backfill", {})
        batch_meta = (
            self.storage.get_meta_by_prefixes(("last_summary_success:",))
            if callable(getattr(self.storage, "get_meta_by_prefixes", None))
            else None
        )
        runnable = []
        for group in groups:
            group_id = group["id"]
            meta_key = f"last_summary_success:{group_id}"
            raw = (
                batch_meta.get(meta_key)
                if batch_meta is not None
                else self.storage.get_meta(meta_key)
            ) or first_backfill.get(group_id)
            if not raw:
                continue
            try:
                start_dt = _parse_datetime(raw, "首次回溯时间")
            except ValueError:
                LOGGER.warning("跳过格式无效的定时回溯时间（%s）：%r", group_id, raw)
                continue
            if start_dt >= now:
                continue
            runnable.append((group_id, start_dt))
        if not runnable or not provider_id:
            return
        self.storage.set_meta("schedule_last_fired_day", now.strftime("%Y-%m-%d"))

        def wait_tick() -> bool:
            stop_event = getattr(self, "_stop_scheduler", None)
            if stop_event is not None:
                return stop_event.wait(1)
            time.sleep(1)
            return bool(self.should_exit)

        def dispatch_scheduled_jobs():
            today_key = now.strftime("%Y-%m-%d")
            succeeded_any = False
            last_error_text = ""
            for group_id, start in runnable:
                if self.should_exit:
                    return
                job_id = ""
                while not self.should_exit:
                    while self.active_summary_job_id() and not self.should_exit:
                        if wait_tick():
                            return
                    if self.should_exit or not self.settings.get("schedule_enabled", False) or not self.reader.connected:
                        return
                    try:
                        job_id = self.start_summary_job([group_id], start, now, provider_id, automatic=True)
                        break
                    except ValueError as exc:
                        # Retry wait cleanly if a manual summary won the TOCTOU window right before start_summary_job.
                        if "已有总结任务正在运行" in str(exc):
                            if wait_tick():
                                return
                            continue
                        last_error_text = _scrub_sensitive_text(exc)
                        LOGGER.warning("定时总结跳过（%s）：%s", group_id, last_error_text)
                        break
                    except Exception as exc:
                        last_error_text = _scrub_sensitive_text(exc)
                        LOGGER.exception("定时总结启动失败：%s", last_error_text)
                        break
                if not job_id:
                    continue
                while True:
                    job = (
                        self.get_summary_job(job_id)
                        if "get_summary_job" in getattr(self, "__dict__", {})
                        else self.get_summary_job_status(job_id)
                    ) or {}
                    if job.get("status") not in {"queued", "running", "cancelling"} or self.should_exit:
                        if job.get("status") == "completed":
                            succeeded_any = True
                        elif job.get("errors"):
                            last_error_text = "; ".join(str(v) for v in job["errors"].values())[:200]
                        break
                    if wait_tick():
                        return
            storage = getattr(self, "storage", None)
            if storage is not None:
                if succeeded_any:
                    storage.set_meta("schedule_last_error", "")
                elif last_error_text:
                    storage.set_meta("schedule_last_error", f"{today_key}: {_scrub_sensitive_text(last_error_text)}")
                    # Allow one bounded automatic retry within the catch-up window if every group failed.
                    if storage.get_meta("schedule_retry_day", "") != today_key:
                        storage.set_meta("schedule_retry_day", today_key)
                        storage.set_meta("schedule_last_fired_day", "")

        threading.Thread(target=dispatch_scheduled_jobs, daemon=True).start()

    def cleanup(self) -> None:
        self.should_exit = True
        stop_scheduler = getattr(self, "_stop_scheduler", None)
        if stop_scheduler is not None:
            stop_scheduler.set()
        self.stop_monitoring()
        self._ensure_summary_job_state()
        with self._summary_job_lock:
            for event in self._summary_cancel_events.values():
                event.set()
            self._summary_cancel_events.clear()
            self.summary_jobs.clear()
            self._summary_dedup_cache.clear()
            self._preflight_ok_cache.clear()
            self._current_summary_job_id = ""
        with self._chunk_checkpoint_lock:
            self._chunk_checkpoint_cache.clear()
        self.disconnect()
        try:
            from core.ai_client import close_shared_https_pool
            close_shared_https_pool()
        except Exception:
            pass
        storage = getattr(self, "storage", None)
        if storage is not None and callable(getattr(storage, "checkpoint_wal", None)):
            storage.checkpoint_wal("PASSIVE")
        with self._lock:
            self.live_messages.clear()
            self.live_version = getattr(self, "live_version", 0) + 1


state = GUIStateManager(start_scheduler=False)


class AppHTTPRequestHandler(BaseHTTPRequestHandler):
    server_version = f"WeChatAISummary/{APP_VERSION}"
    protocol_version = "HTTP/1.1"
    timeout = 15
    disable_nagle_algorithm = True

    def log_message(self, format, *args):
        return

    @property
    def _state(self) -> GUIStateManager:
        return getattr(self.server, "state_manager", state)

    @property
    def _session_token(self) -> str:
        return str(getattr(self.server, "session_token", "") or "")

    @property
    def _server_port(self) -> int:
        return int(self.server.server_address[1])

    def _send_security_headers(self, *, is_html: bool = False) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        if is_html:
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data:; connect-src 'self'; object-src 'none'; "
                "base-uri 'self'; form-action 'self'; frame-ancestors 'none'",
            )
        else:
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'")

    def parse_request(self) -> bool:
        self._headers_sent = False
        return super().parse_request()

    def end_headers(self) -> None:
        self._headers_sent = True
        super().end_headers()

    def _json(self, data: Any, status: int = 200, *, close: bool = False):
        if close:
            self.close_connection = True
        body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        use_gzip = (
            len(body) >= 16_384
            and "gzip" in str(self.headers.get("Accept-Encoding") or "").lower()
        )
        if use_gzip:
            body = gzip.compress(body, compresslevel=1)
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            if use_gzip:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if close or getattr(self, "close_connection", False):
                self.send_header("Connection", "close")
            self._send_security_headers()
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, TimeoutError):
            LOGGER.debug("客户端已关闭连接（%s）", self.path)

    def _reject(self, message: str, status: int = 403) -> None:
        self._json({"success": False, "message": message}, status, close=True)

    def _extract_request_token(self) -> str:
        header_token = str(self.headers.get(SESSION_HEADER_NAME) or "").strip()
        if header_token:
            return header_token
        raw_cookie = self.headers.get("Cookie")
        if raw_cookie:
            jar = SimpleCookie()
            try:
                jar.load(raw_cookie)
            except Exception:
                return ""
            morsel = jar.get(SESSION_COOKIE_NAME)
            if morsel is not None:
                return str(morsel.value or "").strip()
        return ""

    def _validate_request_security(self, *, path: str, is_mutation: bool) -> bool:
        """Enforce loopback Host, same-origin CSRF checks, and session token auth."""
        host_header = self.headers.get("Host")
        if host_header:
            hostname, port = _parse_host_header(host_header)
            if hostname not in _LOOPBACK_HOSTS or (port is not None and port != self._server_port):
                self._reject("拒绝非法的 Host 请求头", 403)
                return False

        sec_fetch_site = str(self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sec_fetch_site == "cross-site" and (is_mutation or path.startswith("/api/")):
            self._reject("拒绝跨站请求", 403)
            return False

        origin = self.headers.get("Origin")
        if origin is not None:
            if not _is_allowed_loopback_origin(origin, self._server_port):
                self._reject("拒绝跨源请求", 403)
                return False
        elif is_mutation:
            referer = self.headers.get("Referer")
            if referer and not _is_allowed_loopback_origin(referer, self._server_port):
                self._reject("拒绝非法来源的写请求", 403)
                return False

        expected_token = self._session_token
        if expected_token and path.startswith("/api/") and path not in _PUBLIC_API_PATHS:
            provided = self._extract_request_token()
            if not provided or not hmac.compare_digest(provided, expected_token):
                self._reject("无效的本地会话令牌，请通过应用重新打开看板", 403)
                return False
        return True

    def _payload(self) -> Dict[str, Any]:
        parsed = self._raw_json_payload()
        return parsed if isinstance(parsed, dict) else {}

    def _raw_json_payload(self) -> Any:
        max_bytes = 2_000_000
        te = str(self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            buf = bytearray()
            while True:
                size_line = self.rfile.readline(128)
                if not size_line:
                    self.close_connection = True
                    raise ValueError("分块请求体未正常结束")
                size_token = size_line.split(b";", 1)[0].strip()
                try:
                    chunk_size = int(size_token, 16)
                except ValueError:
                    self.close_connection = True
                    raise ValueError("无效的 chunked 分块长度") from None
                if chunk_size < 0:
                    self.close_connection = True
                    raise ValueError("无效的 chunked 分块长度")
                if chunk_size == 0:
                    # Drain optional trailer headers until blank CRLF line.
                    for _ in range(32):
                        trailer = self.rfile.readline(1024)
                        if not trailer or trailer in (b"\r\n", b"\n"):
                            break
                    break
                if len(buf) + chunk_size > max_bytes:
                    self.close_connection = True
                    raise ValueError("请求内容过大")
                chunk = self.rfile.read(chunk_size)
                if len(chunk) != chunk_size:
                    self.close_connection = True
                    raise ValueError("分块请求体不完整")
                buf.extend(chunk)
                crlf = self.rfile.readline(8)
                if crlf not in (b"\r\n", b"\n"):
                    self.close_connection = True
                    raise ValueError("无效的 chunked 分块分隔符")
            raw = bytes(buf) if buf else b"{}"
            return json.loads(raw.decode("utf-8"))

        raw_length = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_length)
        except ValueError:
            self.close_connection = True
            raise ValueError("无效的 Content-Length 请求头") from None
        if length < 0:
            self.close_connection = True
            raise ValueError("无效的 Content-Length 请求头")
        if length > max_bytes:
            self.close_connection = True
            raise ValueError("请求内容过大")
        raw = self.rfile.read(length) if length else b"{}"
        if length and len(raw) != length:
            self.close_connection = True
            raise ValueError("请求体不完整")
        return json.loads(raw.decode("utf-8"))

    def _check_mcp_auth(self, manager: GUIStateManager, req_id: Any = None) -> Optional[Dict[str, Any]]:
        mcp_cfg = manager.settings.mcp_config()
        if not mcp_cfg.get("enabled"):
            self._json(
                {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32001, "message": "本地 MCP 服务未启用，请在看板设置中开启"}},
                403,
                close=True,
            )
            return None
        expected_mcp = str(mcp_cfg.get("token") or "")
        auth_header = str(self.headers.get("Authorization") or "").strip()
        bearer = (
            auth_header[7:].strip()
            if auth_header.lower().startswith("bearer ")
            else str(self.headers.get("X-MCP-Token") or "").strip()
        )
        if not expected_mcp or not bearer or not hmac.compare_digest(bearer, expected_mcp):
            self._json(
                {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32002, "message": "无效的 MCP Bearer 令牌"}},
                401,
                close=True,
            )
            return None
        return mcp_cfg

    def _error(self, exc: Exception):
        if isinstance(exc, (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, TimeoutError, socket.timeout)):
            self.close_connection = True
            LOGGER.debug("客户端连接中断（%s）：%s", self.path, exc)
            return
        if getattr(self, "_headers_sent", False):
            self.close_connection = True
            LOGGER.debug("响应头已发出后发生异常（%s）：%s", self.path, exc)
            return
        if isinstance(exc, (ValueError, APIClientError, WebhookError)):
            LOGGER.warning("本地接口请求被拒绝（%s）：%s", self.path, exc)
            code = 400
        else:
            LOGGER.exception("本地接口处理失败：%s", self.path)
            code = 500
        self._json({"success": False, "message": _scrub_sensitive_text(exc)}, code)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        if not self._validate_request_security(path=path, is_mutation=False):
            return

        manager = self._state
        try:
            # Exchange initial URL ?token=... for an HttpOnly SameSite=Strict cookie and scrub URL.
            expected_token = self._session_token
            if expected_token and path in ("", "/") and "token" in query:
                provided = query.get("token", [""])[0]
                if not provided or not hmac.compare_digest(provided, expected_token):
                    return self._reject("无效的启动令牌，请重新启动应用打开看板", 403)
                self.send_response(302)
                self.send_header(
                    "Set-Cookie",
                    f"{SESSION_COOKIE_NAME}={expected_token}; HttpOnly; SameSite=Strict; Path=/",
                )
                self.send_header("Location", "/")
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                self._send_security_headers()
                self.end_headers()
                return

            if path == "/api/heartbeat":
                return self._json({"status": "ok", "app_name": APP_NAME, "version": APP_VERSION})
            if path == "/mcp":
                if self._check_mcp_auth(manager) is None:
                    return
                body = json.dumps(
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32000, "message": "Streamable HTTP MCP server accepts POST JSON-RPC 2.0 requests"}},
                    ensure_ascii=False,
                ).encode("utf-8")
                self.send_response(405)
                self.send_header("Allow", "POST, DELETE")
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self._send_security_headers()
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/api/status":
                return self._json(manager.status())
            if path == "/api/accounts":
                return self._json({"accounts": manager.reader.accounts()})
            if path == "/api/groups":
                with manager._lock:
                    groups_list = list(manager.groups.values())
                return self._json({"groups": groups_list})
            if path == "/api/settings":
                pub = manager.settings.public_settings()
                pub["autostart"] = autostart_status()
                return self._json(pub)
            if path == "/api/diagnostics":
                pub = manager.settings.public_settings()
                storage = getattr(manager, "storage", None)
                storage_info = (
                    storage.get_storage_stats()
                    if storage is not None and callable(getattr(storage, "get_storage_stats", None))
                    else {}
                )
                manager._ensure_summary_job_state()
                with manager._summary_job_lock:
                    jobs_count = len(manager.summary_jobs)
                    dedup_count = len(manager._summary_dedup_cache)
                with manager._chunk_checkpoint_lock:
                    chunk_cache_count = len(manager._chunk_checkpoint_cache)
                with manager._lock:
                    groups_loaded = len(manager.groups)
                    live_buffered = len(manager.live_messages)
                try:
                    import core.ai_client as _ai_mod
                    _pool = getattr(_ai_mod, "_SHARED_HTTPS_POOL", None)
                    https_reused = int(getattr(_pool, "reused_count", 0) or 0)
                except Exception:
                    https_reused = 0
                try:
                    from vendor.wechat4_db import _get_zstd_module
                    zstd_ok = _get_zstd_module() is not None
                except Exception:
                    zstd_ok = False
                return self._json({
                    "app_name": APP_NAME,
                    "app_version": APP_VERSION,
                    "python_version": sys.version.split()[0],
                    "platform": sys.platform,
                    "frozen": bool(getattr(sys, "frozen", False)),
                    "zstandard_available": zstd_ok,
                    "wechat_connected": bool(getattr(manager.reader, "connected", False)),
                    "is_monitoring": bool(getattr(manager, "is_monitoring", False)),
                    "monitor_error": _scrub_sensitive_text(getattr(manager, "monitor_error", "") or ""),
                    "groups_loaded": groups_loaded,
                    "selected_groups_count": len(pub.get("selected_groups") or []),
                    "live_buffered": live_buffered,
                    "providers_count": len(pub.get("providers") or []),
                    "custom_templates_count": len(pub.get("custom_templates") or []),
                    "noise_filters_count": len(pub.get("ignored_senders") or []) + len(pub.get("ignored_keywords") or []),
                    "mcp_enabled": bool(pub.get("mcp_enabled")),
                    "webhook_configured": bool(pub.get("webhook_url_saved")),
                    "schedule_enabled": bool(pub.get("schedule_enabled")),
                    "schedule_mode": str(pub.get("schedule_mode") or "daily"),
                    "schedule_last_error": _scrub_sensitive_text(storage.get_meta("schedule_last_error", "") or "") if storage is not None else "",
                    "settings_warning": _scrub_sensitive_text(pub.get("settings_warning") or ""),
                    "secrets_warning": _scrub_sensitive_text(pub.get("secrets_warning") or ""),
                    "autostart_enabled": bool(autostart_status().get("enabled")),
                    "summary_jobs_in_memory": jobs_count,
                    "chunk_checkpoint_entries": chunk_cache_count,
                    "dedup_cache_entries": dedup_count,
                    "https_pool_reused_count": https_reused,
                    "storage": storage_info,
                })
            if path == "/api/settings/export":
                pub = manager.settings.public_settings()
                export_payload = {
                    "schema_version": 1,
                    "app_name": APP_NAME,
                    "app_version": APP_VERSION,
                    "exported_at": datetime.now().isoformat(timespec="seconds"),
                    "settings": {
                        k: pub.get(k)
                        for k in (
                            "daily_summary_time",
                            "schedule_enabled",
                            "summary_template",
                            "custom_prompt",
                            "redact_pii",
                            "group_templates",
                            "watch_keywords",
                            "watch_notify_desktop",
                            "watch_notify_webhook",
                            "watch_cooldown_seconds",
                            "webhook_kind",
                            "webhook_auto_schedule",
                            "poster_theme",
                            "selected_groups",
                            "ignored_senders",
                            "ignored_keywords",
                            "custom_templates",
                            "schedule_mode",
                            "schedule_weekday",
                            "proxy_url",
                            "proxy_username",
                        )
                    },
                    "providers": [
                        {k: v for k, v in p.items() if k not in {"api_key", "api_key_saved", "proxy_password"}}
                        for p in (pub.get("providers") or [])
                    ],
                }
                body = (json.dumps(export_payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header(
                    "Content-Disposition",
                    f'attachment; filename="wechat-summary-settings-{date.today().isoformat()}.json"',
                )
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self._send_security_headers()
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/api/messages/live":
                since_raw = query.get("since_version", [""])[0]
                with manager._lock:
                    version = getattr(manager, "live_version", 0)
                    if since_raw.isdigit() and int(since_raw) == version:
                        return self._json({
                            "unchanged": True,
                            "version": version,
                            "count": len(manager.live_messages),
                        })
                    return self._json({
                        "messages": list(manager.live_messages[:200]),
                        "version": version,
                        "count": len(manager.live_messages),
                    })
            if path == "/api/stats/today":
                group_id = query.get("group_id", [""])[0]
                day = query.get("date", [date.today().isoformat()])[0]
                return self._json(manager.refresh_stats(group_id, day))
            if path == "/api/stats/range":
                group_id = query.get("group_id", [""])[0]
                raw_days = query.get("days", ["7"])[0]
                try:
                    days = int(raw_days)
                except ValueError:
                    days = 7
                return self._json(manager.period_stats(group_id, days=days))
            if path == "/api/stats/dates":
                group_id = query.get("group_id", [""])[0]
                return self._json({"dates": manager.storage.get_available_dates(group_id) if group_id else []})
            if path == "/api/stats/trend":
                group_id = query.get("group_id", [""])[0]
                raw_days = query.get("days", ["14"])[0]
                try:
                    days = int(raw_days)
                except ValueError:
                    days = 14
                return self._json({"trend": manager.storage.get_group_trend(group_id, days=days) if group_id else []})
            if path == "/api/stats/topics":
                q = str(query.get("q", [""])[0] or "").strip()
                group_id = str(query.get("group_id", [""])[0] or "").strip()
                try:
                    limit = int(query.get("limit", ["30"])[0] or 30)
                except ValueError:
                    limit = 30
                rows = (
                    manager.storage.search_topic_history(q, group_id=group_id, limit=limit)
                    if hasattr(manager.storage, "search_topic_history")
                    else []
                )
                return self._json({"success": True, "query": q, "topics": rows})
            if path == "/api/messages/export":
                raw_gids = query.get("group_id", [])
                group_ids = [g for item in raw_gids for g in item.split(",") if g.strip()]
                start = _parse_datetime(query.get("start", [""])[0], "开始时间")
                end = _parse_datetime(query.get("end", [""])[0], "结束时间")
                fmt = str(query.get("format", ["md"])[0] or "md")
                keyword = str(query.get("keyword", [""])[0] or "")
                sender = str(query.get("sender", [""])[0] or "")
                wants_gzip = "gzip" in str(self.headers.get("Accept-Encoding") or "").lower()
                body, ext, mime, safe, use_gzip = manager.export_messages_bytes(
                    group_ids, start, end, fmt=fmt, keyword=keyword, sender=sender, accept_gzip=wants_gzip,
                )
                self.send_response(200)
                self.send_header("Content-Type", mime)
                if use_gzip:
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Vary", "Accept-Encoding")
                self.send_header(
                    "Content-Disposition",
                    f'attachment; filename="chatlog.{ext}"; filename*=UTF-8\'\'{urllib.parse.quote(safe)}',
                )
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self._send_security_headers()
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/api/summary/bookmarks":
                return self._json({
                    "bookmarks": manager.get_summary_bookmarks(),
                    "templates": list_summary_templates(manager._custom_templates()),
                })
            if path == "/api/summary/jobs":
                return self._json({"jobs": manager.list_summary_jobs()})
            if path == "/api/summary/job":
                job_id = query.get("id", [""])[0]
                job = manager.get_summary_job(job_id)
                if not job:
                    raise ValueError("未找到总结任务")
                return self._json(job)
            if path == "/api/summary/download":
                job_id = query.get("id", [""])[0]
                group_id = query.get("group_id", [""])[0]
                fmt = str(query.get("format", ["md"])[0] or "md").strip().lower()
                anonymize = str(query.get("anonymize", ["0"])[0] or "").strip().lower() in {"1", "true", "yes"}
                result = manager.get_summary_result(job_id, group_id)
                if not result:
                    raise ValueError("未找到可导出的总结")
                raw_summary_meta = result.get("summary") or {}
                summary_meta = anonymize_summary(raw_summary_meta) if anonymize else raw_summary_meta
                if fmt == "html":
                    text = summary_to_html(summary_meta)
                    ext = "html"
                    mime = "text/html; charset=utf-8"
                elif fmt == "json":
                    text = json.dumps(summary_meta, ensure_ascii=False, indent=2) + "\n"
                    ext = "json"
                    mime = "application/json; charset=utf-8"
                elif fmt == "wechat":
                    text = (
                        summary_to_wechat_text(summary_meta)
                        if anonymize
                        else (result.get("wechat_text") or summary_to_wechat_text(summary_meta))
                    )
                    ext = "txt"
                    mime = "text/plain; charset=utf-8"
                elif fmt == "obsidian":
                    text = summary_to_obsidian_markdown(summary_meta)
                    ext = "md"
                    mime = "text/markdown; charset=utf-8"
                elif fmt == "txt":
                    md_source = summary_to_markdown(summary_meta) if anonymize else result["markdown"]
                    text = _markdown_to_plain_text(md_source)
                    ext = "txt"
                    mime = "text/plain; charset=utf-8"
                else:
                    text = summary_to_markdown(summary_meta) if anonymize else result["markdown"]
                    ext = "md"
                    mime = "text/markdown; charset=utf-8"
                body = text.encode("utf-8")
                del text
                use_gzip = (
                    len(body) >= 32_768
                    and "gzip" in str(self.headers.get("Accept-Encoding") or "").lower()
                )
                if use_gzip:
                    body = gzip.compress(body, compresslevel=1)
                group_part = _sanitize_filename_part(summary_meta.get("group_name", ""), "群聊总结")
                start_part = str(summary_meta.get("start") or "")[:10]
                end_part = str(summary_meta.get("end") or "")[:10]
                date_part = f"_{start_part}_{end_part}" if start_part and end_part else ""
                anon_tag = "_脱敏分享" if anonymize else ""
                safe = (
                    f"{group_part}{date_part}{anon_tag}_总结.{ext}"
                    if summary_meta.get("group_name")
                    else f"群聊总结{anon_tag}.{ext}"
                )
                self.send_response(200)
                self.send_header("Content-Type", mime)
                if use_gzip:
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Vary", "Accept-Encoding")
                self.send_header(
                    "Content-Disposition",
                    f'attachment; filename="summary.{ext}"; filename*=UTF-8\'\'{urllib.parse.quote(safe)}',
                )
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self._send_security_headers(is_html=(ext == "html"))
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/api/summary/download-all":
                job_id = query.get("id", [""])[0]
                fmt = str(query.get("format", ["md"])[0] or "md").strip().lower()
                anonymize = str(query.get("anonymize", ["0"])[0] or "").strip().lower() in {"1", "true", "yes"}
                job = manager.get_summary_job(job_id)
                if not job or not (job.get("results") or {}):
                    raise ValueError("未找到可打包导出的总结")
                raw_results = job.get("results") or {}
                ordered_items = [
                    item for gid, item in raw_results.items() if gid == "__combined__" and isinstance(item, dict)
                ] + [
                    item for gid, item in raw_results.items() if gid != "__combined__" and isinstance(item, dict)
                ]
                if fmt == "html":
                    metas = [
                        anonymize_summary(item.get("summary") or {}) if anonymize else (item.get("summary") or {})
                        for item in ordered_items
                        if isinstance(item.get("summary"), dict)
                    ]
                    if not metas:
                        raise ValueError("当前任务没有可导出的总结内容")
                    merged_text = summaries_to_html(metas)
                    block_count = len(metas)
                    ext = "html"
                    mime = "text/html; charset=utf-8"
                else:
                    blocks: List[str] = []
                    for item in ordered_items:
                        raw_meta = item.get("summary") or {}
                        meta = anonymize_summary(raw_meta) if anonymize else raw_meta
                        if fmt == "wechat":
                            chunk_txt = (
                                summary_to_wechat_text(meta)
                                if anonymize
                                else (item.get("wechat_text") or summary_to_wechat_text(meta))
                            )
                        elif fmt == "obsidian":
                            chunk_txt = summary_to_obsidian_markdown(meta)
                        else:
                            chunk_txt = summary_to_markdown(meta) if anonymize else (item.get("markdown") or summary_to_markdown(meta))
                        if chunk_txt and chunk_txt.strip():
                            blocks.append(chunk_txt.strip())
                    if not blocks:
                        raise ValueError("当前任务没有可导出的总结内容")
                    sep = "\n\n────────────\n\n" if fmt == "wechat" else "\n\n---\n\n"
                    merged_text = sep.join(blocks) + "\n"
                    block_count = len(blocks)
                    ext = "txt" if fmt == "wechat" else "md"
                    mime = "text/plain; charset=utf-8" if fmt == "wechat" else "text/markdown; charset=utf-8"
                body = merged_text.encode("utf-8")
                del merged_text
                use_gzip = (
                    len(body) >= 32_768
                    and "gzip" in str(self.headers.get("Accept-Encoding") or "").lower()
                )
                if use_gzip:
                    body = gzip.compress(body, compresslevel=1)
                anon_tag = "_脱敏分享" if anonymize else ""
                safe = f"全部群聊总结_{block_count}群{anon_tag}.{ext}"
                self.send_response(200)
                self.send_header("Content-Type", mime)
                if use_gzip:
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Vary", "Accept-Encoding")
                self.send_header(
                    "Content-Disposition",
                    f'attachment; filename="summaries.{ext}"; filename*=UTF-8\'\'{urllib.parse.quote(safe)}',
                )
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self._send_security_headers(is_html=(ext == "html"))
                self.end_headers()
                self.wfile.write(body)
                return

            file_path = (STATIC_DIR / ("index.html" if path in ("", "/") else path.lstrip("/"))).resolve()
            if file_path.exists() and file_path.is_file() and STATIC_DIR in file_path.parents:
                etag, content_type, raw_content, gz_content = _load_static_asset_cached(file_path)
                is_html = content_type.startswith("text/html")
                if self.headers.get("If-None-Match") == etag:
                    self.send_response(304)
                    self.send_header("ETag", etag)
                    self.send_header("Cache-Control", "no-cache")
                    self._send_security_headers(is_html=is_html)
                    self.end_headers()
                    return
                use_gzip = (
                    gz_content is not None
                    and "gzip" in str(self.headers.get("Accept-Encoding") or "").lower()
                )
                payload = gz_content if use_gzip else raw_content
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                if use_gzip:
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Vary", "Accept-Encoding")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "no-cache")
                self._send_security_headers(is_html=is_html)
                self.end_headers()
                self.wfile.write(payload)
                return
            if path.startswith("/api/"):
                return self._json({"success": False, "message": "接口不存在"}, 404)
            self.send_error(404)
        except Exception as exc:
            self._error(exc)

    def do_DELETE(self):
        path = urllib.parse.urlparse(self.path).path
        if not self._validate_request_security(path=path, is_mutation=True):
            return
        manager = self._state
        try:
            if path == "/mcp":
                if self._check_mcp_auth(manager) is None:
                    return
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self._send_security_headers()
                self.end_headers()
                return
            self.send_error(404)
        except Exception as exc:
            self._error(exc)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if not self._validate_request_security(path=path, is_mutation=True):
            return

        manager = self._state
        try:
            if path == "/mcp":
                # Enforce MCP enablement & Bearer auth BEFORE reading/parsing up to 2 MB of untrusted JSON.
                mcp_cfg = self._check_mcp_auth(manager)
                if mcp_cfg is None:
                    return
                try:
                    raw_payload = self._raw_json_payload()
                except (json.JSONDecodeError, UnicodeDecodeError):
                    return self._json(
                        {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
                        400,
                        close=True,
                    )
                from core.mcp_server import handle_mcp_payload
                rpc_resp = handle_mcp_payload(manager, raw_payload, redact_pii=bool(mcp_cfg.get("redact_pii", True)))
                if rpc_resp is None:
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self._send_security_headers()
                    self.end_headers()
                    return
                return self._json(rpc_resp, 200)
            payload = self._payload()
            if path == "/api/wechat/connect":
                return self._json(manager.connect(str(payload.get("account") or "")))
            if path == "/api/wechat/disconnect":
                manager.disconnect()
                return self._json({"success": True})
            if path == "/api/wechat/relaunch-admin":
                if not getattr(sys, "frozen", False):
                    raise ValueError("源码运行时请手动以管理员身份启动终端")
                shell32 = ctypes.WinDLL("shell32", use_last_error=True)
                shell32.ShellExecuteW.argtypes = [
                    ctypes.c_void_p,
                    ctypes.c_wchar_p,
                    ctypes.c_wchar_p,
                    ctypes.c_wchar_p,
                    ctypes.c_wchar_p,
                    ctypes.c_int,
                ]
                shell32.ShellExecuteW.restype = ctypes.c_void_p
                result = shell32.ShellExecuteW(
                    None,
                    "runas",
                    sys.executable,
                    f"--wait-pid {os.getpid()}",
                    str(Path(sys.executable).parent),
                    1,
                )
                if int(result or 0) <= 32:
                    raise RuntimeError("未能请求管理员权限")
                manager.should_exit = True
                return self._json({"success": True, "message": "正在以管理员身份重新启动"})
            if path == "/api/groups/select":
                raw_groups = payload.get("groups")
                if raw_groups is not None and not isinstance(raw_groups, list):
                    raise ValueError("群聊列表格式无效")
                manager.select_groups([item for item in (raw_groups or []) if isinstance(item, dict)])
                return self._json({"success": True})
            if path == "/api/settings/chat-scope":
                inc_priv = bool(payload.get("include_private_chats", False))
                manager.settings.set("include_private_chats", inc_priv)
                groups_list = []
                with manager._lock:
                    conn_gen = getattr(manager, "_conn_generation", 0)
                with manager._db_read_guard():
                    if getattr(manager.reader, "connected", False):
                        try:
                            refreshed = manager.reader.groups(include_private=inc_priv)
                        except TypeError:
                            refreshed = manager.reader.groups()
                    else:
                        refreshed = None
                if refreshed is not None:
                    with manager._lock:
                        if getattr(manager, "_conn_generation", 0) == conn_gen:
                            manager.groups = {item["id"]: item for item in refreshed}
                            groups_list = list(manager.groups.values())
                return self._json({"success": True, "include_private_chats": inc_priv, "groups": groups_list})
            if path == "/api/providers/discover-local":
                return self._json({"success": True, "discovered": discover_local_llms()})
            if path == "/api/mcp/save":
                saved = manager.settings.set_mcp(
                    enabled=payload.get("enabled") if "enabled" in payload else None,
                    redact_pii=payload.get("redact_pii") if "redact_pii" in payload else None,
                    rotate_token=bool(payload.get("rotate_token", False)),
                )
                return self._json({"success": True, **saved})
            if path == "/api/mcp/config":
                cfg = manager.settings.mcp_config()
                if not cfg.get("token"):
                    manager.settings.set_mcp(rotate_token=True)
                    cfg = manager.settings.mcp_config()
                endpoint = f"http://127.0.0.1:{self._server_port}/mcp"
                client_json = {
                    "mcpServers": {
                        "wechat-ai-summary": {
                            "url": endpoint,
                            "headers": {
                                "Authorization": f"Bearer {cfg['token']}"
                            },
                        }
                    }
                }
                return self._json({
                    "success": True,
                    "enabled": bool(cfg.get("enabled")),
                    "endpoint": endpoint,
                    "config_json": json.dumps(client_json, ensure_ascii=False, indent=2),
                })
            if path == "/api/monitor/start":
                return self._json(manager.start_monitoring())
            if path == "/api/monitor/stop":
                return self._json(manager.stop_monitoring())
            if path == "/api/messages/live/clear":
                with manager._lock:
                    manager.live_messages.clear()
                    manager.live_version = getattr(manager, "live_version", 0) + 1
                return self._json({"success": True})
            if path == "/api/providers/save":
                provider = manager.settings.upsert_provider(payload)
                if not manager.settings.get("active_provider_id"):
                    manager.settings.set("active_provider_id", provider["id"])
                manager._ensure_summary_job_state()
                with manager._summary_job_lock:
                    manager._preflight_ok_cache.clear()
                return self._json({"success": True, "provider": provider})
            if path == "/api/providers/delete":
                manager.settings.delete_provider(str(payload.get("id") or ""))
                manager._ensure_summary_job_state()
                with manager._summary_job_lock:
                    manager._preflight_ok_cache.clear()
                return self._json({"success": True})
            if path == "/api/providers/models":
                models = manager._client(str(payload.get("id") or "")).list_models()
                return self._json({"success": True, "models": models})
            if path == "/api/providers/test":
                client = manager._client(str(payload.get("id") or ""))
                t0 = time.monotonic()
                if client.profile.get("model"):
                    response = client.chat(
                        "你是连接测试助手。",
                        "只回复：连接成功",
                        timeout=min(client.timeout, 30),
                        max_attempts=1,
                    )
                    elapsed_ms = round((time.monotonic() - t0) * 1000)
                    cleaned = _strip_reasoning_blocks(str(response.get("content") or "")) or "连接成功"
                    return self._json({"success": True, "message": f"{cleaned[:80]}（{elapsed_ms}ms）"})
                models = client.list_models()
                elapsed_ms = round((time.monotonic() - t0) * 1000)
                return self._json({"success": True, "message": f"连接成功，可用模型 {len(models)} 个（{elapsed_ms}ms）"})
            if path == "/api/proxy/save":
                manager.settings.set_proxy(payload.get("url", ""), payload.get("username", ""), payload.get("password"), clear_password=bool(payload.get("clear_password")))
                return self._json({"success": True})
            if path == "/api/webhook/save":
                saved = manager.settings.set_webhook(
                    kind=str(payload.get("kind") or "wecom"),
                    url=payload.get("url"),
                    secret=payload.get("secret"),
                    auto_schedule=payload.get("auto_schedule") if "auto_schedule" in payload else None,
                    notify_watch=payload.get("notify_watch") if "notify_watch" in payload else None,
                    clear_url=bool(payload.get("clear_url")),
                    clear_secret=bool(payload.get("clear_secret")),
                )
                return self._json({"success": True, **saved})
            if path == "/api/webhook/test":
                if payload.get("url") or payload.get("kind") or payload.get("secret"):
                    manager.settings.set_webhook(
                        kind=str(payload.get("kind") or manager.settings.get("webhook_kind", "wecom")),
                        url=payload.get("url"),
                        secret=payload.get("secret"),
                        auto_schedule=payload.get("auto_schedule") if "auto_schedule" in payload else None,
                        notify_watch=payload.get("notify_watch") if "notify_watch" in payload else None,
                    )
                res = manager.push_webhook(
                    f"{APP_NAME} · Webhook 连接测试",
                    f"### 🐳 {APP_NAME} v{APP_VERSION}\n\nWebhook 通道测试成功！后续可一键推送群聊总结与实时关键词提醒。",
                    plain_text=f"【{APP_NAME} v{APP_VERSION}】Webhook 通道测试成功！",
                    group_name="测试消息",
                    event="test",
                )
                return self._json(res)
            if path == "/api/summary/push-webhook":
                job_id = str(payload.get("id") or payload.get("job_id") or "").strip()
                group_id = str(payload.get("group_id") or "").strip()
                return self._json(manager.push_summary_to_webhook(job_id, group_id))
            if path == "/api/summary/combine":
                job_id = str(payload.get("id") or payload.get("job_id") or "").strip()
                provider_id = str(payload.get("provider_id") or "").strip()
                custom_prompt = str(payload.get("custom_prompt") or "").strip()[:800]
                force_refresh = bool(payload.get("force_refresh", False))
                return self._json(manager.combine_summary_job(
                    job_id, provider_id=provider_id, custom_prompt=custom_prompt, force_refresh=force_refresh,
                ))
            if path == "/api/summary/retry-group":
                job_id = str(payload.get("id") or payload.get("job_id") or "").strip()
                group_id = str(payload.get("group_id") or "").strip()
                return self._json(manager.retry_summary_group(job_id, group_id))
            if path == "/api/summary/text":
                raw_text = str(payload.get("text") or "")
                title = str(payload.get("title") or "粘贴文本")
                provider_id = str(payload.get("provider_id") or "")
                template_id = str(payload.get("template_id") or "").strip().lower()
                custom_prompt = str(payload.get("custom_prompt") or "").strip()[:1000]
                redact_pii = bool(payload.get("redact_pii", manager.settings.get("redact_pii", False)))
                return self._json(
                    manager.summarize_pasted_text(
                        raw_text,
                        title,
                        provider_id,
                        template_id=template_id,
                        custom_prompt=custom_prompt,
                        redact_pii=redact_pii,
                    )
                )
            if path == "/api/summary/save-vault":
                job_id = str(payload.get("id") or payload.get("job_id") or "").strip()
                group_id = str(payload.get("group_id") or "").strip()
                vault_dir = str(payload.get("vault_dir") or "").strip()
                return self._json(manager.save_summary_to_vault(job_id, group_id, vault_dir_override=vault_dir))
            if path == "/api/settings/vault":
                raw_dir = str(payload.get("vault_dir") or "").replace("\x00", "").strip()
                auto_sched = bool(payload.get("vault_auto_schedule", False))
                resolved_dir = ""
                if raw_dir:
                    p = Path(raw_dir).expanduser().resolve()
                    if not p.exists() or not p.is_dir():
                        raise ValueError(f"归档目录不存在或不是有效文件夹：{p}")
                    resolved_dir = str(p)
                manager.settings.update({
                    "vault_dir": resolved_dir,
                    "vault_auto_schedule": bool(auto_sched and resolved_dir),
                })
                return self._json({
                    "success": True,
                    "vault_dir": resolved_dir,
                    "vault_auto_schedule": bool(auto_sched and resolved_dir),
                })
            if path == "/api/settings/poster-theme":
                theme = str(payload.get("poster_theme") or "deepseek").strip().lower()
                if theme not in {"deepseek", "newspaper", "minimal", "terminal"}:
                    raise ValueError("不支持的海报风格")
                manager.settings.set("poster_theme", theme)
                return self._json({"success": True, "poster_theme": theme})
            if path == "/api/settings/autostart":
                return self._json({"success": True, **set_autostart(bool(payload.get("enabled")))})
            if path == "/api/settings/import":
                raw_settings = payload.get("settings")
                if not isinstance(raw_settings, dict):
                    raise ValueError("配置备份文件格式无效，缺少 settings 字段")
                updates: Dict[str, Any] = {}
                if "daily_summary_time" in raw_settings:
                    val_t = str(raw_settings.get("daily_summary_time") or "23:30")
                    datetime.strptime(val_t, "%H:%M")
                    updates["daily_summary_time"] = val_t
                if "schedule_enabled" in raw_settings:
                    updates["schedule_enabled"] = bool(raw_settings["schedule_enabled"])
                if "schedule_mode" in raw_settings:
                    sm = str(raw_settings.get("schedule_mode") or "daily").strip().lower()
                    if sm in {"daily", "weekdays", "weekly"}:
                        updates["schedule_mode"] = sm
                if "schedule_weekday" in raw_settings:
                    try:
                        updates["schedule_weekday"] = int(raw_settings["schedule_weekday"]) % 7
                    except (TypeError, ValueError):
                        pass
                if "ignored_senders" in raw_settings:
                    updates["ignored_senders"] = _parse_watch_keywords(raw_settings.get("ignored_senders"))
                if "ignored_keywords" in raw_settings:
                    updates["ignored_keywords"] = _parse_watch_keywords(raw_settings.get("ignored_keywords"))
                imported_custom_tpls: Optional[List[Dict[str, str]]] = None
                if isinstance(raw_settings.get("custom_templates"), list):
                    cleaned_tpls: List[Dict[str, str]] = []
                    seen_tids = set()
                    for item in raw_settings["custom_templates"][:20]:
                        if not isinstance(item, dict):
                            continue
                        tid = str(item.get("id") or "").strip().lower()
                        name = str(item.get("name") or "").replace("\x00", "").strip()[:30]
                        instr = str(item.get("instruction") or "").replace("\x00", "").strip()[:1000]
                        if not tid or not tid.startswith("custom_") or tid in seen_tids or not name or not instr:
                            continue
                        seen_tids.add(tid)
                        desc = str(item.get("description") or instr[:48]).replace("\x00", "").strip()[:80]
                        cleaned_tpls.append({"id": tid, "name": name, "description": desc, "instruction": instr})
                    updates["custom_templates"] = cleaned_tpls
                    imported_custom_tpls = cleaned_tpls
                valid_tpl_ids = set(SUMMARY_TEMPLATES.keys())
                for item in (imported_custom_tpls if imported_custom_tpls is not None else manager._custom_templates()):
                    tid = str(item.get("id") or "").strip().lower()
                    if tid:
                        valid_tpl_ids.add(tid)
                if "summary_template" in raw_settings:
                    tpl = str(raw_settings.get("summary_template") or "general").strip().lower()
                    if tpl in valid_tpl_ids:
                        updates["summary_template"] = tpl
                if "custom_prompt" in raw_settings:
                    updates["custom_prompt"] = str(raw_settings.get("custom_prompt") or "").replace("\x00", "").strip()[:1000]
                if "redact_pii" in raw_settings:
                    updates["redact_pii"] = bool(raw_settings["redact_pii"])
                if isinstance(raw_settings.get("group_templates"), dict):
                    updates["group_templates"] = {
                        str(k).strip(): str(v).strip().lower()
                        for k, v in raw_settings["group_templates"].items()
                        if str(k).strip() and str(v).strip().lower() in valid_tpl_ids
                    }
                if "watch_keywords" in raw_settings:
                    updates["watch_keywords"] = _parse_watch_keywords(raw_settings.get("watch_keywords"))
                if "watch_notify_desktop" in raw_settings:
                    updates["watch_notify_desktop"] = bool(raw_settings["watch_notify_desktop"])
                if "watch_notify_webhook" in raw_settings:
                    updates["watch_notify_webhook"] = bool(raw_settings["watch_notify_webhook"])
                if "watch_cooldown_seconds" in raw_settings:
                    try:
                        updates["watch_cooldown_seconds"] = max(10, min(int(raw_settings["watch_cooldown_seconds"]), 3600))
                    except (TypeError, ValueError):
                        pass
                if "webhook_kind" in raw_settings:
                    wk = str(raw_settings.get("webhook_kind") or "wecom").strip().lower()
                    if wk in WEBHOOK_KINDS:
                        updates["webhook_kind"] = wk
                if "webhook_auto_schedule" in raw_settings:
                    updates["webhook_auto_schedule"] = bool(raw_settings["webhook_auto_schedule"])
                if "poster_theme" in raw_settings:
                    pt = str(raw_settings.get("poster_theme") or "deepseek").strip().lower()
                    if pt in {"deepseek", "newspaper", "minimal", "terminal"}:
                        updates["poster_theme"] = pt
                if isinstance(raw_settings.get("selected_groups"), list):
                    updates["selected_groups"] = [
                        {"id": str(g.get("id") or "").strip(), "name": str(g.get("name") or "").strip()}
                        for g in raw_settings["selected_groups"]
                        if isinstance(g, dict) and str(g.get("id") or "").strip()
                    ][:100]
                if updates:
                    manager.settings.update(updates)
                if raw_settings.get("proxy_url"):
                    try:
                        manager.settings.set_proxy(
                            str(raw_settings.get("proxy_url") or ""),
                            str(raw_settings.get("proxy_username") or ""),
                        )
                    except ValueError:
                        pass
                imported_providers = 0
                raw_providers = payload.get("providers")
                if isinstance(raw_providers, list):
                    for item in raw_providers[:20]:
                        if not isinstance(item, dict):
                            continue
                        safe_item = {k: v for k, v in item.items() if k not in {"api_key", "proxy_password"}}
                        try:
                            manager.settings.upsert_provider(safe_item)
                            imported_providers += 1
                        except ValueError:
                            continue
                return self._json({
                    "success": True,
                    "imported_fields": len(updates),
                    "imported_providers": imported_providers,
                    "message": f"已导入 {len(updates)} 项配置与 {imported_providers} 个平台模板（出于安全原因不含密钥，请按需补填 API Key）",
                })
            if path == "/api/settings/watch-keywords":
                cleaned_kw = _parse_watch_keywords(payload.get("keywords", ""))
                updates: Dict[str, Any] = {"watch_keywords": cleaned_kw}
                if "notify_desktop" in payload:
                    updates["watch_notify_desktop"] = bool(payload.get("notify_desktop"))
                if "notify_webhook" in payload:
                    updates["watch_notify_webhook"] = bool(payload.get("notify_webhook"))
                if "cooldown_seconds" in payload and payload.get("cooldown_seconds") not in (None, ""):
                    try:
                        updates["watch_cooldown_seconds"] = max(10, min(int(payload["cooldown_seconds"]), 3600))
                    except (TypeError, ValueError):
                        raise ValueError("提醒冷却时间必须为 10–3600 之间的整数（秒）") from None
                manager.settings.update(updates)
                return self._json({"success": True, **updates})
            if path == "/api/settings/group-templates":
                raw_map = payload.get("group_templates")
                if not isinstance(raw_map, dict):
                    raise ValueError("分群模板配置格式无效")
                merged_map = dict(manager.settings.get("group_templates", {}) or {})
                valid_tpl_ids = manager._valid_template_ids()
                for raw_gid, raw_tpl in raw_map.items():
                    gid = str(raw_gid or "").strip()
                    if not gid:
                        continue
                    tpl = str(raw_tpl or "").strip().lower()
                    if not tpl or tpl == "auto":
                        merged_map.pop(gid, None)
                    elif tpl in valid_tpl_ids:
                        merged_map[gid] = tpl
                    else:
                        raise ValueError(f"不支持的总结模板：{tpl}")
                manager.settings.set("group_templates", merged_map)
                return self._json({"success": True, "group_templates": merged_map})
            if path == "/api/settings/filters":
                senders = _parse_watch_keywords(payload.get("ignored_senders", ""))
                keywords = _parse_watch_keywords(payload.get("ignored_keywords", ""))
                manager.settings.update({
                    "ignored_senders": senders,
                    "ignored_keywords": keywords,
                })
                return self._json({
                    "success": True,
                    "ignored_senders": senders,
                    "ignored_keywords": keywords,
                })
            if path == "/api/templates/save":
                name = str(payload.get("name") or "").replace("\x00", "").strip()[:30]
                instruction = str(payload.get("instruction") or "").replace("\x00", "").strip()[:1000]
                if not name:
                    raise ValueError("请输入自定义模板名称")
                if not instruction:
                    raise ValueError("请输入自定义模板指令内容")
                desc = str(payload.get("description") or instruction[:48]).replace("\x00", "").strip()[:80]
                raw_id = str(payload.get("id") or "").strip().lower()
                tid = raw_id if raw_id and raw_id.startswith("custom_") else f"custom_{uuid.uuid4().hex[:8]}"
                existing = list(manager._custom_templates())
                updated_item = {"id": tid, "name": name, "description": desc, "instruction": instruction}
                for idx, item in enumerate(existing):
                    if str(item.get("id") or "").strip().lower() == tid:
                        existing[idx] = updated_item
                        break
                else:
                    if len(existing) >= 20:
                        raise ValueError("最多支持保存 20 个自定义模板")
                    existing.append(updated_item)
                manager.settings.set("custom_templates", existing)
                return self._json({
                    "success": True,
                    "template": updated_item,
                    "templates": list_summary_templates(existing),
                })
            if path == "/api/templates/delete":
                tid = str(payload.get("id") or "").strip().lower()
                if not tid or tid in SUMMARY_TEMPLATES:
                    raise ValueError("内置模板不可删除")
                existing = [
                    item for item in manager._custom_templates()
                    if str(item.get("id") or "").strip().lower() != tid
                ]
                updates: Dict[str, Any] = {"custom_templates": existing}
                if str(manager.settings.get("summary_template") or "").strip().lower() == tid:
                    updates["summary_template"] = "general"
                gt = dict(manager.settings.get("group_templates", {}) or {})
                cleaned_gt = {k: v for k, v in gt.items() if str(v).strip().lower() != tid}
                if cleaned_gt != gt:
                    updates["group_templates"] = cleaned_gt
                manager.settings.update(updates)
                return self._json({
                    "success": True,
                    "templates": list_summary_templates(existing),
                })
            if path == "/api/update/check":
                return self._json(manager.updater.check())
            if path == "/api/update/stage":
                checked = manager.updater.check()
                if not checked.get("available"):
                    return self._json(checked)
                staged = manager.updater.stage(checked["asset"])
                return self._json({
                    "success": True,
                    "path": _scrub_sensitive_text(staged),
                    "message": "更新包已验证并下载；退出应用后解压覆盖即可，当前版本可作为回滚副本",
                })
            if path == "/api/messages/search":
                start = _parse_datetime(payload.get("start"), "开始时间")
                end = _parse_datetime(payload.get("end"), "结束时间")
                raw_group_ids = payload.get("group_ids")
                if raw_group_ids is not None and not isinstance(raw_group_ids, list):
                    raise ValueError("群聊列表格式无效")
                group_ids = [str(gid).strip() for gid in (raw_group_ids or []) if str(gid or "").strip()]
                keyword = str(payload.get("keyword") or "")
                sender = str(payload.get("sender") or "")
                try:
                    limit = int(payload.get("limit") or 200)
                except (TypeError, ValueError):
                    limit = 200
                return self._json(
                    manager.search_messages(group_ids, start, end, keyword, sender=sender, limit=limit)
                )
            if path == "/api/messages/resources":
                start = _parse_datetime(payload.get("start"), "开始时间")
                end = _parse_datetime(payload.get("end"), "结束时间")
                raw_group_ids = payload.get("group_ids")
                if raw_group_ids is not None and not isinstance(raw_group_ids, list):
                    raise ValueError("群聊列表格式无效")
                group_ids = [str(gid).strip() for gid in (raw_group_ids or []) if str(gid or "").strip()]
                resource_type = str(payload.get("resource_type") or "all").strip().lower()
                try:
                    limit = int(payload.get("limit") or 200)
                except (TypeError, ValueError):
                    limit = 200
                redact_pii = bool(payload.get("redact_pii", False))
                return self._json(
                    manager.extract_resources(
                        group_ids, start, end,
                        resource_type=resource_type, limit=limit, redact_pii=redact_pii,
                    )
                )
            if path == "/api/chat/ask":
                start = _parse_datetime(payload.get("start"), "开始时间")
                end = _parse_datetime(payload.get("end"), "结束时间")
                raw_group_ids = payload.get("group_ids")
                if raw_group_ids is not None and not isinstance(raw_group_ids, list):
                    raise ValueError("群聊列表格式无效")
                group_ids = [str(gid).strip() for gid in (raw_group_ids or []) if str(gid or "").strip()]
                provider_id = str(payload.get("provider_id") or "")
                question = str(payload.get("question") or "")
                redact_pii = bool(payload.get("redact_pii", manager.settings.get("redact_pii", False)))
                raw_history = payload.get("history")
                history = raw_history if isinstance(raw_history, list) else None
                return self._json(
                    manager.ask_messages(
                        group_ids, start, end, provider_id, question,
                        redact_pii=redact_pii, history=history,
                    )
                )
            if path == "/api/summary/run":
                start = _parse_datetime(payload.get("start"), "开始时间")
                end = _parse_datetime(payload.get("end"), "结束时间")
                if end <= start:
                    raise ValueError("结束时间必须晚于开始时间")
                raw_group_ids = payload.get("group_ids")
                if raw_group_ids is not None and not isinstance(raw_group_ids, list):
                    raise ValueError("群聊列表格式无效")
                group_ids = [str(gid).strip() for gid in (raw_group_ids or []) if str(gid or "").strip()]
                provider_id = str(payload.get("provider_id") or "")
                template_id = str(payload.get("template_id") or "").strip().lower()
                custom_prompt = str(payload.get("custom_prompt") or "").strip()[:1000]
                keyword = str(payload.get("keyword") or "").strip()[:120]
                recent_limit = payload.get("recent_limit")
                has_redact = "redact_pii" in payload
                redact_pii = bool(payload.get("redact_pii")) if has_redact else None
                kwargs: Dict[str, Any] = {"automatic": False}
                if template_id:
                    kwargs["template_id"] = template_id
                if custom_prompt:
                    kwargs["custom_prompt"] = custom_prompt
                if keyword:
                    kwargs["keyword"] = keyword
                if recent_limit not in (None, "", 0, "0"):
                    kwargs["recent_limit"] = recent_limit
                if redact_pii is not None:
                    kwargs["redact_pii"] = redact_pii
                if bool(payload.get("force_refresh", False)):
                    kwargs["force_refresh"] = True
                job_id = manager.start_summary_job(
                    group_ids, start, end,
                    provider_id, **kwargs,
                )
                updates: Dict[str, Any] = {}
                if provider_id and manager.settings.get("active_provider_id") != provider_id:
                    known = {item.get("id") for item in manager.settings.list_providers()}
                    if provider_id in known:
                        updates["active_provider_id"] = provider_id
                if template_id and template_id in manager._valid_template_ids() and manager.settings.get("summary_template") != template_id:
                    updates["summary_template"] = template_id
                if "custom_prompt" in payload and manager.settings.get("custom_prompt", "") != custom_prompt:
                    updates["custom_prompt"] = custom_prompt
                if has_redact and bool(manager.settings.get("redact_pii", False)) != bool(redact_pii):
                    updates["redact_pii"] = bool(redact_pii)
                if updates:
                    manager.settings.update(updates)
                return self._json({"success": True, "job_id": job_id})
            if path == "/api/summary/cancel":
                target_id = str(payload.get("id") or payload.get("job_id") or "")
                return self._json(manager.cancel_summary_job(target_id))
            if path == "/api/settings/active-provider":
                provider_id = str(payload.get("provider_id") or "").strip()
                if provider_id:
                    known = {item.get("id") for item in manager.settings.list_providers()}
                    if provider_id not in known:
                        raise ValueError("未找到指定的 AI 平台配置")
                manager.settings.set("active_provider_id", provider_id)
                return self._json({"success": True, "active_provider_id": provider_id})
            if path == "/api/settings/schedule":
                value = str(payload.get("time") or "23:30")
                datetime.strptime(value, "%H:%M")
                merged_backfill = dict(manager.settings.get("first_backfill", {}) or {})
                submitted_backfill = payload.get("first_backfill") or {}
                if isinstance(submitted_backfill, dict):
                    for raw_gid, raw_dt in submitted_backfill.items():
                        gid = str(raw_gid or "").strip()
                        if not gid:
                            continue
                        dt_text = str(raw_dt or "").strip()
                        if not dt_text:
                            merged_backfill.pop(gid, None)
                        else:
                            _parse_datetime(dt_text, "首次回溯时间")
                            merged_backfill[gid] = dt_text
                schedule_mode = str(payload.get("schedule_mode") or manager.settings.get("schedule_mode", "daily") or "daily").strip().lower()
                if schedule_mode not in {"daily", "weekdays", "weekly"}:
                    raise ValueError("不支持的定时频率模式")
                try:
                    schedule_weekday = int(payload.get("schedule_weekday", manager.settings.get("schedule_weekday", 4))) % 7
                except (TypeError, ValueError):
                    schedule_weekday = 4
                manager.settings.update({
                    "daily_summary_time": value,
                    "schedule_enabled": bool(payload.get("enabled")),
                    "schedule_mode": schedule_mode,
                    "schedule_weekday": schedule_weekday,
                    "active_provider_id": str(payload.get("provider_id") or ""),
                    "first_backfill": merged_backfill,
                })
                return self._json({"success": True})
            if path == "/api/report/excel":
                group_id = str(payload.get("group_id") or "")
                day = str(payload.get("date") or date.today().isoformat())
                raw_days = payload.get("days")
                try:
                    period_days = int(raw_days) if raw_days not in (None, "", "day") else 1
                except (TypeError, ValueError):
                    period_days = 1
                include_messages = payload.get("include_messages", True)
                if isinstance(include_messages, str):
                    include_messages = include_messages.strip().lower() not in {"0", "false", "no"}
                else:
                    include_messages = bool(include_messages)
                storage = getattr(manager, "storage", None)
                cached_fast_path = False

                # Ultra-fast SQLite cache path (<2 ms, zero WeChat DB reads):
                # 1) Multi-day period leaderboard (e.g. 7-day / 30-day)
                # 2) Summary-only Excel for an already-cached historical day (< today)
                if period_days > 1:
                    if storage is None:
                        raise ValueError("当前未初始化统计缓存数据库")
                    period_days = max(2, min(period_days, 90))
                    summary, covered = storage.get_period_summary(group_id, days=period_days)
                    if summary is None or covered <= 0 or summary.total_messages <= 0:
                        raise ValueError(f"近 {period_days} 天暂无已缓存的统计数据，请先在单日模式下查看或刷新统计")
                    path_out = manager.reporter.export_to_excel(summary, None)
                    cached_fast_path = True
                else:
                    target = date.fromisoformat(day)
                    cached_summary = (
                        storage.get_daily_summary(group_id, day)
                        if (not include_messages and storage is not None and day < date.today().isoformat())
                        else None
                    )
                    if cached_summary is not None and cached_summary.total_messages > 0:
                        path_out = manager.reporter.export_to_excel(cached_summary, None)
                        cached_fast_path = True
                    else:
                        if not manager.reader.connected:
                            raise ValueError("请先连接微信账号")
                        group = manager._group(group_id)
                        start, end = datetime.combine(target, dt_time.min), datetime.combine(target, dt_time.max)
                        with manager._db_read_guard():
                            messages = manager.reader.read_range(group_id, group["name"], start, end)
                        try:
                            is_sys = manager.engine.is_system_message
                            messages = manager._apply_noise_filters([
                                m for m in messages if not is_sys(m.content, m.msg_type)
                            ])
                            if not messages:
                                raise ValueError("该日期没有文字消息")
                            summary = manager.engine.compute_daily_summary(
                                messages, group["name"], day, assume_filtered=True,
                            )
                            if storage is not None:
                                storage.replace_daily_summary(group_id, summary)
                            path_out = manager.reporter.export_to_excel(
                                summary, messages if include_messages else None,
                            )
                        finally:
                            messages.clear()
                try:
                    os.startfile(path_out)
                except OSError:
                    pass
                return self._json({
                    "success": True,
                    "filename": path_out.name,
                    "path": _scrub_sensitive_text(path_out),
                    "cached_fast_path": cached_fast_path,
                })
            if path == "/api/report/open-folder":
                REPORTS_DIR.mkdir(parents=True, exist_ok=True)
                if not hasattr(os, "startfile"):
                    raise ValueError("当前系统不支持自动打开目录")
                os.startfile(REPORTS_DIR.resolve())
                return self._json({"success": True})
            if path == "/api/logs/open-folder":
                LOGS_DIR.mkdir(parents=True, exist_ok=True)
                if not hasattr(os, "startfile"):
                    raise ValueError("当前系统不支持自动打开目录")
                os.startfile(LOGS_DIR.resolve())
                return self._json({"success": True})
            if path == "/api/storage/prune":
                try:
                    keep_days = int(payload.get("keep_days") or 365)
                except (TypeError, ValueError):
                    keep_days = 365
                removed = (
                    manager.storage.prune_old_stats(keep_days=keep_days)
                    if hasattr(manager.storage, "prune_old_stats")
                    else 0
                )
                if hasattr(manager.storage, "checkpoint_wal"):
                    manager.storage.checkpoint_wal("TRUNCATE")
                return self._json({
                    "success": True,
                    "removed_days": removed,
                    "keep_days": max(7, min(keep_days, 3650)),
                    "message": f"已清理 {removed} 条过期聚合统计缓存并压缩 WAL 日志",
                })
            if path == "/api/shutdown":
                manager.should_exit = True
                return self._json({"success": True})
            if path.startswith("/api/"):
                return self._json({"success": False, "message": "接口不存在"}, 404)
            self.send_error(404)
        except Exception as exc:
            self._error(exc)


class _LocalHTTPServer(ThreadingHTTPServer):
    """Local HTTP server whose worker threads never block graceful process exit."""

    daemon_threads = True
    allow_reuse_address = sys.platform != "win32"

    def server_bind(self):
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def create_gui_server(
    port: int = 18989,
    *,
    session_token: Optional[str] = None,
    state_manager: Optional[GUIStateManager] = None,
) -> ThreadingHTTPServer:
    """Create a configured local-only dashboard HTTP server."""
    manager = state_manager if state_manager is not None else state
    manager.ensure_scheduler_started()
    server = _LocalHTTPServer(("127.0.0.1", port), AppHTTPRequestHandler)
    server.state_manager = manager
    server.session_token = str(session_token or "")
    return server


def run_gui_server(
    port: int = 18989,
    restore_saved_session: bool = True,
    *,
    session_token: Optional[str] = None,
    require_token: bool = False,
):
    token = session_token if session_token is not None else (secrets.token_urlsafe(32) if require_token else "")
    server = create_gui_server(port, session_token=token)
    if restore_saved_session:
        state.restore_saved_session_async()
    server.serve_forever()


if __name__ == "__main__":
    startup_token = secrets.token_urlsafe(32)
    print(f"Dashboard URL: http://127.0.0.1:18989/?token={startup_token}")
    run_gui_server(session_token=startup_token)
