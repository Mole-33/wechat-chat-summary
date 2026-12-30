"""Signed GitHub Release update checks and verified staging."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Dict, Optional

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from config import APP_VERSION, DATA_DIR, GITHUB_REPOSITORY

try:
    from core.ai_client import (
        _build_proxy_url,
        _decompress_http_body,
        _get_shared_ssl_context,
        _is_ssl_or_proxy_transport_error,
    )
except ImportError:  # pragma: no cover - fallback if ai_client is older
    import ssl

    def _get_shared_ssl_context():
        return ssl.create_default_context()

    def _decompress_http_body(raw_bytes: bytes, _headers: object, _max_bytes: int) -> bytes:
        return raw_bytes

    def _is_ssl_or_proxy_transport_error(_exc: Exception) -> bool:
        return False

    def _build_proxy_url(proxy_url: str, username: str = "", password: str = "") -> str:
        raw = str(proxy_url or "").strip()
        if not raw:
            return ""
        if "://" not in raw:
            raw = f"http://{raw}"
        if not username:
            return raw
        parsed = urllib.parse.urlsplit(raw)
        host = parsed.hostname or ""
        if not host:
            return raw
        host_part = f"[{host}]" if ":" in host else host
        if parsed.port:
            host_part = f"{host_part}:{parsed.port}"
        netloc = f"{urllib.parse.quote(username, safe='')}:{urllib.parse.quote(password or '', safe='')}@{host_part}"
        return urllib.parse.urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))


PUBLIC_KEY_B64 = "Osp4vuMtMiVsTxR4LSK2iM3j2b6xpB+rlP1yIEVHb10="
RELEASE_API = f"https://api.github.com/repos/{GITHUB_REPOSITORY}/releases/latest"
ALLOWED_UPDATE_HOSTS = (
    "github.com",
    "api.github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "codeload.github.com",
)
MAX_UPDATE_BYTES = 500 * 1024 * 1024
MAX_JSON_BYTES = 2 * 1024 * 1024


def _canonical(payload: Dict) -> bytes:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _version_tuple(value: str):
    parts = []
    for item in str(value or "0").lstrip("vV").split("."):
        match = re.match(r"(\d+)", item.strip())
        parts.append(int(match.group(1)) if match else 0)
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts) or (0,)


def _is_allowed_update_url(url: str) -> bool:
    parsed = urllib.parse.urlsplit(str(url or "").strip())
    if parsed.scheme != "https":
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        return False
    return host in ALLOWED_UPDATE_HOSTS or host.endswith(".githubusercontent.com")


def _is_valid_sha256(value: str) -> bool:
    raw = str(value or "").strip()
    if len(raw) != 64:
        return False
    try:
        int(raw, 16)
        return True
    except ValueError:
        return False


class _AllowedHostRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Ensure every redirect hop stays within the trusted GitHub HTTPS allowlist."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        if not _is_allowed_update_url(resolved):
            raise ValueError("更新重定向地址不在受信任的 GitHub 域名白名单内")
        return super().redirect_request(req, fp, code, msg, headers, resolved)


class UpdateManager:
    def __init__(
        self,
        proxy_url: str = "",
        proxy_username: str = "",
        proxy_password: str = "",
        proxy_provider: Optional[Callable[[], Dict[str, str]]] = None,
    ):
        self._proxy_url = str(proxy_url or "").strip()
        self._proxy_username = str(proxy_username or "").strip()
        self._proxy_password = str(proxy_password or "")
        self._proxy_provider = proxy_provider

    def _resolved_proxy(self) -> tuple[str, str, str]:
        proxy_url = self._proxy_url
        proxy_username = self._proxy_username
        proxy_password = self._proxy_password
        if self._proxy_provider is not None:
            try:
                cfg = self._proxy_provider() or {}
                if "proxy_url" in cfg:
                    proxy_url = str(cfg.get("proxy_url") or "").strip()
                if "proxy_username" in cfg:
                    proxy_username = str(cfg.get("proxy_username") or "").strip()
                if "proxy_password" in cfg:
                    proxy_password = str(cfg.get("proxy_password") or "")
            except Exception:
                pass
        return proxy_url, proxy_username, proxy_password

    def _build_opener(self, *, force_direct: bool = False) -> urllib.request.OpenerDirector:
        proxy_url, proxy_username, proxy_password = self._resolved_proxy()
        handlers: list = [_AllowedHostRedirectHandler()]
        if force_direct:
            handlers.append(urllib.request.ProxyHandler({}))
        elif proxy_url:
            authed = _build_proxy_url(proxy_url, proxy_username, proxy_password)
            handlers.append(urllib.request.ProxyHandler({"http": authed, "https": authed}))
        handlers.append(urllib.request.HTTPSHandler(context=_get_shared_ssl_context()))
        return urllib.request.build_opener(*handlers)

    def _open_url(self, request: urllib.request.Request, *, timeout: int):
        explicit_proxy, _, _ = self._resolved_proxy()
        opener = self._build_opener()
        try:
            return opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            code = exc.code
            try:
                exc.close()
            except Exception:
                pass
            if code == 403:
                raise RuntimeError("GitHub API 请求频率受限（HTTP 403），请稍后再试或配置代理") from None
            if code == 404:
                raise RuntimeError("未找到可用的更新发布信息（HTTP 404）") from None
            raise RuntimeError(f"更新服务器返回 HTTP {code}") from None
        except (http.client.HTTPException, urllib.error.URLError, socket.timeout, TimeoutError) as exc:
            reason = getattr(exc, "reason", exc)
            can_direct_fallback = (
                not explicit_proxy
                and (_is_ssl_or_proxy_transport_error(exc) or isinstance(reason, ConnectionRefusedError))
            )
            if can_direct_fallback:
                try:
                    if urllib.request.getproxies():
                        return self._build_opener(force_direct=True).open(request, timeout=timeout)
                except urllib.error.HTTPError as fb_http:
                    fb_code = fb_http.code
                    try:
                        fb_http.close()
                    except Exception:
                        pass
                    if fb_code == 403:
                        raise RuntimeError("GitHub API 请求频率受限（HTTP 403），请稍后再试或配置代理") from None
                    if fb_code == 404:
                        raise RuntimeError("未找到可用的更新发布信息（HTTP 404）") from None
                    raise RuntimeError(f"更新服务器返回 HTTP {fb_code}") from None
                except Exception:
                    pass
            if isinstance(reason, ssl.SSLError) or "eof" in str(reason).lower():
                raise RuntimeError(
                    f"无法连接 GitHub 更新服务器（TLS 握手被代理或 VPN 中断：{reason}）；请切换 VPN 节点或在设置中检查代理"
                ) from None
            raise RuntimeError(f"无法连接 GitHub 更新服务器：{reason}；如网络受限请先在设置中配置代理") from None

    def _get_json(self, url: str) -> Dict:
        if not _is_allowed_update_url(url):
            raise ValueError("更新地址不在受信任的 GitHub 域名白名单内")
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "Accept-Encoding": "gzip, deflate",
                "User-Agent": f"WeChat-AI-Summary/{APP_VERSION}",
            },
        )
        with self._open_url(request, timeout=20) as response:
            try:
                raw_bytes = response.read(MAX_JSON_BYTES + 1)
            except TypeError:
                raw_bytes = response.read()
            if len(raw_bytes) > MAX_JSON_BYTES:
                raise RuntimeError("更新元数据体积异常，已中止解析")
            raw_bytes = _decompress_http_body(raw_bytes, getattr(response, "headers", None) or {}, MAX_JSON_BYTES)
            try:
                parsed = json.loads(raw_bytes.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                raise RuntimeError("更新服务器返回了无法解析的 JSON 数据") from None
        if not isinstance(parsed, dict):
            raise RuntimeError("更新服务器返回的 JSON 结构无效")
        return parsed

    def verify_manifest(self, manifest: Dict) -> Dict:
        signature = manifest.get("signature", "")
        unsigned = dict(manifest)
        unsigned.pop("signature", None)
        try:
            key = Ed25519PublicKey.from_public_bytes(base64.b64decode(PUBLIC_KEY_B64))
            key.verify(base64.b64decode(signature), _canonical(unsigned))
        except Exception:
            raise RuntimeError("更新清单数字签名无效，已拒绝下载") from None
        manifest_repo = str(unsigned.get("repository") or "").strip()
        if manifest_repo and manifest_repo.lower() != str(GITHUB_REPOSITORY).lower():
            raise RuntimeError("更新清单所属仓库不匹配，已拒绝下载")
        return unsigned

    def check(self) -> Dict:
        release = self._get_json(RELEASE_API)
        manifest_asset = next((a for a in release.get("assets", []) if a.get("name") == "update-manifest.json"), None)
        if not manifest_asset:
            tag_name = str(release.get("tag_name") or "").strip()
            html_url = str(release.get("html_url") or "").strip()
            safe_url = html_url if _is_allowed_update_url(html_url) else f"https://github.com/{GITHUB_REPOSITORY}/releases"
            if not tag_name:
                return {"available": False, "message": "最新 Release 未提供签名更新清单"}
            available = _version_tuple(tag_name) > _version_tuple(APP_VERSION)
            return {
                "available": available,
                "signed": False,
                "current_version": APP_VERSION,
                "latest_version": tag_name,
                "release_url": safe_url,
                "asset": {},
                "message": (
                    f"发现新版本 {tag_name}，可前往 GitHub Release 下载最新 EXE / ZIP"
                    if available
                    else f"当前已是最新版本（v{APP_VERSION}）"
                ),
            }
        manifest_url = str(manifest_asset.get("browser_download_url") or "")
        manifest = self.verify_manifest(self._get_json(manifest_url))
        latest_version = str(manifest.get("version") or "")
        available = _version_tuple(latest_version) > _version_tuple(APP_VERSION)
        asset_info = manifest.get("asset")
        return {
            "available": available,
            "signed": True,
            "current_version": APP_VERSION,
            "latest_version": latest_version,
            "adapter_version": manifest.get("adapter_version", ""),
            "asset": asset_info if isinstance(asset_info, dict) else {},
            "message": "发现新版本" if available else "当前已是最新版本",
        }

    def stage(self, asset: Dict) -> Path:
        if not isinstance(asset, dict):
            raise ValueError("更新资源信息无效或不在受信任域名内")
        url = str(asset.get("url") or "").strip()
        expected = str(asset.get("sha256") or "").strip()
        name = Path(str(asset.get("name") or "update.zip")).name
        if not _is_allowed_update_url(url) or not _is_valid_sha256(expected):
            raise ValueError("更新资源信息无效或不在受信任域名内")
        if not name.lower().endswith(".zip") or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*\.zip", name, re.I):
            raise ValueError("更新包文件名不合法，必须是安全命名的 .zip 压缩文件")

        target_dir = DATA_DIR / "updates"
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / name
        if target.exists() and target.is_file():
            try:
                existing_digest = hashlib.sha256()
                with open(target, "rb") as existing_file:
                    while True:
                        block = existing_file.read(1024 * 1024)
                        if not block:
                            break
                        existing_digest.update(block)
                if existing_digest.hexdigest().lower() == expected.lower():
                    return target
            except OSError:
                pass
        part_path = target.with_suffix(f"{target.suffix}.{os.getpid()}.{threading.get_ident()}.part")

        request = urllib.request.Request(url, headers={"User-Agent": f"WeChat-AI-Summary/{APP_VERSION}"})
        digest = hashlib.sha256()
        downloaded = 0
        try:
            with self._open_url(request, timeout=120) as response, open(part_path, "wb") as output:
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    downloaded += len(chunk)
                    if downloaded > MAX_UPDATE_BYTES:
                        raise RuntimeError("更新包体积超出安全上限，已中止下载")
                    digest.update(chunk)
                    output.write(chunk)
            if digest.hexdigest().lower() != expected.lower():
                raise RuntimeError("更新包哈希校验失败，文件已删除")
            for attempt in range(5):
                try:
                    os.replace(part_path, target)
                    break
                except PermissionError:
                    if attempt >= 4:
                        raise
                    time.sleep(0.05 * (attempt + 1))
            return target
        except PermissionError as exc:
            part_path.unlink(missing_ok=True)
            raise RuntimeError(f"更新包目标文件被占用，请关闭占用程序后重试：{exc}") from None
        except (http.client.HTTPException, socket.timeout, TimeoutError, ConnectionResetError, OSError) as exc:
            part_path.unlink(missing_ok=True)
            raise RuntimeError(f"更新包下载中断，请检查网络或代理后重试：{exc}") from None
        except Exception:
            part_path.unlink(missing_ok=True)
            raise