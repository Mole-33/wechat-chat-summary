"""Best-effort Windows desktop notifications."""

from __future__ import annotations

import logging
import re
import sys
import threading

try:
    from config import APP_NAME
except ImportError:  # pragma: no cover
    APP_NAME = "微信群聊 AI 总结助手"


LOGGER = logging.getLogger("wechat_ai_summary")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_LINEBREAK_RE = re.compile(r"[\r\n]+")
_MAX_TITLE_LEN = 100
_MAX_MESSAGE_LEN = 240
_TOAST_SEMAPHORE = threading.Semaphore(2)


def _clean_text(value: object, max_len: int, *, single_line: bool = False) -> str:
    text = _CONTROL_RE.sub("", str(value or ""))
    if single_line:
        text = _LINEBREAK_RE.sub(" ", text)
    text = text.strip()
    if len(text) > max_len:
        return text[: max_len - 1] + "…"
    return text


def _show_windows_toast(title: str, message: str) -> None:
    try:
        from winotify import Notification

        Notification(app_id=APP_NAME, title=title, msg=message).show()
    except Exception as exc:
        # Notifications are helpful but must never break a summary job.
        LOGGER.debug("桌面通知发送失败（已忽略）：%s", exc)


def _show_windows_toast_bounded(title: str, message: str) -> None:
    try:
        _show_windows_toast(title, message)
    finally:
        _TOAST_SEMAPHORE.release()


def notify(title: str, message: str, *, non_blocking: bool = True) -> None:
    """Send a best-effort Windows desktop toast notification with bounded concurrency."""
    if sys.platform != "win32":
        return
    clean_title = _clean_text(title, _MAX_TITLE_LEN, single_line=True)
    clean_message = _clean_text(message, _MAX_MESSAGE_LEN)
    if not clean_title and not clean_message:
        return
    if non_blocking:
        if not _TOAST_SEMAPHORE.acquire(blocking=False):
            LOGGER.debug("桌面通知并发已达上限，跳过重复弹窗")
            return
        try:
            threading.Thread(
                target=_show_windows_toast_bounded,
                args=(clean_title, clean_message),
                daemon=True,
            ).start()
        except RuntimeError:
            _TOAST_SEMAPHORE.release()
    else:
        _show_windows_toast(clean_title, clean_message)
