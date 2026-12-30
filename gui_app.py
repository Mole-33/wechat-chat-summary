"""Windows launcher for the local dashboard."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import secrets
import shutil
import socket
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path
from typing import Dict, Optional, Tuple

from config import APP_NAME, APP_VERSION, DATA_DIR, LOGS_DIR, REPORTS_DIR, RUNTIME_DIR, USER_DATA_DIR
try:
    from config import ensure_app_dirs
except ImportError:  # pragma: no cover
    def ensure_app_dirs() -> None:
        LOGS_DIR.mkdir(parents=True, exist_ok=True)


LOGGER = logging.getLogger("wechat_ai_summary")
PORT_START = 18989
PORT_END = 19038
INSTANCE_FILE = LOGS_DIR / "instance.json"
_NULL_STREAMS = []

# Always bypass system/environment HTTP proxies for local 127.0.0.1 probes.
_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def ensure_standard_streams() -> None:
    """Give windowed PyInstaller builds writable stdout/stderr placeholders.

    ``--windowed`` intentionally sets these streams to ``None``.  Database
    recovery code may still emit diagnostics while rebuilding a live WAL;
    without a placeholder that diagnostic can mask the recoverable SQLite
    error with ``NoneType has no attribute write`` and stop real-time reads.
    """
    for name in ("stdout", "stderr"):
        if getattr(sys, name, None) is None:
            stream = open(os.devnull, "w", encoding="utf-8")
            _NULL_STREAMS.append(stream)
            setattr(sys, name, stream)


_LOG_SECRET_PATTERNS = (
    (
        re.compile(
            r"(?<![A-Za-z0-9_\-])(?:sk[-_][A-Za-z0-9_\-]{12,}|ghp_[A-Za-z0-9]{16,}|"
            r"github_pat_[A-Za-z0-9_]{16,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_\-]{20,})(?![A-Za-z0-9_\-])"
        ),
        "[REDACTED_KEY]",
    ),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._\-~+/=]{8,}"), r"\1[REDACTED_TOKEN]"),
    (re.compile(r"(?i)(/hook/)[A-Za-z0-9._\-]{8,}"), r"\1[REDACTED_TOKEN]"),
    (re.compile(r"(?i)([?&](?:token|key|sign|access_token|secret)=)[^&\s\"']+"), r"\1[REDACTED]"),
    (re.compile(r"(https?://)([^:@\s/]+):([^@\s/]+)@"), r"\1\2:[REDACTED]@"),
    (re.compile(r"(?i)[A-Za-z]:\\Users\\[^\\/\s\"']+"), "%USERPROFILE%"),
    (re.compile(r"(?i)(?:/Users|/home)/[^/\s\"']+"), "~"),
)


def _redact_log_text(text: str) -> str:
    cleaned = str(text or "")
    for pattern, repl in _LOG_SECRET_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    return cleaned


def cleanup_stale_temp_artifacts(
    *,
    data_dir: Path = DATA_DIR,
    logs_dir: Path = LOGS_DIR,
    reports_dir: Optional[Path] = None,
    runtime_dir: Path = RUNTIME_DIR,
    temp_root: Optional[Path] = None,
    max_age_seconds: float = 3600.0,
) -> Dict[str, int]:
    """Reclaim orphan .tmp files and stale decrypted WeChat working directories after abnormal exits.

    Must only be called when single-instance ownership is established (or during clean shutdown).
    """
    now = time.time()
    cutoff = now - max(0.0, float(max_age_seconds))
    removed_files = 0
    removed_dirs = 0

    resolved_reports = (
        reports_dir
        if reports_dir is not None
        else (REPORTS_DIR if (data_dir == DATA_DIR and logs_dir == LOGS_DIR) else None)
    )
    sweep_targets = [
        (data_dir, ".tmp"),
        (logs_dir, ".tmp"),
        (Path(data_dir) / "updates", ".part"),
    ]
    if resolved_reports is not None:
        sweep_targets.append((resolved_reports, ".tmp"))

    for folder, suffix in sweep_targets:
        try:
            p = Path(folder)
            if not p.exists() or not p.is_dir():
                continue
            for entry in p.iterdir():
                if not entry.is_file() or entry.suffix.lower() != suffix:
                    continue
                try:
                    if max_age_seconds <= 0 or entry.stat().st_mtime <= cutoff:
                        entry.unlink(missing_ok=True)
                        removed_files += 1
                except OSError:
                    continue
        except OSError:
            continue

    protected_paths = set()
    for base in (data_dir, logs_dir, resolved_reports, USER_DATA_DIR):
        if base is None:
            continue
        try:
            resolved_p = Path(base).resolve()
            protected_paths.add(resolved_p)
            protected_paths.update(resolved_p.parents)
        except OSError:
            continue

    scan_roots = []
    if runtime_dir is not None:
        scan_roots.append((Path(runtime_dir), ""))
    resolved_temp = Path(temp_root) if temp_root is not None else Path(tempfile.gettempdir())
    scan_roots.append((resolved_temp, "wechat-ai-summary-"))

    for root, prefix in scan_roots:
        try:
            if not root.exists() or not root.is_dir():
                continue
            for entry in root.iterdir():
                if not entry.is_dir():
                    continue
                if prefix:
                    if not entry.name.startswith(prefix) or entry.name == "wechat-ai-summary-runtime":
                        continue
                try:
                    if entry.resolve() in protected_paths:
                        continue
                except OSError:
                    continue
                try:
                    if max_age_seconds <= 0 or entry.stat().st_mtime <= cutoff:
                        shutil.rmtree(entry, ignore_errors=True)
                        if not entry.exists():
                            removed_dirs += 1
                except OSError:
                    continue
        except OSError:
            continue

    if removed_files or removed_dirs:
        LOGGER.info("已自动回收残留临时产物：文件 %d 个，目录 %d 个", removed_files, removed_dirs)
    return {"removed_files": removed_files, "removed_dirs": removed_dirs}


class _SecretRedactingFilter(logging.Filter):
    """Scrub API keys, Bearer/query tokens, and proxy credentials before writing logs to disk."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            redacted = _redact_log_text(rendered)
            if redacted != rendered:
                record.msg = redacted
                record.args = ()
            if record.exc_text:
                record.exc_text = _redact_log_text(record.exc_text)
        except Exception:
            pass
        return True


