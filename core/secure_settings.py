"""Settings storage with Windows DPAPI protection for secrets."""

from __future__ import annotations

import ctypes
import json
import logging
import os
import secrets
import shutil
import threading
import time
import urllib.parse
import uuid
from ctypes import wintypes
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from config import DEFAULT_CONFIG, PROVIDER_DEFAULTS, SECRETS_PATH, SETTINGS_PATH
from core.webhook import WEBHOOK_KINDS, mask_webhook_url, validate_webhook_url


LOGGER = logging.getLogger("wechat_ai_summary")
_CRYPTPROTECT_UI_FORBIDDEN = 0x1
_OPTIONAL_PROVIDER_KEYS = (
    "chunk_token_limit",
    "merge_token_limit",
    "max_concurrency",
    "temperature",
    "json_mode",
    "allow_empty_api_key",
    "bypass_system_proxy",
)


def _parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in {"", "0", "false", "no", "off", "none"}
    return bool(value)


def _looks_like_api_key(value: str) -> bool:
    value = str(value or "").strip()
    return value.startswith(("sk-", "sk_")) and "://" not in value


def _valid_api_url(value: str) -> bool:
    raw = str(value or "").strip()
    if not raw or any(ch.isspace() or ord(ch) < 32 for ch in raw):
        return False
    try:
        parts = urllib.parse.urlsplit(raw)
        _ = parts.port
    except ValueError:
        return False
    return parts.scheme.lower() in {"http", "https"} and bool(parts.hostname)


def _read_bytes_with_retry(path: Path) -> bytes:
    """Retry brief Windows AV/indexer PermissionError locks when reading settings/secrets."""
    for attempt in range(5):
        try:
            return path.read_bytes()
        except PermissionError:
            if attempt >= 4:
                raise
            time.sleep(0.025 * (attempt + 1))
    return path.read_bytes()


def _normalize_provider_base_url(kind: str, value: str) -> str:
    """Repair known provider website URLs to their documented API base."""
    value = str(value or "").strip().rstrip("/")
    if kind != "siliconflow" or not _valid_api_url(value):
        return value
    try:
        hostname = (urllib.parse.urlsplit(value).hostname or "").lower().rstrip(".")
    except ValueError:
        return value
    if hostname == "siliconflow.cn" or hostname.endswith(".siliconflow.cn"):
        return PROVIDER_DEFAULTS["siliconflow"]["base_url"]
    return value


def _extract_proxy_parts(value: str) -> Tuple[str, str, str]:
    """Normalize proxy URL and strip any embedded username:password so secrets never hit settings.json."""
    raw = str(value or "").strip()
    if not raw:
        return "", "", ""
    if "://" not in raw:
        raw = "http://" + raw
    try:
        parsed = urllib.parse.urlsplit(raw)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError
        port = parsed.port
        if port is not None and not 1 <= port <= 65535:
            raise ValueError
    except (ValueError, TypeError):
        raise ValueError("代理地址格式不正确，请填写例如 http://127.0.0.1:7890") from None

    hostname = parsed.hostname
    host_part = f"[{hostname}]" if ":" in hostname else hostname
    if port is not None:
        host_part = f"{host_part}:{port}"
    clean_url = urllib.parse.urlunsplit((parsed.scheme, host_part, parsed.path, "", "")).rstrip("/")
    embedded_user = urllib.parse.unquote(parsed.username) if parsed.username else ""
    embedded_pass = urllib.parse.unquote(parsed.password) if parsed.password else ""
    return clean_url, embedded_user, embedded_pass


def _normalize_proxy_url(value: str) -> str:
    clean_url, _, _ = _extract_proxy_parts(value)
    return clean_url


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


def _blob(data: bytes):
    buffer = ctypes.create_string_buffer(data)
    return _DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte))), buffer


_DPAPI_DLLS_LOCK = threading.Lock()
_DPAPI_DLLS = None


def _atomic_replace(tmp: Path, target: Path) -> None:
    """Replace target with tmp, retrying briefly on transient Windows AV/indexer PermissionError."""
    delays = (0.02, 0.05, 0.1, 0.15)
    for idx, delay in enumerate(delays):
        try:
            os.replace(tmp, target)
            return
        except PermissionError:
            if idx + 1 >= len(delays):
                raise
            time.sleep(delay)


