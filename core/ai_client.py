"""Small OpenAI-compatible HTTP client used by all configured providers."""

from __future__ import annotations

from datetime import datetime, timezone
import email.utils
import gzip
import http.client
import io
import ipaddress
import json
import random
import select
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from typing import Any, Dict, List, Optional

from config import APP_VERSION


class APIClientError(RuntimeError):
    pass


class APIClientCancelledError(APIClientError):
    pass


TRANSIENT_HTTP_CODES = {429, 502, 503, 504}
RATE_LIMIT_HTTP_CODES = {429, 503}
REDIRECT_HTTP_CODES = {301, 302, 303, 307, 308}
MAX_RETRY_AFTER_SECONDS = 30.0
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
DEFAULT_CLIENT_MAX_INFLIGHT = 6
_REASONING_MODEL_PREFIXES = ("o1", "o3", "o4", "gpt-5", "deepseek-reasoner", "deepseek-r1", "qwq", "glm-z1", "gemini-2.5", "kimi-k2.5")
_REASONING_MODEL_SUFFIXES = ("-thinking", "-reasoner", "-r1")
_REJECTED_PARAMS_LOCK = threading.Lock()
_REJECTED_PARAMS_CACHE: Dict[tuple[str, str], set] = {}
_REQUIRED_PARAMS_CACHE: Dict[tuple[str, str], Dict[str, Any]] = {}
_PROXY_FALLBACK_LOCK = threading.Lock()
_AUTO_DIRECT_HOSTS: set = set()
_AUTO_SYSPROXY_HOSTS: set = set()
# Domestic China AI APIs reachable directly without VPN; routing them through Windows
# system proxies (Clash/v2rayN/VPN) frequently causes TLS UNEXPECTED_EOF_WHILE_READING.
_CN_DIRECT_HOSTS = frozenset({
    "api.deepseek.com",
    "dashscope.aliyuncs.com",
    "open.bigmodel.cn",
    "ark.cn-beijing.volces.com",
    "api.siliconflow.cn",
    "api.moonshot.cn",
    "api.minimax.chat",
    "api.minimaxi.com",
    "api.hunyuan.cloud.tencent.com",
    "qianfan.baidubce.com",
    "api.baichuan-ai.com",
    "api.stepfun.com",
    "spark-api-open.xf-yun.com",
})
_TRANSIENT_STREAM_ERRORS = (
    http.client.RemoteDisconnected,
    http.client.IncompleteRead,
    http.client.BadStatusLine,
    ConnectionResetError,
    ConnectionAbortedError,
    BrokenPipeError,
    ssl.SSLEOFError,
)
_SHARED_SSL_LOCK = threading.Lock()
_SHARED_SSL_CONTEXT: Optional[ssl.SSLContext] = None
_SHARED_HTTPS_POOL: Optional["_HTTPSConnectionPool"] = None


def _get_shared_ssl_context() -> ssl.SSLContext:
    """Cache one default SSLContext per process to avoid reloading Windows CryptoAPI root certs every call."""
    global _SHARED_SSL_CONTEXT
    if _SHARED_SSL_CONTEXT is None:
        with _SHARED_SSL_LOCK:
            if _SHARED_SSL_CONTEXT is None:
                ctx = ssl.create_default_context()
                # OpenSSL 3.x raises UNEXPECTED_EOF_WHILE_READING when proxies/CDNs close TLS
                # without a close_notify alert; tolerating unexpected EOF keeps full cert validation.
                if hasattr(ssl, "OP_IGNORE_UNEXPECTED_EOF"):
                    ctx.options |= ssl.OP_IGNORE_UNEXPECTED_EOF
                _SHARED_SSL_CONTEXT = ctx
    return _SHARED_SSL_CONTEXT


def _is_ssl_or_proxy_transport_error(exc: Exception) -> bool:
    """Return True for TLS EOF / proxy tunnel / abrupt reset errors typical of VPN/proxy interference."""
    reason = getattr(exc, "reason", exc)
    for err in (exc, reason):
        if isinstance(
            err,
            (
                ssl.SSLError,
                http.client.RemoteDisconnected,
                http.client.BadStatusLine,
                ConnectionResetError,
                ConnectionAbortedError,
                BrokenPipeError,
            ),
        ):
            return True
    msg = f"{exc} {reason}".lower()
    return any(
        tok in msg
        for tok in (
            "unexpected_eof_while_reading",
            "eof occurred in violation of protocol",
            "tunnel connection failed",
            "proxy error",
            "bad gateway",
        )
    )


def _get_shared_https_pool() -> "_HTTPSConnectionPool":
    """Share one process-wide HTTP/1.1 Keep-Alive pool across transient CompatibleAIClient instances."""
    global _SHARED_HTTPS_POOL
    if _SHARED_HTTPS_POOL is None:
        with _SHARED_SSL_LOCK:
            if _SHARED_HTTPS_POOL is None:
                _SHARED_HTTPS_POOL = _HTTPSConnectionPool(max_per_host=8, idle_ttl=45.0)
    return _SHARED_HTTPS_POOL


def close_shared_https_pool() -> None:
    """Close all idle Keep-Alive HTTPS sockets cleanly on application shutdown."""
    global _SHARED_HTTPS_POOL
    with _SHARED_SSL_LOCK:
        pool = _SHARED_HTTPS_POOL
    if pool is not None:
        pool.close_all()