class _RedactingFormatter(logging.Formatter):
    """Ensure formatted exception tracebacks are also scrubbed before hitting app.log."""

    def format(self, record: logging.LogRecord) -> str:
        return _redact_log_text(super().format(record))


def configure_logging() -> Path:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOGS_DIR / "app.log"
    if not LOGGER.handlers:
        LOGGER.setLevel(logging.INFO)
        handler = RotatingFileHandler(log_path, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
        handler.setFormatter(_RedactingFormatter("%(asctime)s %(levelname)s %(message)s"))
        handler.addFilter(_SecretRedactingFilter())
        LOGGER.addHandler(handler)
    return log_path


def show_error(message: str, log_path: Path | None = None) -> None:
    detail = message
    if log_path:
        detail += f"\n\n诊断日志：{log_path}"
    if sys.platform == "win32":
        ctypes.windll.user32.MessageBoxW(None, detail, f"{APP_NAME} - 启动失败", 0x10)
    else:
        print(detail, file=sys.stderr)


def _build_dashboard_url(port: int, token: str = "") -> str:
    base = f"http://127.0.0.1:{port}"
    if token:
        return f"{base}/?token={urllib.parse.quote(token, safe='')}"
    return base


def _redact_url_for_log(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))


def _probe_instance_port(port: int, timeout: float = 0.2) -> bool:
    """Check whether our dashboard is listening on 127.0.0.1:port without using system proxy."""
    for endpoint in ("/api/heartbeat", "/api/status"):
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{port}{endpoint}", method="GET")
            with _LOCAL_OPENER.open(req, timeout=timeout) as response:
                try:
                    raw = response.read(65536)
                except TypeError:
                    raw = response.read()
                payload = json.loads(raw.decode("utf-8"))
            if payload.get("app_name") == APP_NAME:
                return True
        except Exception:
            continue
    return False


def _read_instance_record(instance_file: Optional[Path] = None) -> dict:
    path = instance_file or INSTANCE_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _pid_is_alive(pid: object) -> bool:
    """Fast check whether a recorded instance PID still exists, avoiding slow loopback timeouts."""
    if not isinstance(pid, int) or pid <= 0:
        return True
    if sys.platform == "win32":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        # PROCESS_QUERY_LIMITED_INFORMATION = 0x1000; STILL_ACTIVE = 259.
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return ctypes.get_last_error() == 5  # Access denied means process exists.
        try:
            exit_code = wintypes.DWORD(0)
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == 259
            return True
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True


def _write_instance_record(port: int, token: str, instance_file: Optional[Path] = None) -> None:
    path = instance_file or INSTANCE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "app_name": APP_NAME,
        "pid": os.getpid(),
        "port": int(port),
        "token": token,
    }
    tmp_path = path.with_suffix(f".{os.getpid()}.tmp")
    try:
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _clear_instance_record(port: int, instance_file: Optional[Path] = None) -> None:
    path = instance_file or INSTANCE_FILE
    try:
        record = _read_instance_record(path)
        if record.get("pid") == os.getpid() and record.get("port") == port:
            path.unlink(missing_ok=True)
    except Exception:
        pass