def _win32_dpapi_funcs():
    """Return crypt32/kernel32 functions with explicit 64-bit-safe argtypes and restype."""
    global _DPAPI_DLLS
    if _DPAPI_DLLS is not None:
        return _DPAPI_DLLS
    with _DPAPI_DLLS_LOCK:
        if _DPAPI_DLLS is not None:
            return _DPAPI_DLLS
        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        crypt32.CryptProtectData.argtypes = [
            ctypes.POINTER(_DataBlob),
            wintypes.LPCWSTR,
            ctypes.POINTER(_DataBlob),
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(_DataBlob),
        ]
        crypt32.CryptProtectData.restype = wintypes.BOOL

        crypt32.CryptUnprotectData.argtypes = [
            ctypes.POINTER(_DataBlob),
            ctypes.POINTER(wintypes.LPWSTR),
            ctypes.POINTER(_DataBlob),
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(_DataBlob),
        ]
        crypt32.CryptUnprotectData.restype = wintypes.BOOL

        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p
        _DPAPI_DLLS = (crypt32, kernel32)
        return _DPAPI_DLLS


def protect_bytes(data: bytes) -> bytes:
    """Encrypt bytes for the current Windows user with DPAPI."""
    if os.name != "nt":
        raise RuntimeError("敏感配置加密仅支持 Windows")
    in_blob, _keepalive = _blob(data)
    out_blob = _DataBlob()
    crypt32, kernel32 = _win32_dpapi_funcs()
    if not crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        "WeChatAISummary",
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))


def unprotect_bytes(data: bytes) -> bytes:
    if os.name != "nt":
        raise RuntimeError("敏感配置解密仅支持 Windows")
    in_blob, _keepalive = _blob(data)
    out_blob = _DataBlob()
    crypt32, kernel32 = _win32_dpapi_funcs()
    if not crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))