class _HTTPSConnectionPool:
    """Thread-safe bounded HTTP/1.1 Keep-Alive connection pool for direct HTTPS API calls."""

    def __init__(self, max_per_host: int = 6, idle_ttl: float = 45.0):
        self._max_per_host = max(1, int(max_per_host))
        self._idle_ttl = float(idle_ttl)
        self._lock = threading.Lock()
        self._idle: Dict[str, List[tuple[http.client.HTTPSConnection, float]]] = {}
        self.reused_count = 0

    def checkout(self, host: str, timeout: float) -> Optional[http.client.HTTPSConnection]:
        now = time.monotonic()
        with self._lock:
            bucket = self._idle.get(host)
            while bucket:
                conn, ts = bucket.pop()
                if (now - ts) > self._idle_ttl or conn.sock is None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    continue
                # Fast <0.1ms non-blocking probe: if an idle socket is readable, the server sent FIN/RST.
                try:
                    if hasattr(conn.sock, "fileno") and select.select([conn.sock], [], [], 0)[0]:
                        conn.close()
                        continue
                except (OSError, ValueError):
                    try:
                        conn.close()
                    except Exception:
                        pass
                    continue
                except TypeError:
                    pass
                try:
                    if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                        conn.timeout = timeout
                        conn.sock.settimeout(timeout)
                    self.reused_count += 1
                    return conn
                except (OSError, TypeError):
                    try:
                        conn.close()
                    except Exception:
                        pass
        return None

    def checkin(self, host: str, conn: http.client.HTTPSConnection) -> None:
        if conn.sock is None:
            try:
                conn.close()
            except Exception:
                pass
            return
        with self._lock:
            bucket = self._idle.setdefault(host, [])
            if len(bucket) >= self._max_per_host:
                old_conn, _ = bucket.pop(0)
                try:
                    old_conn.close()
                except Exception:
                    pass
            bucket.append((conn, time.monotonic()))

    def close_all(self) -> None:
        with self._lock:
            for bucket in self._idle.values():
                for conn, _ in bucket:
                    try:
                        conn.close()
                    except Exception:
                        pass
            self._idle.clear()


class _PooledResponseWrapper:
    """Proxy wrapping http.client.HTTPResponse that returns clean Keep-Alive sockets back to the pool."""

    def __init__(
        self,
        resp: http.client.HTTPResponse,
        conn: http.client.HTTPSConnection,
        pool: _HTTPSConnectionPool,
        host: str,
        url: str,
    ):
        self._resp = resp
        self._conn = conn
        self._pool = pool
        self._host = host
        self._released = False
        self.headers = resp.msg
        self.msg = resp.reason
        self.status = resp.status
        self.code = resp.status
        self.url = url

    def info(self):
        return self.headers

    def geturl(self) -> str:
        return self.url

    def getcode(self) -> int:
        return self.status

    def _release(self, reusable: bool) -> None:
        if self._released:
            return
        self._released = True
        if reusable and not self._resp.will_close and self._resp.isclosed():
            self._pool.checkin(self._host, self._conn)
        else:
            try:
                self._conn.close()
            except Exception:
                pass

    def read(self, amt: Optional[int] = None) -> bytes:
        try:
            data = self._resp.read() if amt is None else self._resp.read(amt)
            if self._resp.isclosed():
                self._release(True)
            return data
        except Exception:
            self._release(False)
            raise

    def close(self) -> None:
        reusable = not self._resp.will_close and self._resp.isclosed()
        try:
            self._resp.close()
        finally:
            self._release(reusable)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, _exc, _tb):
        if exc_type is not None:
            self._release(False)
        self.close()
        return False

    def __getattr__(self, name: str):
        return getattr(self._resp, name)


class _PooledHTTPSHandler(urllib.request.HTTPSHandler):
    """urllib HTTPSHandler backed by a shared SSLContext and HTTP/1.1 Keep-Alive connection pool."""

    def __init__(self, context: ssl.SSLContext, pool: _HTTPSConnectionPool):
        super().__init__(context=context)
        self._ssl_context = context
        self._pool = pool

    def https_open(self, req: urllib.request.Request):
        if req.has_proxy():
            return super().https_open(req)
        host = req.host
        if not host:
            raise urllib.error.URLError("no host given")
        timeout = req.timeout if req.timeout is not None else socket._GLOBAL_DEFAULT_TIMEOUT
        headers = {k.title(): v for k, v in req.header_items()}
        headers["Connection"] = "keep-alive"
        if req.data is not None and "Content-Length" not in headers:
            headers["Content-Length"] = str(len(req.data))
        selector = req.selector or "/"
        method = req.get_method()

        for try_reused in (True, False):
            conn = self._pool.checkout(host, timeout) if try_reused else None
            reused = conn is not None
            if conn is None:
                conn = http.client.HTTPSConnection(host, timeout=timeout, context=self._ssl_context)
            try:
                conn.request(method, selector, body=req.data, headers=headers)
                resp = conn.getresponse()
                return _PooledResponseWrapper(resp, conn, self._pool, host, req.get_full_url())
            except (socket.timeout, TimeoutError) as exc:
                # Never silently retry read/connect timeouts on a reused POST socket (avoids 2x latency & double-billing).
                try:
                    conn.close()
                except Exception:
                    pass
                raise urllib.error.URLError(exc) from exc
            except _TRANSIENT_STREAM_ERRORS as exc:
                try:
                    conn.close()
                except Exception:
                    pass
                if reused:
                    continue
                raise urllib.error.URLError(exc) from exc
            except (OSError, http.client.HTTPException) as exc:
                try:
                    conn.close()
                except Exception:
                    pass
                if reused and isinstance(exc, (ConnectionError, http.client.HTTPException)):
                    continue
                raise urllib.error.URLError(exc) from exc
        raise urllib.error.URLError("HTTPS connection failed")