def find_free_port(start_port: int = PORT_START) -> int:
    for port in range(start_port, PORT_END + 1):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                sock.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise RuntimeError("本地端口 18989–19038 均被占用，请关闭占用端口的程序后重试")


def bind_gui_server(start_port: int = PORT_START, *, session_token: str = "") -> Tuple[object, int]:
    """Bind the HTTP server directly to the first available port to avoid TOCTOU races."""
    from gui.server import create_gui_server

    for port in range(start_port, PORT_END + 1):
        try:
            server = create_gui_server(port, session_token=session_token)
            return server, port
        except OSError:
            continue
    raise RuntimeError("本地端口 18989–19038 均被占用，请关闭占用端口的程序后重试")


def find_existing_instance(*, scan_ports: bool = False, instance_file: Optional[Path] = None) -> str:
    """Locate an already-running dashboard instance in O(1) via instance.json, with optional fallback scan."""
    record = _read_instance_record(instance_file)
    port = record.get("port")
    if isinstance(port, int) and PORT_START <= port <= PORT_END:
        if _pid_is_alive(record.get("pid")) and _probe_instance_port(port, timeout=0.25):
            return _build_dashboard_url(port, str(record.get("token") or ""))

    if not scan_ports:
        return ""

    for candidate in range(PORT_START, PORT_END + 1):
        if candidate == port:
            continue
        if _probe_instance_port(candidate, timeout=0.15):
            return _build_dashboard_url(candidate)
    return ""


def open_existing_dashboard(url: str) -> None:
    LOGGER.info("检测到已运行实例：%s", _redact_url_for_log(url))
    if not webbrowser.open(url, new=2):
        show_error(f"应用已在后台运行，请在浏览器中打开：\n{url}")


def launch_default_browser(url: str) -> bool:
    """Open the dashboard with the user's Windows default browser."""
    if os.getenv("WECHAT_AI_SUMMARY_NO_BROWSER") == "1":
        LOGGER.info("测试模式：跳过默认浏览器")
        return True
    opened = bool(webbrowser.open(url, new=2))
    safe_url = _redact_url_for_log(url)
    if opened:
        LOGGER.info("已使用系统默认浏览器打开：%s", safe_url)
    else:
        LOGGER.warning("系统未能自动打开默认浏览器：%s", safe_url)
    return opened


def _create_single_instance_mutex():
    if sys.platform != "win32":
        return None, False
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    if os.getenv("WECHAT_AI_SUMMARY_HOME"):
        home_hash = hashlib.sha256(str(USER_DATA_DIR).lower().encode("utf-8")).hexdigest()[:12]
        mutex_name = f"Local\\WeChatAISummary-{home_hash}"
    else:
        mutex_name = "Local\\WeChatAISummary-0E5F9A31"
    handle = kernel32.CreateMutexW(None, False, mutex_name)
    last_error = ctypes.get_last_error()
    # ERROR_ALREADY_EXISTS (183) or ERROR_ACCESS_DENIED (5, when elevated instance owns the mutex).
    already_exists = (last_error == 183) or (not handle and last_error == 5)
    return handle, already_exists


def _close_mutex(mutex_handle) -> None:
    if mutex_handle and sys.platform == "win32":
        ctypes.windll.kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        ctypes.windll.kernel32.CloseHandle.restype = wintypes.BOOL
        ctypes.windll.kernel32.CloseHandle(mutex_handle)


def _has_cli_flag(flag: str, argv: Optional[list] = None) -> bool:
    args = list(sys.argv[1:] if argv is None else argv)
    return flag in args


def _parse_wait_pid(argv: Optional[list] = None) -> int:
    """Parse optional --wait-pid <pid> passed during UAC admin relaunch handoff."""
    args = list(sys.argv[1:] if argv is None else argv)
    for idx, token in enumerate(args):
        raw = ""
        if token == "--wait-pid" and idx + 1 < len(args):
            raw = str(args[idx + 1])
        elif token.startswith("--wait-pid="):
            raw = token.split("=", 1)[1]
        if raw:
            try:
                pid = int(raw.strip())
                return pid if pid > 0 else 0
            except ValueError:
                return 0
    return 0


def _wait_for_previous_pid(old_pid: int, *, timeout_seconds: float = 15.0) -> None:
    """Wait briefly for a handoff predecessor process to exit and release its mutex/port."""
    if old_pid <= 0 or old_pid == os.getpid():
        return
    deadline = time.monotonic() + max(0.5, float(timeout_seconds))
    while time.monotonic() < deadline and _pid_is_alive(old_pid):
        time.sleep(0.15)


