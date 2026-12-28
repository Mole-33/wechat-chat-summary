"""Application paths and non-secret defaults."""

from __future__ import annotations

import os
import sys
from pathlib import Path


APP_NAME = "微信群聊 AI 总结助手"
APP_VERSION = "1.8"
GITHUB_REPOSITORY = "Mole-33/wechat-chat-summary"

if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys.executable).resolve().parent
else:
    BASE_DIR = Path(__file__).resolve().parent

if os.getenv("WECHAT_AI_SUMMARY_HOME"):
    USER_DATA_DIR = Path(os.environ["WECHAT_AI_SUMMARY_HOME"]).expanduser().resolve()
elif getattr(sys, "frozen", False):
    local_app_data = os.getenv("LOCALAPPDATA") or os.getenv("APPDATA") or str(BASE_DIR)
    USER_DATA_DIR = Path(local_app_data) / "WeChatAISummary"
else:
    USER_DATA_DIR = BASE_DIR

DATA_DIR = USER_DATA_DIR / "data"
REPORTS_DIR = USER_DATA_DIR / "reports"
EXPORTS_DIR = USER_DATA_DIR / "exports"
LOGS_DIR = USER_DATA_DIR / "logs"
RUNTIME_DIR = Path(os.getenv("TEMP", str(BASE_DIR))) / "wechat-ai-summary-runtime"
SETTINGS_PATH = DATA_DIR / "settings.json"
SECRETS_PATH = DATA_DIR / "secrets.bin"
DB_PATH = DATA_DIR / "wechat_summary_stats.db"


def ensure_app_dirs() -> None:
    """Create persistent application directories on demand instead of at import time."""
    for directory in (DATA_DIR, REPORTS_DIR, LOGS_DIR):
        directory.mkdir(parents=True, exist_ok=True)


DEFAULT_CONFIG = {
    "poll_interval_seconds": 2.0,
    "filter_system_messages": True,
    "daily_summary_time": "23:30",
    "selected_account": "",
    "selected_groups": [],
    "active_provider_id": "",
    "proxy_url": "",
    "schedule_enabled": False,
    "first_backfill": {},
    "summary_template": "general",
    "custom_prompt": "",
    "redact_pii": False,
    "group_templates": {},
    "watch_keywords": [],
    "watch_notify_desktop": True,
    "watch_notify_webhook": False,
    "watch_cooldown_seconds": 60,
    "webhook_kind": "wecom",
    "webhook_auto_schedule": False,
    "vault_dir": "",
    "vault_auto_schedule": False,
    "poster_theme": "deepseek",
    "include_private_chats": False,
    "schedule_mode": "daily",
    "schedule_weekday": 4,
    "mcp_enabled": False,
    "mcp_redact_pii": True,
}

PROVIDER_DEFAULTS = {
    "openai": {"name": "OpenAI", "base_url": "https://api.openai.com/v1"},
    "deepseek": {"name": "DeepSeek", "base_url": "https://api.deepseek.com"},
    "kimi": {"name": "Kimi (Moonshot)", "base_url": "https://api.moonshot.cn/v1"},
    "gemini": {"name": "Google Gemini", "base_url": "https://generativelanguage.googleapis.com/v1beta/openai"},
    "qwen": {"name": "通义千问", "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1"},
    "zhipu": {"name": "智谱", "base_url": "https://open.bigmodel.cn/api/paas/v4"},
    "doubao": {"name": "豆包", "base_url": "https://ark.cn-beijing.volces.com/api/v3"},
    "siliconflow": {"name": "硅基流动", "base_url": "https://api.siliconflow.cn/v1"},
    "minimax": {"name": "MiniMax", "base_url": "https://api.minimax.cn/v1"},
    "openrouter": {"name": "OpenRouter", "base_url": "https://openrouter.ai/api/v1"},
    "custom": {"name": "自定义兼容接口", "base_url": ""},
}
