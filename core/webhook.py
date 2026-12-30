"""Multi-platform Webhook push client (WeCom, DingTalk, Feishu, Generic JSON)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import ipaddress
import json
import logging
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Any, Callable, Dict, Optional

from config import APP_NAME, APP_VERSION
from core.ai_client import (
    _build_proxy_url,
    _decompress_http_body,
    _get_shared_ssl_context,
    _is_ssl_or_proxy_transport_error,
    _parse_retry_after,
)


LOGGER = logging.getLogger("wechat_ai_summary")

WEBHOOK_KINDS = {
    "wecom": "企业微信机器人",
    "dingtalk": "钉钉群机器人",
    "feishu": "飞书群机器人",
    "generic": "通用 JSON Webhook",
}
_CN_DIRECT_WEBHOOK_HOSTS = frozenset({
    "qyapi.weixin.qq.com",
    "oapi.dingtalk.com",
    "open.feishu.cn",
})
DEFAULT_WEBHOOK_TIMEOUT = 15
_MAX_WECOM_BYTES = 3900
_MAX_BODY_CHARS = 3800
_TRANSIENT_WEBHOOK_HTTP_CODES = frozenset({429, 502, 503, 504})
_REDIRECT_WEBHOOK_HTTP_CODES = frozenset({301, 302, 303, 307, 308})
_TRANSIENT_PLATFORM_CODES = frozenset({45009, 130101, 11232, 9499})
_FEISHU_HEADING_RE = re.compile(r"^#{1,6}\s+(.+?)\s*$", re.M)
_FEISHU_QUOTE_RE = re.compile(r"^>\s?", re.M)


class _WebhookNoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Prevent webhook POST payloads from silently redirecting to untrusted hosts."""

    def http_error_302(self, req, fp, code, msg, headers):
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


class WebhookError(RuntimeError):
    """Raised when webhook URL validation or delivery fails."""


def _is_loopback_host(hostname: str) -> bool:
    host = str(hostname or "").strip().lower()
    if host in {"localhost", "localhost.localdomain"}:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def validate_webhook_url(url: str) -> str:
    """Validate and normalize a webhook URL (HTTPS required except localhost/loopback)."""
    raw = str(url or "").strip()
    if not raw:
        raise WebhookError("Webhook 地址不能为空")
    parsed = urllib.parse.urlsplit(raw)
    scheme = (parsed.scheme or "").lower()
    hostname = parsed.hostname or ""
    if scheme not in {"http", "https"} or not hostname:
        raise WebhookError("Webhook 地址必须是以 https:// 开头的有效网址")
    if scheme == "http" and not _is_loopback_host(hostname):
        raise WebhookError("为保护推送安全，远程 Webhook 必须使用 https://（仅本机 127.0.0.1/localhost 允许 http://）")
    try:
        port = parsed.port
    except ValueError:
        raise WebhookError("Webhook 端口号无效") from None
    if port is not None and not 1 <= port <= 65535:
        raise WebhookError("Webhook 端口号超出范围")
    return raw