def run() -> None:
    ensure_app_dirs()
    log_path = configure_logging()
    LOGGER.info("启动 %s v%s，PID=%s", APP_NAME, APP_VERSION, os.getpid())

    wait_pid = _parse_wait_pid()
    if wait_pid:
        LOGGER.info("等待旧实例退出（PID=%s）...", wait_pid)
        _wait_for_previous_pid(wait_pid)

    mutex_handle, already_exists = _create_single_instance_mutex()
    try:
        if already_exists:
            existing = find_existing_instance(scan_ports=False)
            if existing:
                open_existing_dashboard(existing)
                return
            for _ in range(24):
                time.sleep(0.25)
                existing = find_existing_instance(scan_ports=False)
                if existing:
                    open_existing_dashboard(existing)
                    return
                # If the predecessor exited during handoff/shutdown, re-acquire mutex ownership cleanly.
                _close_mutex(mutex_handle)
                mutex_handle, already_exists = _create_single_instance_mutex()
                if not already_exists:
                    break
            if already_exists:
                existing = find_existing_instance(scan_ports=True)
                if existing:
                    open_existing_dashboard(existing)
                    return
                raise RuntimeError("另一个实例正在启动，请稍候再试")

        existing = find_existing_instance(scan_ports=False)
        if existing:
            open_existing_dashboard(existing)
            return

        from gui.server import state

        session_token = secrets.token_urlsafe(32)
        server, port = bind_gui_server(PORT_START, session_token=session_token)
        dashboard_url = _build_dashboard_url(port, session_token)
        _write_instance_record(port, session_token)

        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        LOGGER.info("本地服务已启动：http://127.0.0.1:%s", port)
        # Sweep stale crash artifacts (>60s old) asynchronously after server boot so cold start never blocks.
        threading.Thread(
            target=cleanup_stale_temp_artifacts,
            kwargs={"max_age_seconds": 60.0},
            name="wx-startup-cleanup",
            daemon=True,
        ).start()
        state.restore_saved_session_async()

        tray = None
        cleanup_done = threading.Event()
        start_in_tray = _has_cli_flag("--tray")
        if getattr(sys, "frozen", False) and sys.platform == "win32":
            # Auto-refresh stale HKCU Run autostart path after upgrading versioned single-file EXE.
            try:
                from core.autostart import autostart_status, set_autostart

                auto_info = autostart_status()
                if auto_info.get("enabled") and auto_info.get("stale"):
                    set_autostart(True)
                    LOGGER.info("已自动更新开机自启动注册路径至当前版本 EXE")
            except Exception as exc:
                LOGGER.debug("检查开机自启动路径失败（已忽略）：%s", exc)
        if sys.platform == "win32" and os.getenv("WECHAT_AI_SUMMARY_NO_BROWSER") != "1":
            try:
                from core.tray import WindowsTrayIcon

                def _open_logs_folder() -> None:
                    try:
                        LOGS_DIR.mkdir(parents=True, exist_ok=True)
                        os.startfile(LOGS_DIR.resolve())
                    except OSError:
                        pass

                def _request_exit() -> None:
                    state.should_exit = True

                tray = WindowsTrayIcon(
                    f"{APP_NAME} v{APP_VERSION}（双击打开看板）",
                    on_open=lambda: launch_default_browser(dashboard_url),
                    on_logs=_open_logs_folder,
                    on_exit=_request_exit,
                    cleanup_done=cleanup_done,
                )
                tray.start()
            except Exception as exc:
                LOGGER.debug("启动系统托盘失败（已忽略）：%s", exc)

        try:
            if start_in_tray and tray is not None:
                LOGGER.info("开机静默驻留模式（--tray）：跳过自动打开浏览器，可双击系统托盘打开看板")
            elif not launch_default_browser(dashboard_url):
                show_error(f"无法自动打开默认浏览器，请手动访问：\n{dashboard_url}", log_path)
            while not state.should_exit:
                state.wait_for_exit(5.0)
        finally:
            _clear_instance_record(port)
            # Stop HTTP server and wipe decrypted temp copies BEFORE signaling WM_ENDSESSION cleanup_done
            # so Windows shutdown never terminates the process with plaintext DB copies stranded on disk.
            try:
                server.shutdown()
            finally:
                server.server_close()
            state.cleanup()
            try:
                from core.ai_client import close_shared_https_pool

                close_shared_https_pool()
            except Exception:
                pass
            cleanup_stale_temp_artifacts(max_age_seconds=0.0)
            cleanup_done.set()
            if tray is not None and not getattr(tray, "ending_session", False):
                tray.stop()
            LOGGER.info("应用已安全退出")
    finally:
        _close_mutex(mutex_handle)


def main() -> None:
    log_path = None
    try:
        ensure_standard_streams()
        log_path = configure_logging()
        run()
    except Exception as exc:
        try:
            LOGGER.exception("启动失败")
        except Exception:
            traceback.print_exc()
        show_error(f"应用启动失败：{exc}", log_path)


if __name__ == "__main__":
    main()