class SettingsStore:
    """Thread-safe non-secret JSON plus one DPAPI-encrypted secret document."""

    def __init__(self, settings_path: Path = SETTINGS_PATH, secrets_path: Path = SECRETS_PATH):
        self.settings_path = Path(settings_path)
        self.secrets_path = Path(secrets_path)
        self._lock = threading.RLock()
        self._settings: Dict[str, Any] = {}
        self._secrets: Dict[str, Any] = {}
        self._secrets_load_failed = False
        self.secrets_warning = ""
        self.settings_warning = ""
        self.reload()

    def _backup_corrupted_settings(self) -> Optional[Path]:
        if not self.settings_path.exists():
            return None
        import time as _time
        backup = self.settings_path.with_name(f"{self.settings_path.name}.corrupt.{int(_time.time())}.bak")
        try:
            shutil.copy2(self.settings_path, backup)
            return backup
        except OSError as exc:
            LOGGER.debug("备份损坏的设置文件失败：%s", exc)
            return None

    def reload(self) -> None:
        with self._lock:
            self._settings = dict(DEFAULT_CONFIG)
            self.settings_warning = ""
            if self.settings_path.exists():
                try:
                    saved = json.loads(_read_bytes_with_retry(self.settings_path).decode("utf-8"))
                    if isinstance(saved, dict):
                        self._settings.update(saved)
                    else:
                        raise json.JSONDecodeError("root not object", "", 0)
                except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                    backup = self._backup_corrupted_settings()
                    self.settings_warning = (
                        f"配置文件损坏，已自动备份（{backup.name if backup else '无备份'}）并恢复默认配置。"
                    )
                    LOGGER.warning("读取设置文件失败，已备份并恢复默认配置：%s", exc)
            self._settings.setdefault("providers", [])
            if not isinstance(self._settings.get("providers"), list):
                self._settings["providers"] = []
            else:
                self._settings["providers"] = [
                    item for item in self._settings["providers"] if isinstance(item, dict)
                ]
            if not isinstance(self._settings.get("selected_groups"), list):
                self._settings["selected_groups"] = []
            else:
                self._settings["selected_groups"] = [
                    item for item in self._settings["selected_groups"] if isinstance(item, dict)
                ]
            if not isinstance(self._settings.get("first_backfill"), dict):
                self._settings["first_backfill"] = {}
            if not isinstance(self._settings.get("group_templates"), dict):
                self._settings["group_templates"] = {}
            else:
                self._settings["group_templates"] = {
                    str(k): str(v).strip().lower()
                    for k, v in self._settings["group_templates"].items()
                    if str(k).strip() and str(v).strip()
                }
            if not isinstance(self._settings.get("watch_keywords"), list):
                self._settings["watch_keywords"] = []
            else:
                self._settings["watch_keywords"] = [
                    str(item).strip()
                    for item in self._settings["watch_keywords"]
                    if isinstance(item, str) and item.strip()
                ][:30]
            if str(self._settings.get("webhook_kind") or "wecom").strip().lower() not in WEBHOOK_KINDS:
                self._settings["webhook_kind"] = "wecom"
            if str(self._settings.get("schedule_mode") or "daily").strip().lower() not in {"daily", "weekdays", "weekly"}:
                self._settings["schedule_mode"] = "daily"
            for list_key in ("ignored_senders", "ignored_keywords"):
                if not isinstance(self._settings.get(list_key), list):
                    self._settings[list_key] = []
                else:
                    self._settings[list_key] = [
                        str(item).strip()
                        for item in self._settings[list_key]
                        if isinstance(item, str) and item.strip()
                    ][:50]
            if not isinstance(self._settings.get("custom_templates"), list):
                self._settings["custom_templates"] = []
            else:
                self._settings["custom_templates"] = [
                    item
                    for item in self._settings["custom_templates"]
                    if isinstance(item, dict)
                    and str(item.get("id") or "").strip()
                    and str(item.get("name") or "").strip()
                    and str(item.get("instruction") or "").strip()
                ][:20]

            self._secrets = {}
            self._secrets_load_failed = False
            self.secrets_warning = ""
            if self.secrets_path.exists():
                try:
                    raw = unprotect_bytes(_read_bytes_with_retry(self.secrets_path))
                    parsed = json.loads(raw.decode("utf-8"))
                    if isinstance(parsed, dict):
                        self._secrets = parsed
                except Exception as exc:
                    self._secrets = {}
                    self._secrets_load_failed = True
                    self.secrets_warning = (
                        "敏感凭据文件解密失败，已保留原文件备份且不会自动覆盖；"
                        "如更换了 Windows 用户或重装系统，请重新填写 API Key。"
                    )
                    LOGGER.warning("解密敏感配置失败：%s", exc)
                    self._backup_corrupted_secrets()

            settings_changed, secrets_changed = self._repair_provider_settings()
            if settings_changed:
                self._save_settings()
            if secrets_changed and not self._secrets_load_failed:
                self._save_secrets(force=True)

    def _backup_corrupted_secrets(self) -> Optional[Path]:
        if not self.secrets_path.exists():
            return None
        legacy_bak = self.secrets_path.with_suffix(self.secrets_path.suffix + ".bak")
        ts_bak = self.secrets_path.with_name(f"{self.secrets_path.name}.corrupt.{int(time.time())}.bak")
        target = legacy_bak if not legacy_bak.exists() else ts_bak
        try:
            shutil.copy2(self.secrets_path, target)
            return target
        except OSError as exc:
            LOGGER.debug("备份敏感配置文件失败：%s", exc)
            return None

    def _repair_provider_settings(self) -> Tuple[bool, bool]:
        """Migrate accidentally plaintext API keys / proxy credentials out of settings.json."""
        settings_changed = False
        secrets_changed = False
        providers = list(self._settings.get("providers", []))
        api_keys = self._secrets.setdefault("api_keys", {})
        for profile in providers:
            kind = str(profile.get("kind") or "custom").lower()
            base_url = str(profile.get("base_url") or "").strip()
            if _looks_like_api_key(base_url):
                profile_id = str(profile.get("id") or "")
                if profile_id and not api_keys.get(profile_id):
                    api_keys[profile_id] = base_url
                    secrets_changed = True
                profile["base_url"] = PROVIDER_DEFAULTS.get(kind, {}).get("base_url", "")
                settings_changed = True
            elif kind in PROVIDER_DEFAULTS and kind != "custom":
                repaired = PROVIDER_DEFAULTS[kind]["base_url"]
                if repaired != base_url.rstrip("/"):
                    profile["base_url"] = repaired
                    settings_changed = True
            else:
                normalized = base_url.rstrip("/")
                if normalized != base_url:
                    profile["base_url"] = normalized
                    settings_changed = True
        if settings_changed:
            self._settings["providers"] = providers

        raw_proxy = str(self._settings.get("proxy_url") or "").strip()
        if raw_proxy:
            try:
                clean_proxy, embedded_user, embedded_pass = _extract_proxy_parts(raw_proxy)
                if clean_proxy != raw_proxy:
                    self._settings["proxy_url"] = clean_proxy
                    settings_changed = True
                if embedded_user and not self._settings.get("proxy_username"):
                    self._settings["proxy_username"] = embedded_user
                    settings_changed = True
                if embedded_pass and not self._secrets.get("proxy_password"):
                    self._secrets["proxy_password"] = embedded_pass
                    secrets_changed = True
            except ValueError:
                pass
        return settings_changed, secrets_changed

    def _write_json_atomic(self, path: Path, payload: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            _atomic_replace(tmp, path)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise

    def _save_settings(self) -> None:
        with self._lock:
            self._write_json_atomic(self.settings_path, self._settings)

    def _save_secrets(self, *, force: bool = False) -> None:
        with self._lock:
            if self._secrets_load_failed and not force:
                LOGGER.warning("跳过覆盖无法解密的 secrets.bin，等待用户显式更新凭据")
                return
            if self._secrets_load_failed and force:
                # Always preserve a timestamped snapshot of the unreadable secrets.bin before overwriting.
                self._backup_corrupted_secrets()
            self.secrets_path.parent.mkdir(parents=True, exist_ok=True)
            encrypted = protect_bytes(json.dumps(self._secrets, ensure_ascii=False).encode("utf-8"))
            tmp = self.secrets_path.with_name(f"{self.secrets_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            try:
                tmp.write_bytes(encrypted)
                _atomic_replace(tmp, self.secrets_path)
            except Exception:
                tmp.unlink(missing_ok=True)
                raise
            self._secrets_load_failed = False
            self.secrets_warning = ""

    def save(self) -> None:
        with self._lock:
            self._save_settings()
            self._save_secrets(force=False)

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return self._settings.get(key, default)

    def set(self, key: str, value: Any) -> None:
        with self._lock:
            self._settings[key] = value
            self._save_settings()

    def update(self, values: Dict[str, Any]) -> None:
        """Atomically persist multiple non-secret settings in a single write."""
        with self._lock:
            self._settings.update(values)
            self._save_settings()

    def proxy_config(self) -> Dict[str, str]:
        """Thread-safe snapshot of proxy settings including the DPAPI-decrypted password."""
        with self._lock:
            return {
                "proxy_url": str(self._settings.get("proxy_url") or ""),
                "proxy_username": str(self._settings.get("proxy_username") or ""),
                "proxy_password": str(self._secrets.get("proxy_password") or ""),
            }

    get_proxy_config = proxy_config

    def webhook_config(self) -> Dict[str, Any]:
        """Thread-safe snapshot of webhook settings including DPAPI-decrypted URL and secret."""
        with self._lock:
            kind = str(self._settings.get("webhook_kind") or "wecom").strip().lower()
            if kind not in WEBHOOK_KINDS:
                kind = "wecom"
            return {
                "kind": kind,
                "url": str(self._secrets.get("webhook_url") or ""),
                "secret": str(self._secrets.get("webhook_secret") or ""),
                "auto_schedule": bool(self._settings.get("webhook_auto_schedule", False)),
                "notify_watch": bool(self._settings.get("watch_notify_webhook", False)),
            }

    def set_webhook(
        self,
        kind: str = "wecom",
        url: Optional[str] = None,
        secret: Optional[str] = None,
        *,
        auto_schedule: Optional[bool] = None,
        notify_watch: Optional[bool] = None,
        clear_url: bool = False,
        clear_secret: bool = False,
    ) -> Dict[str, Any]:
        with self._lock:
            norm_kind = str(kind or self._settings.get("webhook_kind") or "wecom").strip().lower()
            if norm_kind not in WEBHOOK_KINDS:
                raise ValueError("不支持的 Webhook 平台类型")

            validated_url: Optional[str] = None
            if not clear_url and url is not None and str(url).strip():
                validated_url = validate_webhook_url(str(url).strip())

            # Snapshot secrets BEFORE any mutation so DPAPI save failure rolls back cleanly without corrupting state.
            prev_secrets = dict(self._secrets)
            secret_changed = False
            if clear_url:
                if self._secrets.pop("webhook_url", None) is not None:
                    secret_changed = True
                if self._secrets.pop("webhook_secret", None) is not None:
                    secret_changed = True
            elif validated_url is not None:
                self._secrets["webhook_url"] = validated_url
                secret_changed = True

            if clear_secret or secret == "":
                if self._secrets.pop("webhook_secret", None) is not None:
                    secret_changed = True
            elif secret is not None and str(secret).strip():
                raw_wh_secret = str(secret)
                if any(ch in raw_wh_secret for ch in ("\r", "\n", "\x00")):
                    raise ValueError("Webhook 签名密钥不能包含换行符或控制字符")
                self._secrets["webhook_secret"] = raw_wh_secret.strip()
                secret_changed = True

            if secret_changed:
                try:
                    self._save_secrets(force=True)
                except Exception:
                    self._secrets = prev_secrets
                    raise
            self._settings["webhook_kind"] = norm_kind
            if auto_schedule is not None:
                self._settings["webhook_auto_schedule"] = bool(auto_schedule)
            if notify_watch is not None:
                self._settings["watch_notify_webhook"] = bool(notify_watch)
            self._save_settings()
            return {
                "webhook_kind": norm_kind,
                "webhook_url_saved": bool(self._secrets.get("webhook_url")),
                "webhook_url_preview": mask_webhook_url(self._secrets.get("webhook_url", "")),
                "webhook_secret_saved": bool(self._secrets.get("webhook_secret")),
                "webhook_auto_schedule": bool(self._settings.get("webhook_auto_schedule", False)),
                "watch_notify_webhook": bool(self._settings.get("watch_notify_webhook", False)),
            }

    def mcp_config(self) -> Dict[str, Any]:
        """Thread-safe snapshot of local MCP server settings including DPAPI-decrypted bearer token."""
        with self._lock:
            return {
                "enabled": bool(self._settings.get("mcp_enabled", False)),
                "redact_pii": bool(self._settings.get("mcp_redact_pii", True)),
                "token": str(self._secrets.get("mcp_token") or ""),
            }

    def set_mcp(
        self,
        *,
        enabled: Optional[bool] = None,
        redact_pii: Optional[bool] = None,
        rotate_token: bool = False,
    ) -> Dict[str, Any]:
        with self._lock:
            next_enabled = bool(enabled) if enabled is not None else bool(self._settings.get("mcp_enabled", False))
            prev_secrets = dict(self._secrets)
            secret_changed = False
            if rotate_token or (next_enabled and not self._secrets.get("mcp_token")):
                self._secrets["mcp_token"] = secrets.token_urlsafe(24)
                secret_changed = True
            if secret_changed:
                try:
                    self._save_secrets(force=True)
                except Exception:
                    self._secrets = prev_secrets
                    raise
            if enabled is not None:
                self._settings["mcp_enabled"] = next_enabled
            if redact_pii is not None:
                self._settings["mcp_redact_pii"] = bool(redact_pii)
            self._save_settings()
            return {
                "mcp_enabled": bool(self._settings.get("mcp_enabled", False)),
                "mcp_redact_pii": bool(self._settings.get("mcp_redact_pii", True)),
                "mcp_token_saved": bool(self._secrets.get("mcp_token")),
            }

    def public_settings(self) -> Dict[str, Any]:
        with self._lock:
            webhook_url = str(self._secrets.get("webhook_url") or "")
            return {
                **{k: v for k, v in self._settings.items() if k != "providers"},
                "providers": self.list_providers(),
                "proxy_password_saved": bool(self._secrets.get("proxy_password")),
                "webhook_url_saved": bool(webhook_url),
                "webhook_url_preview": mask_webhook_url(webhook_url),
                "webhook_secret_saved": bool(self._secrets.get("webhook_secret")),
                "mcp_token_saved": bool(self._secrets.get("mcp_token")),
                "secrets_warning": self.secrets_warning,
                "settings_warning": self.settings_warning,
            }

    def list_providers(self) -> List[Dict[str, Any]]:
        with self._lock:
            api_keys = self._secrets.get("api_keys", {})
            result = []
            for profile in self._settings.get("providers", []):
                item = dict(profile)
                item["api_key_saved"] = bool(api_keys.get(item.get("id", "")))
                result.append(item)
            return result

    def provider_with_secret(self, profile_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            for profile in self._settings.get("providers", []):
                if profile.get("id") == profile_id:
                    item = dict(profile)
                    item["api_key"] = self._secrets.get("api_keys", {}).get(profile_id, "")
                    item["proxy_password"] = self._secrets.get("proxy_password", "")
                    return item
        return None

    def upsert_provider(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            kind = str(payload.get("kind", "custom")).strip().lower()
            if kind not in PROVIDER_DEFAULTS:
                kind = "custom"
            profile_id = str(payload.get("id") or uuid.uuid4().hex)
            default = PROVIDER_DEFAULTS[kind]
            raw_submitted_base_url = str(payload.get("base_url") or "").strip()
            submitted_api_key = payload.get("api_key")
            if _looks_like_api_key(raw_submitted_base_url) and not submitted_api_key:
                submitted_api_key = raw_submitted_base_url
            submitted_base_url = (
                raw_submitted_base_url
                if kind == "custom"
                else default["base_url"]
            )
            if kind == "custom" and _looks_like_api_key(submitted_base_url):
                if not submitted_api_key:
                    submitted_api_key = submitted_base_url
                submitted_base_url = default["base_url"]
            if kind == "custom" and not submitted_base_url:
                raise ValueError("自定义兼容接口必须填写以 http:// 或 https:// 开头的 API 地址")
            if submitted_base_url and not _valid_api_url(submitted_base_url):
                raise ValueError("API 地址必须以 http:// 或 https:// 开头，不能填写 API Key")
            if submitted_api_key is not None and any(ch in str(submitted_api_key) for ch in ("\r", "\n", "\x00")):
                raise ValueError("API Key 不能包含换行符，请检查粘贴内容")
            raw_submitted_model = str(payload.get("model") or "")
            if any(ch in raw_submitted_model for ch in ("\r", "\n", "\x00")):
                raise ValueError("模型名称不能包含换行符或控制字符")
            submitted_model = raw_submitted_model.strip()
            submitted_base_url = _normalize_provider_base_url(kind, submitted_base_url)

            providers = list(self._settings.get("providers", []))
            existing_profile = next((item for item in providers if item.get("id") == profile_id), {})
            raw_timeout = payload.get("timeout_seconds", existing_profile.get("timeout_seconds", 180))
            try:
                parsed_timeout = int(raw_timeout) if raw_timeout not in (None, "") else 180
            except (TypeError, ValueError):
                parsed_timeout = int(existing_profile.get("timeout_seconds", 180) or 180)
            profile: Dict[str, Any] = {
                "id": profile_id,
                "kind": kind,
                "name": str(payload.get("name") or default["name"]).replace("\x00", "").strip(),
                "base_url": str(submitted_base_url or default["base_url"]).strip().rstrip("/"),
                "model": submitted_model,
                "timeout_seconds": max(10, min(parsed_timeout, 600)),
            }
            for opt_key in _OPTIONAL_PROVIDER_KEYS:
                if opt_key in payload:
                    raw_val = payload[opt_key]
                    if raw_val is None or raw_val == "":
                        continue
                    if opt_key in {"chunk_token_limit", "merge_token_limit"}:
                        try:
                            profile[opt_key] = max(1_000, min(int(raw_val), 200_000))
                        except (TypeError, ValueError):
                            raise ValueError("分段 Token 上限必须为 1000–200000 之间的整数") from None
                    elif opt_key == "max_concurrency":
                        try:
                            profile[opt_key] = max(1, min(int(raw_val), 8))
                        except (TypeError, ValueError):
                            raise ValueError("并发请求数必须为 1–8 之间的整数") from None
                    elif opt_key == "temperature":
                        try:
                            temp_val = float(raw_val)
                        except (TypeError, ValueError):
                            raise ValueError("温度参数必须为 0.0–2.0 之间的数字") from None
                        if not 0.0 <= temp_val <= 2.0:
                            raise ValueError("温度参数必须在 0.0–2.0 之间")
                        profile[opt_key] = round(temp_val, 3)
                    elif opt_key in {"json_mode", "allow_empty_api_key", "bypass_system_proxy"}:
                        if _parse_bool(raw_val):
                            profile[opt_key] = True
                    else:
                        profile[opt_key] = raw_val
                elif opt_key in existing_profile:
                    profile[opt_key] = existing_profile[opt_key]

            for index, existing in enumerate(providers):
                if existing.get("id") == profile_id:
                    providers[index] = profile
                    break
            else:
                providers.append(profile)
            api_key = submitted_api_key
            if api_key is not None and str(api_key).strip():
                prev_api_keys = dict(self._secrets.get("api_keys") or {})
                self._secrets.setdefault("api_keys", {})[profile_id] = str(api_key).strip()
                try:
                    self._save_secrets(force=True)
                except Exception:
                    self._secrets["api_keys"] = prev_api_keys
                    raise
            self._settings["providers"] = providers
            self._save_settings()
            return {**profile, "api_key_saved": bool(self._secrets.get("api_keys", {}).get(profile_id))}

    def delete_provider(self, profile_id: str) -> None:
        with self._lock:
            prev_providers = list(self._settings.get("providers", []))
            prev_active = self._settings.get("active_provider_id", "")
            prev_api_keys = dict(self._secrets.get("api_keys") or {})
            self._settings["providers"] = [
                item for item in prev_providers if item.get("id") != profile_id
            ]
            if prev_active == profile_id:
                self._settings["active_provider_id"] = ""
            try:
                self._save_settings()
            except Exception:
                self._settings["providers"] = prev_providers
                self._settings["active_provider_id"] = prev_active
                raise
            had_secret = self._secrets.get("api_keys", {}).pop(profile_id, None) is not None
            if had_secret:
                try:
                    self._save_secrets(force=False)
                except Exception:
                    self._secrets["api_keys"] = prev_api_keys
                    raise

    def set_proxy(
        self,
        url: str,
        username: str = "",
        password: Optional[str] = None,
        *,
        clear_password: bool = False,
    ) -> None:
        with self._lock:
            clean_url, embedded_user, embedded_pass = _extract_proxy_parts(url)
            raw_user = str(username or "")
            if any(ch in raw_user for ch in ("\r", "\n", "\x00")) or any(ch in embedded_user for ch in ("\r", "\n", "\x00")):
                raise ValueError("代理用户名不能包含换行符或控制字符")
            resolved_user = raw_user.strip() or embedded_user
            if password is not None and any(ch in str(password) for ch in ("\r", "\n", "\x00")):
                raise ValueError("代理密码不能包含换行符或控制字符")
            if embedded_pass and any(ch in embedded_pass for ch in ("\r", "\n", "\x00")):
                raise ValueError("代理密码不能包含换行符或控制字符")
            prev_secrets = dict(self._secrets)
            secret_changed = False
            if clear_password or password == "":
                if self._secrets.pop("proxy_password", None) is not None:
                    secret_changed = True
            elif password is not None:
                self._secrets["proxy_password"] = str(password)
                secret_changed = True
            elif embedded_pass:
                self._secrets["proxy_password"] = embedded_pass
                secret_changed = True

            if secret_changed:
                try:
                    self._save_secrets(force=True)
                except Exception:
                    self._secrets = prev_secrets
                    raise
            self._settings["proxy_url"] = clean_url
            self._settings["proxy_username"] = resolved_user
            self._save_settings()