def mask_webhook_url(url: str) -> str:
    """Return a privacy-safe masked preview hiding query tokens and secret path segments."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:
        return ""
    host = parsed.netloc
    segments = [seg for seg in (parsed.path or "").split("/") if seg]
    if len(segments) >= 2:
        last = segments[-1]
        masked_last = (last[:4] + "…" + last[-4:]) if len(last) > 10 else "***"
        path_preview = "/" + "/".join(segments[:-1] + [masked_last])
    elif segments:
        seg = segments[0]
        path_preview = "/" + ((seg[:4] + "…") if len(seg) > 8 else seg)
    else:
        path_preview = ""
    suffix = "?…" if parsed.query else ""
    return f"{parsed.scheme}://{host}{path_preview}{suffix}"


def _truncate_utf8(text: str, max_bytes: int) -> str:
    encoded = str(text or "").encode("utf-8")
    if len(encoded) <= max_bytes:
        return str(text or "")
    suffix = "\n…（内容过长已截断）"
    budget = max(32, max_bytes - len(suffix.encode("utf-8")))
    cut = encoded[:budget].decode("utf-8", errors="ignore").rstrip()
    return cut + suffix


def _truncate_chars(text: str, max_chars: int) -> str:
    raw = str(text or "")
    if len(raw) <= max_chars:
        return raw
    suffix = "\n…（内容过长已截断）"
    return raw[: max(32, max_chars - len(suffix))].rstrip() + suffix


def _dingtalk_signed_url(url: str, secret: str, *, timestamp_ms: Optional[int] = None) -> str:
    """Append DingTalk HMAC-SHA256 timestamp and sign parameters safely via urlsplit."""
    clean_secret = str(secret or "").strip()
    if not clean_secret:
        return url
    ts = str(int(timestamp_ms if timestamp_ms is not None else time.time() * 1000))
    string_to_sign = f"{ts}\n{clean_secret}".encode("utf-8")
    digest = hmac.new(clean_secret.encode("utf-8"), string_to_sign, hashlib.sha256).digest()
    sign = urllib.parse.quote_plus(base64.b64encode(digest).decode("utf-8"))
    parts = urllib.parse.urlsplit(url)
    kept_q = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if k.lower() not in {"timestamp", "sign"}
    ]
    base_q = urllib.parse.urlencode(kept_q)
    new_q = f"{base_q}&timestamp={ts}&sign={sign}" if base_q else f"timestamp={ts}&sign={sign}"
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, new_q, ""))


def _feishu_sign(secret: str, timestamp_sec: int) -> str:
    """Compute Feishu custom-bot HMAC-SHA256 signature."""
    string_to_sign = f"{timestamp_sec}\n{secret}".encode("utf-8")
    digest = hmac.new(string_to_sign, b"", hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def build_webhook_request(
    kind: str,
    url: str,
    title: str,
    markdown: str,
    *,
    plain_text: str = "",
    secret: str = "",
    group_name: str = "",
    event: str = "summary",
    now_ts: Optional[float] = None,
) -> tuple[str, Dict[str, Any]]:
    """Build (target_url, json_payload) for the selected webhook platform."""
    norm_kind = str(kind or "wecom").strip().lower()
    if norm_kind not in WEBHOOK_KINDS:
        norm_kind = "generic"
    target_url = validate_webhook_url(url)
    clean_title = str(title or APP_NAME).strip()[:120]
    clean_md = str(markdown or plain_text or "").strip()
    clean_plain = str(plain_text or markdown or "").strip()
    ts_float = time.time() if now_ts is None else float(now_ts)

    if norm_kind == "wecom":
        content = _truncate_utf8(clean_md, _MAX_WECOM_BYTES)
        return target_url, {"msgtype": "markdown", "markdown": {"content": content}}

    if norm_kind == "dingtalk":
        signed_url = _dingtalk_signed_url(target_url, secret, timestamp_ms=int(ts_float * 1000))
        # DingTalk Markdown collapses single \n linebreaks unless trailing double-spaces are present.
        dt_md = re.sub(r"(?<!  )\n", "  \n", clean_md.replace("\r\n", "\n"))
        content = _truncate_chars(dt_md, _MAX_BODY_CHARS)
        return signed_url, {
            "msgtype": "markdown",
            "markdown": {"title": clean_title, "text": content},
        }

    if norm_kind == "feishu":
        ts_sec = int(ts_float)
        # Feishu interactive card markdown doesn't render ATX headings or blockquotes; convert to bold/clean lines.
        feishu_md = _FEISHU_HEADING_RE.sub(lambda m: f"**{m.group(1).strip('* ')}**", clean_md)
        feishu_md = _FEISHU_QUOTE_RE.sub("｜ ", feishu_md)
        card_body = _truncate_chars(feishu_md, _MAX_BODY_CHARS)
        payload: Dict[str, Any] = {
            "msg_type": "interactive",
            "card": {
                "header": {
                    "template": "blue" if event != "alert" else "orange",
                    "title": {"tag": "plain_text", "content": clean_title},
                },
                "elements": [
                    {"tag": "markdown", "content": card_body},
                    {
                        "tag": "note",
                        "elements": [
                            {"tag": "plain_text", "content": f"{APP_NAME} v{APP_VERSION}"}
                        ],
                    },
                ],
            },
        }
        clean_secret = str(secret or "").strip()
        if clean_secret:
            payload["timestamp"] = str(ts_sec)
            payload["sign"] = _feishu_sign(clean_secret, ts_sec)
        return target_url, payload

    return target_url, {
        "event": str(event or "summary"),
        "app": APP_NAME,
        "version": APP_VERSION,
        "group_name": str(group_name or ""),
        "title": clean_title,
        "markdown": clean_md,
        "text": clean_plain,
        "timestamp": datetime.fromtimestamp(ts_float).isoformat(timespec="seconds"),
    }


def _build_direct_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(
        _WebhookNoRedirectHandler(),
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=_get_shared_ssl_context()),
    )


def _build_sysproxy_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(
        _WebhookNoRedirectHandler(),
        urllib.request.HTTPSHandler(context=_get_shared_ssl_context()),
    )


def _build_opener(proxy_config: Optional[Dict[str, str]], target_url: str) -> urllib.request.OpenerDirector:
    handlers: list = [_WebhookNoRedirectHandler()]
    host = (urllib.parse.urlsplit(target_url).hostname or "").strip().lower()
    explicit_proxy = (
        str(proxy_config.get("proxy_url") or "").strip()
        if isinstance(proxy_config, dict)
        else ""
    )
    if _is_loopback_host(host):
        handlers.append(urllib.request.ProxyHandler({}))
    elif explicit_proxy:
        proxy = _build_proxy_url(
            explicit_proxy,
            proxy_config.get("proxy_username", ""),
            proxy_config.get("proxy_password", ""),
        )
        if proxy:
            handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    elif host in _CN_DIRECT_WEBHOOK_HOSTS:
        # Bypass Windows VPN/system proxy for domestic CN webhooks (WeCom/DingTalk/Feishu)
        # to prevent SSL UNEXPECTED_EOF_WHILE_READING under VPN.
        handlers.append(urllib.request.ProxyHandler({}))
    handlers.append(urllib.request.HTTPSHandler(context=_get_shared_ssl_context()))
    return urllib.request.build_opener(*handlers)


def _is_platform_rate_limited(kind: str, raw_body: str) -> bool:
    if not raw_body.strip():
        return False
    try:
        parsed = json.loads(raw_body)
    except json.JSONDecodeError:
        return False
    if not isinstance(parsed, dict):
        return False
    raw_code = (
        parsed.get("errcode")
        if kind in {"wecom", "dingtalk"}
        else (parsed.get("code") if parsed.get("code") is not None else parsed.get("StatusCode"))
    )
    try:
        return int(raw_code) in _TRANSIENT_PLATFORM_CODES
    except (TypeError, ValueError):
        return False


def _check_platform_response(kind: str, raw_body: str) -> None:
    stripped = raw_body.strip()
    if not stripped:
        if kind in {"wecom", "dingtalk", "feishu"}:
            raise WebhookError(f"{WEBHOOK_KINDS.get(kind, kind)}返回了空响应，请检查地址或代理/网关拦截")
        return
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        if kind in {"wecom", "dingtalk", "feishu"}:
            raise WebhookError(f"{WEBHOOK_KINDS.get(kind, kind)}返回了非 JSON 响应，请检查 Webhook 地址或代理/网关拦截") from None
        return
    if not isinstance(parsed, dict):
        if kind in {"wecom", "dingtalk", "feishu"}:
            raise WebhookError(f"{WEBHOOK_KINDS.get(kind, kind)}返回了格式异常的响应")
        return
    if kind in {"wecom", "dingtalk"}:
        errcode = parsed.get("errcode")
        if errcode not in (None, 0, "0"):
            errmsg = parsed.get("errmsg") or "未知错误"
            raise WebhookError(f"{WEBHOOK_KINDS.get(kind, kind)}返回错误（{errcode}）：{errmsg}")
    elif kind == "feishu":
        code = parsed.get("code") if parsed.get("code") is not None else parsed.get("StatusCode")
        if code not in (None, 0, "0"):
            msg = parsed.get("msg") or parsed.get("StatusMessage") or "未知错误"
            raise WebhookError(f"飞书机器人返回错误（{code}）：{msg}")


def send_webhook(
    kind: str,
    url: str,
    title: str,
    markdown: str,
    *,
    plain_text: str = "",
    secret: str = "",
    group_name: str = "",
    event: str = "summary",
    proxy_provider: Optional[Callable[[], Dict[str, str]]] = None,
    timeout: int = DEFAULT_WEBHOOK_TIMEOUT,
    max_attempts: int = 3,
) -> Dict[str, Any]:
    """Send a formatted summary or keyword alert to the configured Webhook endpoint with transient retry."""
    norm_kind = str(kind or "wecom").strip().lower()
    if norm_kind not in WEBHOOK_KINDS:
        norm_kind = "generic"
    target_url, payload = build_webhook_request(
        norm_kind,
        url,
        title,
        markdown,
        plain_text=plain_text,
        secret=secret,
        group_name=group_name,
        event=event,
    )
    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        target_url,
        data=body_bytes,
        method="POST",
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": f"WeChatAISummary/{APP_VERSION}",
        },
    )
    proxy_cfg = proxy_provider() if callable(proxy_provider) else None
    opener = _build_opener(proxy_cfg, target_url)
    target_host = (urllib.parse.urlsplit(target_url).hostname or "").strip().lower()
    has_explicit_proxy = bool(isinstance(proxy_cfg, dict) and str(proxy_cfg.get("proxy_url") or "").strip())
    req_timeout = max(3, min(int(timeout or DEFAULT_WEBHOOK_TIMEOUT), 60))
    attempts = max(1, min(int(max_attempts or 1), 3))
    status_code = 200
    resp_text = ""

    def _try_transport_fallback(exc: Exception) -> Optional[tuple[int, str]]:
        fb_opener: Optional[urllib.request.OpenerDirector] = None
        if has_explicit_proxy:
            if target_host in _CN_DIRECT_WEBHOOK_HOSTS and _is_ssl_or_proxy_transport_error(exc):
                fb_opener = _build_direct_opener()
        elif not _is_loopback_host(target_host):
            try:
                has_sys_proxy = bool(urllib.request.getproxies())
            except Exception:
                has_sys_proxy = False
            if has_sys_proxy:
                if target_host in _CN_DIRECT_WEBHOOK_HOSTS:
                    fb_opener = _build_sysproxy_opener()
                elif _is_ssl_or_proxy_transport_error(exc):
                    fb_opener = _build_direct_opener()
        if fb_opener is None:
            return None
        try:
            with fb_opener.open(req, timeout=req_timeout) as fb_resp:
                fb_status = getattr(fb_resp, "status", 200)
                fb_bytes = _decompress_http_body(
                    fb_resp.read(65_536), getattr(fb_resp, "headers", None) or {}, 131_072,
                )
                return fb_status, fb_bytes.decode("utf-8", errors="replace")
        except urllib.error.HTTPError as http_exc:
            code = http_exc.code
            try:
                http_exc.close()
            except Exception:
                pass
            raise WebhookError(f"Webhook 推送失败（HTTP {code}）") from None
        except Exception:
            return None

    for attempt in range(attempts):
        try:
            with opener.open(req, timeout=req_timeout) as resp:
                status_code = getattr(resp, "status", 200)
                raw_bytes = _decompress_http_body(
                    resp.read(65_536), getattr(resp, "headers", None) or {}, 131_072,
                )
                resp_text = raw_bytes.decode("utf-8", errors="replace")
            if attempt + 1 < attempts and _is_platform_rate_limited(norm_kind, resp_text):
                time.sleep(1.5 * (attempt + 1))
                continue
            break
        except urllib.error.HTTPError as exc:
            try:
                if exc.code in _REDIRECT_WEBHOOK_HTTP_CODES:
                    raise WebhookError(f"Webhook 地址返回重定向（HTTP {exc.code}），出于安全策略已拒绝跟随跳转") from None
                if exc.code in _TRANSIENT_WEBHOOK_HTTP_CODES and attempt + 1 < attempts:
                    retry_after = _parse_retry_after((exc.headers or {}).get("Retry-After") or "")
                    wait_sec = min(retry_after, 10.0) if retry_after is not None else (0.6 * (2 ** attempt))
                    time.sleep(max(0.2, wait_sec))
                    continue
                detail = ""
                try:
                    raw_err = _decompress_http_body(exc.read(4096), getattr(exc, "headers", None) or {}, 8192)
                    detail = raw_err.decode("utf-8", errors="replace").strip()
                    detail = re.sub(r"(?i)([?&](?:token|key|sign|access_token|secret)=)[^&\s\"']+", r"\1[REDACTED]", detail)
                except Exception:
                    pass
                raise WebhookError(
                    f"Webhook 推送失败（HTTP {exc.code}）" + (f"：{detail[:200]}" if detail else "")
                ) from None
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
        except urllib.error.URLError as exc:
            fb = _try_transport_fallback(exc)
            if fb is not None:
                status_code, resp_text = fb
                break
            reason = getattr(exc, "reason", None)
            # Never retry permanent TLS failures, connection refused, DNS, proxy 403/407, or POST timeouts.
            if isinstance(reason, ssl.SSLError):
                raise WebhookError(f"Webhook TLS 连接或证书校验失败：{reason}") from None
            if isinstance(reason, (TimeoutError, socket.timeout, socket.gaierror, ConnectionRefusedError)):
                raise WebhookError(f"无法连接 Webhook 地址：{reason}") from None
            if "tunnel connection failed" in str(reason or "").lower():
                raise WebhookError(f"代理隧道连接失败：{reason}") from None
            if attempt + 1 < attempts:
                time.sleep(0.6 * (2 ** attempt))
                continue
            raise WebhookError(f"无法连接 Webhook 地址：{reason}") from None
        except (http.client.HTTPException, OSError) as exc:
            fb = _try_transport_fallback(exc)
            if fb is not None:
                status_code, resp_text = fb
                break
            if isinstance(exc, ssl.SSLError):
                raise WebhookError(f"Webhook TLS 连接或证书校验失败：{exc}") from None
            if isinstance(exc, (TimeoutError, socket.timeout, socket.gaierror, ConnectionRefusedError)):
                raise WebhookError(f"Webhook 网络请求超时或连接被拒绝：{exc}") from None
            if "tunnel connection failed" in str(exc or "").lower():
                raise WebhookError(f"代理隧道连接失败：{exc}") from None
            if attempt + 1 < attempts:
                time.sleep(0.6 * (2 ** attempt))
                continue
            raise WebhookError(f"Webhook 网络请求异常：{exc}") from None

    _check_platform_response(norm_kind, resp_text)
    return {
        "success": True,
        "status_code": status_code,
        "kind": norm_kind,
        "message": f"已推送到{WEBHOOK_KINDS.get(norm_kind, 'Webhook')}",
    }