def _decompress_http_body(raw_bytes: bytes, headers: object, max_bytes: int) -> bytes:
    """Safely decompress gzip/deflate HTTP bodies (both 2xx and error responses) with a zip-bomb cap."""
    if not raw_bytes:
        return raw_bytes
    get_hdr = getattr(headers, "get", None)
    content_encoding = str(get_hdr("Content-Encoding") if callable(get_hdr) else "").strip().lower()
    if "gzip" in content_encoding or (not content_encoding and raw_bytes[:2] == b"\x1f\x8b"):
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(raw_bytes)) as gz:
                out = gz.read(max_bytes + 1)
            if len(out) > max_bytes:
                raise APIClientError("AI 平台响应内容过大，已中止读取")
            return out
        except APIClientError:
            raise
        except OSError:
            return raw_bytes
    if "deflate" in content_encoding:
        for wbits in (zlib.MAX_WBITS, -zlib.MAX_WBITS):
            try:
                decomp = zlib.decompressobj(wbits)
                out = decomp.decompress(raw_bytes, max_bytes + 1)
                if len(out) > max_bytes:
                    raise APIClientError("AI 平台响应内容过大，已中止读取")
                return out
            except APIClientError:
                raise
            except zlib.error:
                continue
    return raw_bytes


def _error_message(payload) -> str:
    """Extract an actionable message from common OpenAI-compatible errors (incl. Gemini list errors)."""
    if isinstance(payload, list) and payload:
        return _error_message(payload[0])
    if not isinstance(payload, dict):
        return ""
    error = payload.get("error")
    if isinstance(error, dict):
        message = error.get("message") or error.get("msg")
        if message:
            return str(message)
    elif error:
        return str(error)
    base_resp = payload.get("base_resp")
    if isinstance(base_resp, dict):
        message = base_resp.get("status_msg") or base_resp.get("message")
        if message:
            return str(message)
    return str(payload.get("message") or payload.get("msg") or "")


def _endpoint(base_url: str, suffix: str) -> str:
    base = base_url.strip().rstrip("/")
    if not base:
        raise APIClientError("API 地址不能为空")
    parsed = urllib.parse.urlparse(base)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise APIClientError("API 地址必须是以 http:// 或 https:// 开头的有效网址，不能填写 API Key")
    suffix = suffix.lstrip("/")
    for known_suffix in ("/chat/completions", "/models"):
        if base.endswith(known_suffix):
            base = base[: -len(known_suffix)].rstrip("/")
    return f"{base}/{suffix}"


def _is_local_host(url: str, *, allow_private_lan: bool = False) -> bool:
    """Return True if the target URL points to loopback (or optionally private LAN)."""
    hostname = (urllib.parse.urlparse(url).hostname or "").strip().lower()
    if not hostname:
        return False
    if hostname in {"localhost", "localhost.localdomain", "0.0.0.0"} or hostname.endswith(".local"):
        return True
    try:
        addr = ipaddress.ip_address(hostname)
    except ValueError:
        return False
    if addr.is_loopback:
        return True
    return allow_private_lan and (addr.is_private or addr.is_link_local)


def _allows_empty_api_key(profile: Dict, url: str) -> bool:
    """Allow keyless access for explicit opt-in, loopback endpoints, or custom LAN servers."""
    if profile.get("allow_empty_api_key"):
        return True
    kind = str(profile.get("kind") or "").strip().lower()
    return _is_local_host(url, allow_private_lan=(kind == "custom"))


def _build_proxy_url(proxy_url: str, username: str = "", password: str = "") -> str:
    """Embed percent-encoded proxy credentials into the proxy URL for HTTP and HTTPS CONNECT."""
    raw = str(proxy_url or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = f"http://{raw}"
    parsed = urllib.parse.urlsplit(raw)
    if not username:
        return raw
    hostname = parsed.hostname or ""
    if not hostname:
        return raw
    host_part = f"[{hostname}]" if ":" in hostname else hostname
    if parsed.port:
        host_part = f"{host_part}:{parsed.port}"
    user_enc = urllib.parse.quote(str(username), safe="")
    pass_enc = urllib.parse.quote(str(password or ""), safe="")
    netloc = f"{user_enc}:{pass_enc}@{host_part}"
    return urllib.parse.urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))


def _format_proxy_target(proxy_url: str) -> str:
    """Format proxy host:port for error messages without leaking credentials."""
    raw = proxy_url if "://" in proxy_url else f"http://{proxy_url}"
    parsed = urllib.parse.urlparse(raw)
    target = parsed.hostname or "本地代理"
    if parsed.port:
        target += f":{parsed.port}"
    return target


def _parse_retry_after(header_value: str) -> Optional[float]:
    raw = str(header_value or "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (dt - datetime.now(timezone.utc)).total_seconds()
    except (TypeError, ValueError, OverflowError):
        return None


def _extract_message_text(content) -> str:
    """Normalize string or content-block list responses from OpenAI-compatible APIs."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") in (None, "text", "output_text"):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join(parts)
    return "" if content is None else str(content)


def _is_reasoning_model(model: str) -> bool:
    lowered = model.strip().lower()
    tail = lowered.rsplit("/", 1)[-1]
    if any(
        tail == prefix or tail.startswith(f"{prefix}-") or tail.startswith(f"{prefix}:")
        for prefix in _REASONING_MODEL_PREFIXES
    ):
        return True
    return any(tail.endswith(suf) for suf in _REASONING_MODEL_SUFFIXES)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Stop urllib from silently following API redirects to HTML login pages."""

    def http_error_302(self, req, fp, code, msg, headers):
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


class _AdaptiveConcurrencyGate:
    """Thread-safe AIMD concurrency & global cooldown controller preventing 429/503 avalanches."""

    def __init__(self, max_limit: int = DEFAULT_CLIENT_MAX_INFLIGHT):
        self.max_limit = max(1, min(int(max_limit or DEFAULT_CLIENT_MAX_INFLIGHT), 12))
        self.current_limit = self.max_limit
        self._inflight = 0
        self._cooldown_until = 0.0
        self._consecutive_ok = 0
        self.rate_limit_hits = 0
        self._cond = threading.Condition(threading.Lock())

    def acquire(self, cancel_event: Optional[threading.Event] = None) -> None:
        with self._cond:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise APIClientCancelledError("请求已取消")
                now = time.monotonic()
                cooldown_left = self._cooldown_until - now
                if cooldown_left > 0:
                    wait_sec = min(cooldown_left, 0.2 if cancel_event is not None else cooldown_left)
                    self._cond.wait(timeout=wait_sec)
                    continue
                if self._inflight < self.current_limit:
                    self._inflight += 1
                    return
                self._cond.wait(timeout=0.2 if cancel_event is not None else 1.0)

    def release(self) -> None:
        with self._cond:
            self._inflight = max(0, self._inflight - 1)
            self._cond.notify_all()

    def on_rate_limited(self, cooldown_seconds: float) -> int:
        """Multiplicatively halve concurrency and set a shared cooldown window."""
        clamped = max(0.2, min(float(cooldown_seconds or 1.0), MAX_RETRY_AFTER_SECONDS))
        with self._cond:
            self.rate_limit_hits += 1
            self._consecutive_ok = 0
            self.current_limit = max(1, self.current_limit // 2)
            self._cooldown_until = max(self._cooldown_until, time.monotonic() + clamped)
            self._cond.notify_all()
            return self.current_limit

    def on_success(self) -> None:
        """Additively recover concurrency after 3 consecutive clean completions."""
        with self._cond:
            self._consecutive_ok += 1
            if self._consecutive_ok >= 3 and self.current_limit < self.max_limit:
                self.current_limit += 1
                self._consecutive_ok = 0
                self._cond.notify_all()

    def snapshot(self) -> Dict[str, int]:
        with self._cond:
            return {
                "max_limit": self.max_limit,
                "current_limit": self.current_limit,
                "inflight": self._inflight,
                "rate_limit_hits": self.rate_limit_hits,
            }


class CompatibleAIClient:
    def __init__(self, profile: Dict, proxy_url: str = "", proxy_username: str = "", proxy_password: str = ""):
        self.profile = dict(profile)
        self.api_key = str(profile.get("api_key") or "").strip()
        self.timeout = int(profile.get("timeout_seconds") or 180)
        self.proxy_url = str(proxy_url or "").strip()
        self._proxy_auth_url = _build_proxy_url(self.proxy_url, proxy_username, proxy_password)
        raw_conc = profile.get("max_concurrency")
        try:
            # Respect explicit user max_concurrency (e.g. 1-2 for local Ollama or strict free-tier APIs).
            gate_cap = max(1, min(int(raw_conc), 10)) if raw_conc not in (None, "") else DEFAULT_CLIENT_MAX_INFLIGHT
        except (TypeError, ValueError):
            gate_cap = DEFAULT_CLIENT_MAX_INFLIGHT
        self._concurrency_gate = _AdaptiveConcurrencyGate(max_limit=gate_cap)
        self._https_pool = _get_shared_https_pool()
        shared_ssl = _get_shared_ssl_context()
        base_url_str = str(self.profile.get("base_url") or "")
        self._base_host = (urllib.parse.urlparse(base_url_str).hostname or "").strip().lower()
        is_loopback_base = _is_local_host(base_url_str, allow_private_lan=False)
        self._fallback_opener: Optional[urllib.request.OpenerDirector] = None
        self._fallback_mode: str = ""

        def _build_direct_opener() -> urllib.request.OpenerDirector:
            return urllib.request.build_opener(
                _NoRedirectHandler(),
                urllib.request.ProxyHandler({}),
                _PooledHTTPSHandler(shared_ssl, self._https_pool),
            )

        def _build_sysproxy_opener() -> urllib.request.OpenerDirector:
            return urllib.request.build_opener(
                _NoRedirectHandler(),
                _PooledHTTPSHandler(shared_ssl, self._https_pool),
            )

        if self.profile.get("bypass_system_proxy"):
            # Explicit direct mode: bypass both configured app proxy and Windows system proxy.
            self.opener = _build_direct_opener()
        elif self._proxy_auth_url:
            self.opener = urllib.request.build_opener(
                _NoRedirectHandler(),
                urllib.request.ProxyHandler({
                    "http": self._proxy_auth_url,
                    "https": self._proxy_auth_url,
                }),
                urllib.request.HTTPSHandler(context=shared_ssl),
            )
            if self._base_host in _CN_DIRECT_HOSTS:
                # If global app proxy (e.g. VPN for OpenAI) breaks domestic CN APIs with SSL EOF,
                # automatically fall back to a direct connection.
                self._fallback_opener = _build_direct_opener()
                self._fallback_mode = "direct_from_explicit_proxy"
        elif is_loopback_base:
            # Never route localhost Ollama/LM Studio through Windows system proxy (e.g. Clash/V2Ray).
            self.opener = _build_direct_opener()
        else:
            with _PROXY_FALLBACK_LOCK:
                prefer_direct = (
                    (self._base_host in _CN_DIRECT_HOSTS and self._base_host not in _AUTO_SYSPROXY_HOSTS)
                    or self._base_host in _AUTO_DIRECT_HOSTS
                )
            if prefer_direct:
                # Domestic CN platforms bypass Windows VPN/system proxy by default so users never need
                # to disable VPN; falls back to system proxy automatically on corporate proxy networks.
                self.opener = _build_direct_opener()
                self._fallback_opener = _build_sysproxy_opener()
                self._fallback_mode = "sysproxy_from_direct"
            else:
                self.opener = _build_sysproxy_opener()
                self._fallback_opener = _build_direct_opener()
                self._fallback_mode = "direct_from_sysproxy"

    def _try_proxy_fallback(
        self,
        exc: Exception,
        request: urllib.request.Request,
        timeout: int,
        cancel_event: Optional[threading.Event] = None,
    ) -> Optional[str]:
        """Attempt one automatic proxy/direct fallback on SSL EOF or proxy transport failure."""
        if cancel_event is not None and cancel_event.is_set():
            raise APIClientCancelledError("请求已取消")
        fallback = getattr(self, "_fallback_opener", None)
        mode = getattr(self, "_fallback_mode", "")
        if fallback is None or not mode:
            return None
        if mode in {"sysproxy_from_direct", "direct_from_sysproxy"}:
            try:
                if not urllib.request.getproxies():
                    return None
            except Exception:
                return None
        if mode == "direct_from_explicit_proxy" and not _is_ssl_or_proxy_transport_error(exc):
            return None
        if mode == "direct_from_sysproxy" and not _is_ssl_or_proxy_transport_error(exc):
            reason = getattr(exc, "reason", exc)
            if not isinstance(reason, (ConnectionRefusedError, TimeoutError, socket.timeout)):
                return None

        def _promote_fallback() -> None:
            host = (urllib.parse.urlparse(request.full_url).hostname or self._base_host or "").strip().lower()
            if host:
                with _PROXY_FALLBACK_LOCK:
                    if mode == "sysproxy_from_direct":
                        _AUTO_SYSPROXY_HOSTS.add(host)
                        _AUTO_DIRECT_HOSTS.discard(host)
                    else:
                        _AUTO_DIRECT_HOSTS.add(host)
                        _AUTO_SYSPROXY_HOSTS.discard(host)
            self.opener = fallback
            self._fallback_opener = None
            self._fallback_mode = ""

        try:
            with fallback.open(request, timeout=timeout) as response:
                try:
                    raw_bytes = response.read(MAX_RESPONSE_BYTES + 1)
                except TypeError:
                    raw_bytes = response.read()
                if len(raw_bytes) > MAX_RESPONSE_BYTES:
                    raise APIClientError("AI 平台响应内容过大，已中止读取")
                resp_headers = getattr(response, "headers", None) or {}
                raw_bytes = _decompress_http_body(raw_bytes, resp_headers, MAX_RESPONSE_BYTES)
                raw = raw_bytes.decode("utf-8", errors="replace")
        except APIClientError:
            raise
        except urllib.error.HTTPError as http_exc:
            # The fallback path reached the API server; promote it and surface the real HTTP error (e.g. 401/402/429).
            _promote_fallback()
            self._raise_http_error(http_exc)
            return None
        except Exception:
            return None
        _promote_fallback()
        return raw

    def _parse_fallback_response(
        self,
        fb_raw: Optional[str],
        gate: Optional[_AdaptiveConcurrencyGate],
        cancel_event: Optional[threading.Event],
    ):
        if fb_raw is None:
            return None
        if cancel_event is not None and cancel_event.is_set():
            raise APIClientCancelledError("请求已取消")
        if not fb_raw.strip():
            return None
        try:
            parsed_resp = json.loads(fb_raw)
        except json.JSONDecodeError:
            raise APIClientError("平台返回了无法解析的响应") from None
        if gate is not None:
            gate.on_success()
        return parsed_resp

    def _sleep_backoff(self, delay: float, cancel_event: Optional[threading.Event]) -> None:
        clamped = max(0.1, min(delay, MAX_RETRY_AFTER_SECONDS))
        if cancel_event is not None:
            if cancel_event.wait(clamped):
                raise APIClientCancelledError("请求已取消")
        else:
            time.sleep(clamped)

    def _request(
        self,
        method: str,
        url: str,
        payload=None,
        timeout: int | None = None,
        max_attempts: int = 1,
        cancel_event: Optional[threading.Event] = None,
    ):
        if not self.api_key and not _allows_empty_api_key(self.profile, url):
            raise APIClientError("该平台尚未保存 API Key")
        body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Accept": "application/json",
            "Accept-Encoding": "gzip, deflate",
            "User-Agent": f"WeChat-AI-Summary/{APP_VERSION}",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if body is not None:
            headers["Content-Type"] = "application/json"
        request_timeout = max(5, int(timeout or self.timeout))
        attempts = max(1, int(max_attempts))
        for attempt in range(attempts):
            if cancel_event is not None and cancel_event.is_set():
                raise APIClientCancelledError("请求已取消")
            gate = getattr(self, "_concurrency_gate", None)
            if gate is not None:
                gate.acquire(cancel_event=cancel_event)
            request = urllib.request.Request(url, data=body, method=method, headers=headers)
            retry_sleep: Optional[float] = None
            try:
                with self.opener.open(request, timeout=request_timeout) as response:
                    try:
                        raw_bytes = response.read(MAX_RESPONSE_BYTES + 1)
                    except TypeError:
                        raw_bytes = response.read()
                    if len(raw_bytes) > MAX_RESPONSE_BYTES:
                        raise APIClientError("AI 平台响应内容过大，已中止读取")
                    resp_headers = getattr(response, "headers", None) or {}
                    raw_bytes = _decompress_http_body(raw_bytes, resp_headers, MAX_RESPONSE_BYTES)
                    raw = raw_bytes.decode("utf-8", errors="replace")
                if cancel_event is not None and cancel_event.is_set():
                    raise APIClientCancelledError("请求已取消")
                if not raw.strip():
                    if attempt + 1 < attempts:
                        retry_sleep = 0.75 * (2 ** attempt)
                    else:
                        raise APIClientError("平台返回了空响应体，请稍后重试")
                else:
                    parsed_resp = json.loads(raw)
                    if gate is not None:
                        gate.on_success()
                    return parsed_resp
            except APIClientError:
                raise
            except urllib.error.HTTPError as exc:
                if exc.code in TRANSIENT_HTTP_CODES and attempt + 1 < attempts:
                    retry_after = _parse_retry_after((exc.headers or {}).get("Retry-After") or "")
                    try:
                        exc.close()
                    except Exception:
                        pass
                    if retry_after is not None:
                        delay = retry_after
                    else:
                        delay = 0.75 * (2 ** attempt) * random.uniform(0.85, 1.15)
                    if gate is not None and (exc.code == 429 or (exc.code == 503 and retry_after is not None)):
                        gate.on_rate_limited(delay)
                        retry_sleep = 0.0  # Gate cooldown handles shared wait without double-sleeping.
                    else:
                        retry_sleep = delay
                else:
                    if gate is not None and exc.code in RATE_LIMIT_HTTP_CODES:
                        retry_after = _parse_retry_after((exc.headers or {}).get("Retry-After") or "")
                        gate.on_rate_limited(retry_after if retry_after is not None else 1.5)
                    self._raise_http_error(exc)
            except _TRANSIENT_STREAM_ERRORS as exc:
                fb_parsed = self._parse_fallback_response(
                    self._try_proxy_fallback(exc, request, request_timeout, cancel_event=cancel_event), gate, cancel_event
                )
                if fb_parsed is not None:
                    return fb_parsed
                if attempt + 1 < attempts:
                    retry_sleep = 0.75 * (2 ** attempt)
                else:
                    self._raise_network_error(exc, request_timeout)
            except (urllib.error.URLError, socket.timeout, TimeoutError) as exc:
                fb_parsed = self._parse_fallback_response(
                    self._try_proxy_fallback(exc, request, request_timeout, cancel_event=cancel_event), gate, cancel_event
                )
                if fb_parsed is not None:
                    return fb_parsed
                reason = getattr(exc, "reason", None)
                if (
                    isinstance(reason, _TRANSIENT_STREAM_ERRORS)
                    or _is_ssl_or_proxy_transport_error(exc)
                ) and attempt + 1 < attempts:
                    retry_sleep = 0.75 * (2 ** attempt)
                else:
                    self._raise_network_error(exc, request_timeout)
            except (http.client.HTTPException, OSError) as exc:
                fb_parsed = self._parse_fallback_response(
                    self._try_proxy_fallback(exc, request, request_timeout, cancel_event=cancel_event), gate, cancel_event
                )
                if fb_parsed is not None:
                    return fb_parsed
                self._raise_network_error(exc, request_timeout)
            except json.JSONDecodeError:
                raise APIClientError("平台返回了无法解析的响应") from None
            finally:
                if gate is not None:
                    gate.release()
            if retry_sleep is not None:
                if retry_sleep > 0:
                    self._sleep_backoff(retry_sleep, cancel_event)
                continue
        raise APIClientError("AI 平台请求失败")

    def _raise_http_error(self, exc: urllib.error.HTTPError) -> None:
        try:
            if exc.code in REDIRECT_HTTP_CODES:
                location = str((exc.headers or {}).get("Location") or "")
                host = urllib.parse.urlparse(location).hostname or "未知地址"
                if host.endswith("siliconflow.cn"):
                    raise APIClientError(
                        "硅基流动 API 地址被重定向到网页登录页；"
                        "请重新保存“硅基流动”内置平台，程序会自动使用官方 API 地址"
                    ) from None
                raise APIClientError(f"API 地址被重定向到 {host}，请检查是否填写了开放平台 API 地址") from None
            try:
                raw_err = exc.read(65536)
            except TypeError:
                raw_err = exc.read()
            if isinstance(raw_err, (bytes, bytearray)):
                raw_err = _decompress_http_body(bytes(raw_err), getattr(exc, "headers", None) or {}, 262_144)
                detail = raw_err.decode("utf-8", errors="replace")[:800]
            else:
                detail = str(raw_err or "")[:800]
            try:
                parsed = json.loads(detail)
                detail = _error_message(parsed) or detail
            except Exception:
                pass
            if exc.code == 407:
                detail = detail or "代理身份验证失败，请检查代理用户名和密码"
            elif exc.code == 429:
                detail = detail or "请求过于频繁，请稍后重试"
            raise APIClientError(f"平台返回 HTTP {exc.code}：{detail}") from None
        finally:
            try:
                exc.close()
            except Exception:
                pass

    def _raise_network_error(self, exc: Exception, timeout: int) -> None:
        reason = getattr(exc, "reason", exc)
        if (
            isinstance(exc, (socket.timeout, TimeoutError))
            or isinstance(reason, (socket.timeout, TimeoutError))
            or "timed out" in str(reason).lower()
        ):
            raise APIClientError(
                f"AI 平台在 {timeout} 秒内没有响应；请检查网络或代理后重试"
            ) from None
        winerror = getattr(reason, "winerror", None)
        if winerror == 10061 or isinstance(reason, ConnectionRefusedError):
            if self.proxy_url and not self.profile.get("bypass_system_proxy"):
                proxy_target = _format_proxy_target(self.proxy_url)
                raise APIClientError(
                    f"无法连接代理 {proxy_target}；请启动代理软件，或在“AI 与代理设置”中清空代理地址"
                ) from None
            raise APIClientError(
                "目标服务器拒绝连接；请确认选择的是内置平台，"
                "自定义接口则需检查服务地址和服务是否已启动"
            ) from None
        if isinstance(reason, ssl.SSLError) or _is_ssl_or_proxy_transport_error(exc):
            raise APIClientError(
                f"无法连接 AI 平台（TLS/SSL 连接被 VPN 或代理中断：{reason}）；"
                "可尝试在「AI 平台设置 → 高级参数」勾选「直连（绕过系统与应用代理）」或切换 VPN 节点后重试"
            ) from None
        raise APIClientError(f"无法连接 AI 平台：{reason}") from None

    def list_models(self, *, cancel_event: Optional[threading.Event] = None) -> List[str]:
        url = _endpoint(str(self.profile.get("base_url") or ""), "models")
        payload = self._request(
            "GET", url, timeout=min(self.timeout, 30), max_attempts=2, cancel_event=cancel_event,
        )
        if isinstance(payload, dict):
            data = payload.get("data", payload.get("models", []))
        elif isinstance(payload, list):
            data = payload
        else:
            data = []
        if not data:
            error = _error_message(payload)
            if error:
                raise APIClientError(f"平台返回错误：{error}")
        models = sorted({
            str(item.get("id") or item.get("name"))
            for item in data
            if isinstance(item, dict) and (item.get("id") or item.get("name"))
        })
        if not models:
            raise APIClientError("平台连接成功，但没有返回可用模型；可检查 API Key 权限或手动填写模型名称")
        return models

    def chat(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float | None = None,
        json_mode: bool = False,
        max_tokens: int | None = None,
        timeout: int | None = None,
        max_attempts: int = 4,
        cancel_event: Optional[threading.Event] = None,
    ) -> Dict:
        model = str(self.profile.get("model") or "").strip()
        if not model:
            raise APIClientError("请先选择或填写模型名称")
        url = _endpoint(str(self.profile.get("base_url") or ""), "chat/completions")
        body: Dict = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "stream": False,
        }
        resolved_temp = self._resolve_temperature(model, temperature)
        if resolved_temp is not None:
            body["temperature"] = resolved_temp
        if json_mode or self.profile.get("json_mode"):
            body["response_format"] = {"type": "json_object"}
        if max_tokens is not None and int(max_tokens) > 0 and not _is_reasoning_model(model):
            body["max_tokens"] = int(max_tokens)
        kind_low = str(self.profile.get("kind") or "").strip().lower()
        model_low = model.lower()
        model_tail = model_low.rsplit("/", 1)[-1]
        if kind_low == "openai":
            body["store"] = False
        if (
            (kind_low == "minimax" and model_tail.startswith("minimax-m3"))
            or (kind_low == "zhipu" and model_tail.startswith(("glm-4.5", "glm-4.6", "glm-4.7")))
            or (kind_low == "doubao" and model_tail.startswith(("doubao-seed-1-6", "doubao-seed-1-8", "doubao-seed-1.6", "doubao-seed-1.8")))
            or (kind_low == "kimi" and model_tail.startswith("kimi-k2.5"))
        ):
            # Disable default chain-of-thought reasoning on structured JSON summaries (saves 2x-5x output tokens & latency).
            body["thinking"] = {"type": "disabled"}
        if kind_low in {"qwen", "siliconflow"} and "qwen3" in model_low:
            # DashScope/SiliconFlow qwen3-* models save tokens and avoid non-streaming 400 when enable_thinking=False.
            body["enable_thinking"] = False
        param_cache_key = (url.lower(), model_low)
        with _REJECTED_PARAMS_LOCK:
            previously_rejected = set(_REJECTED_PARAMS_CACHE.get(param_cache_key, ()))
            previously_required = dict(_REQUIRED_PARAMS_CACHE.get(param_cache_key, {}))
        for req_k, req_v in previously_required.items():
            if req_k not in body:
                body[req_k] = req_v
        request_body = {k: v for k, v in body.items() if k not in previously_rejected}
        newly_rejected: set = set()
        newly_required: Dict[str, Any] = {}
        for _fallback_step in range(7):
            try:
                payload = self._request(
                    "POST", url, request_body, timeout=timeout, max_attempts=max_attempts, cancel_event=cancel_event,
                )
                break
            except APIClientError as exc:
                msg = str(exc).lower()
                if "http 400" not in msg and "http 422" not in msg:
                    raise
                stripped = False
                if (
                    "response_format" in request_body
                    and any(
                        tok in msg
                        for tok in ("response_format", "json_object", "not support", "unsupported", "不支持")
                    )
                ):
                    request_body.pop("response_format", None)
                    newly_rejected.add("response_format")
                    stripped = True
                if "temperature" in request_body and "temperature" in msg:
                    request_body.pop("temperature", None)
                    newly_rejected.add("temperature")
                    stripped = True
                if "store" in request_body and "store" in msg:
                    request_body.pop("store", None)
                    newly_rejected.add("store")
                    stripped = True
                if "max_tokens" in request_body and "max_tokens" in msg:
                    request_body.pop("max_tokens", None)
                    newly_rejected.add("max_tokens")
                    stripped = True
                if "thinking" in request_body and "thinking" in msg:
                    request_body.pop("thinking", None)
                    newly_rejected.add("thinking")
                    stripped = True
                if "enable_thinking" in msg:
                    if "enable_thinking" not in request_body and "false" in msg:
                        request_body["enable_thinking"] = False
                        newly_required["enable_thinking"] = False
                        stripped = True
                    elif "enable_thinking" in request_body:
                        request_body.pop("enable_thinking", None)
                        newly_rejected.add("enable_thinking")
                        stripped = True
                if not stripped:
                    raise
        else:
            raise APIClientError("平台拒绝了当前模型参数组合")
        if newly_rejected or newly_required:
            with _REJECTED_PARAMS_LOCK:
                if newly_rejected:
                    if len(_REJECTED_PARAMS_CACHE) > 64:
                        _REJECTED_PARAMS_CACHE.clear()
                    _REJECTED_PARAMS_CACHE.setdefault(param_cache_key, set()).update(newly_rejected)
                if newly_required:
                    if len(_REQUIRED_PARAMS_CACHE) > 64:
                        _REQUIRED_PARAMS_CACHE.clear()
                    _REQUIRED_PARAMS_CACHE.setdefault(param_cache_key, {}).update(newly_required)
        if not isinstance(payload, dict):
            raise APIClientError("平台返回了格式异常的 JSON 响应")
        error = _error_message(payload)
        if error and not payload.get("choices"):
            raise APIClientError(f"平台返回错误：{error}")
        try:
            choice = payload["choices"][0]
            msg_obj = choice["message"]
            content = _extract_message_text(msg_obj.get("content"))
        except (KeyError, IndexError, TypeError, AttributeError):
            raise APIClientError("平台响应中缺少模型输出文本") from None
        finish_reason = str(choice.get("finish_reason") or "").lower()
        if not content.strip():
            # Some reasoning models place final JSON inside reasoning_content when content is empty.
            rc = msg_obj.get("reasoning_content")
            if isinstance(rc, str) and "{" in rc and "}" in rc:
                content = rc
            elif finish_reason == "length":
                raise APIClientError("模型输出被长度上限截断，请调小“单段 Token 上限”后重试")
            elif finish_reason in {"content_filter", "safety", "sensitive"}:
                raise APIClientError(f"模型因安全策略过滤了本段输出（content_filter: {finish_reason}）")
            else:
                raise APIClientError("模型返回了空文本响应，请重试或切换模型")
        return {"content": content, "usage": payload.get("usage", {}), "finish_reason": finish_reason}

    def _resolve_temperature(self, model: str, override: float | None) -> float | None:
        if override is not None:
            return float(override)
        if "temperature" in self.profile:
            raw = self.profile.get("temperature")
            if raw is None or raw == "":
                return None
            return float(raw)
        if _is_reasoning_model(model):
            return None
        return 0.2