"""Privacy-bounded read-only adapter for Windows WeChat 4.x databases."""

from __future__ import annotations

from dataclasses import dataclass
import concurrent.futures
import gc
import logging
import os
import shutil
import sqlite3
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple

from core.models import ChatMessage
from vendor.wechat4_db import (
    PAGE_SZ,
    STAMP_VERSION,
    WeChatDB,
    _MSG_DB_RE,
    _md5_hex,
    _sqlite_ro_uri,
    _sqlite_text_factory,
    auto_detect_db_dir,
    list_accounts,
)


LOGGER = logging.getLogger("wechat_ai_summary")
LARGE_DB_THRESHOLD_BYTES = 64 * 1024 * 1024
PROCESS_CHECK_TTL_SECONDS = 2.5
_MAX_MESSAGE_CHARS = 32_768
_RICH_TEXT_TYPE_MAP = {
    "文本": "text",
    "引用回复": "quote",
    "链接": "link",
    "文件": "file",
    "聊天记录": "forward",
    "小程序": "miniprogram",
    "群公告": "notice",
    "笔记": "note",
}
_IGNORED_SYSTEM_SESSIONS = frozenset({
    "weixin", "newsapp", "fmessage", "medianote", "floatbottle", "qmessage",
    "tmessage", "qqmail", "brandsessionholder", "notifymessage",
    "chatroom_session_box", "officialaccounts", "service_officialaccounts",
    "weixinguanhaozhushou", "mphelper", "qqsync",
})

_PROCESS_CACHE_LOCK = threading.Lock()
_PROCESS_CACHE_VALUE: Optional[bool] = None
_PROCESS_CACHE_TS: float = 0.0


class _ShardRWLock:
    """Lightweight reader-writer lock protecting an immutable=1 decrypted shard against concurrent writes."""

    def __init__(self) -> None:
        self._cond = threading.Condition(threading.Lock())
        self._readers = 0
        self._writer = False
        self._waiting_writers = 0

    def acquire_read(self) -> None:
        with self._cond:
            while self._writer or self._waiting_writers > 0:
                self._cond.wait()
            self._readers += 1

    def release_read(self) -> None:
        with self._cond:
            if self._readers > 0:
                self._readers -= 1
                if self._readers == 0:
                    self._cond.notify_all()

    def acquire_write(self) -> None:
        with self._cond:
            self._waiting_writers += 1
            try:
                while self._writer or self._readers > 0:
                    self._cond.wait()
                self._writer = True
            finally:
                self._waiting_writers -= 1

    def downgrade_write_to_read(self) -> None:
        """Atomically release exclusive write access while retaining a shared reader slot."""
        with self._cond:
            self._writer = False
            self._readers += 1
            self._cond.notify_all()

    def release_write(self) -> None:
        with self._cond:
            self._writer = False
            self._cond.notify_all()


class _TrackedShardConnection(sqlite3.Connection):
    """Read-only SQLite connection that releases its shard RWLock read slot upon close()."""

    _shard_rwlock: Optional[_ShardRWLock] = None
    _rwlock_released: bool = True

    def attach_shard_rwlock(self, rwlock: _ShardRWLock) -> None:
        self._shard_rwlock = rwlock
        self._rwlock_released = False

    def _release_shard_rwlock(self) -> None:
        if not self._rwlock_released:
            self._rwlock_released = True
            rw = self._shard_rwlock
            self._shard_rwlock = None
            if rw is not None:
                rw.release_read()

    def close(self) -> None:
        try:
            super().close()
        finally:
            self._release_shard_rwlock()

    def __del__(self) -> None:
        self._release_shard_rwlock()


@dataclass(frozen=True)
class _StampInfo:
    """Structured view of vendor-compatible .stamp metadata."""

    version: int
    src_mtime: float
    src_size: int
    wal_mtime: float
    wal_size: int
    applied: int
    wal_salt: str

    def serialize(self) -> str:
        # Keep comma-separated format compatible with vendor.wechat4_db.WeChatDB._open.
        return (
            f"{self.version},{self.src_mtime!r},{self.src_size},"
            f"{self.wal_mtime!r},{self.wal_size},{self.applied},{self.wal_salt}"
        )

    @classmethod
    def parse(cls, raw: str) -> Optional["_StampInfo"]:
        parts = raw.strip().split(",")
        if len(parts) < 7:
            return None
        try:
            return cls(
                version=int(parts[0]),
                src_mtime=float(parts[1]),
                src_size=int(parts[2]),
                wal_mtime=float(parts[3]),
                wal_size=int(parts[4]),
                applied=int(parts[5]),
                wal_salt=parts[6],
            )
        except ValueError:
            return None


def _safe_int(raw_value: object, default: int = 0) -> int:
    try:
        return int(raw_value)
    except (TypeError, ValueError):
        return default


def _sanitize_message_content(raw_value: object) -> str:
    """Decode bytes/str safely, strip NUL bytes, and bound abnormally huge single-message blobs."""
    if raw_value is None:
        return ""
    if isinstance(raw_value, (bytes, bytearray)):
        text = bytes(raw_value).decode("utf-8", errors="replace")
    else:
        text = str(raw_value)
    if "\x00" in text:
        text = text.replace("\x00", "")
    if len(text) > _MAX_MESSAGE_CHARS:
        text = text[: _MAX_MESSAGE_CHARS - 20].rstrip() + "…（单条过长已截断）"
    return text


def _safe_timestamp(raw_value: object) -> datetime:
    """Convert WeChat unix timestamps safely on Windows (tolerating ms or corrupt values)."""
    try:
        ts = int(raw_value or 0)
    except (TypeError, ValueError):
        return datetime(1970, 1, 1)
    if ts > 10_000_000_000:
        ts //= 1000
    if ts <= 0:
        return datetime(1970, 1, 1)
    try:
        return datetime.fromtimestamp(ts)
    except (OSError, OverflowError, ValueError):
        return datetime(1970, 1, 1)


def detect_db_dir() -> Optional[str]:
    """Find xwechat_files across current and common WeChat 4.x locations."""
    candidates = [auto_detect_db_dir()]
    appdata = os.getenv("APPDATA", "")
    userprofile = os.getenv("USERPROFILE", "")
    if appdata:
        candidates.append(str(Path(appdata) / "Tencent" / "xwechat" / "xwechat_files"))
    if userprofile:
        candidates.extend([
            str(Path(userprofile) / "Documents" / "xwechat_files"),
            str(Path(userprofile) / "Documents" / "WeChat Files"),
        ])
    for candidate in candidates:
        if not candidate or not Path(candidate).is_dir():
            continue
        try:
            if any((child / "db_storage").is_dir() for child in Path(candidate).iterdir() if child.is_dir()):
                return candidate
        except OSError:
            continue
    return None


class EphemeralWeChatDB(WeChatDB):
    """WeChatDB variant that never loads or writes persistent key caches."""

    def _ensure_ephemeral_state(self) -> None:
        if not hasattr(self, "_page_tags"):
            self._page_tags: Dict[str, bytearray] = {}
        if not hasattr(self, "_dirty_wal_pages"):
            self._dirty_wal_pages: Dict[str, Set[int]] = {}
        if not hasattr(self, "_polled_shard_gen"):
            self._polled_shard_gen: Dict[Tuple[str, str], tuple] = {}
        if not hasattr(self, "_stamp_cache"):
            self._stamp_cache: Dict[str, Tuple[tuple, int]] = {}
        if not hasattr(self, "_shard_tables_cache"):
            self._shard_tables_cache: Dict[str, Tuple[tuple, frozenset]] = {}
        if not hasattr(self, "_shard_locks_guard"):
            self._shard_locks_guard = threading.Lock()
            self._shard_locks: Dict[str, _ShardRWLock] = {}
        if not hasattr(self, "_polled_gen_lock"):
            self._polled_gen_lock = threading.Lock()
        if not hasattr(self, "_closed"):
            self._closed = False
        if not hasattr(self, "_tls"):
            self._tls = threading.local()

    def _shard_rwlock(self, rel: str) -> _ShardRWLock:
        self._ensure_ephemeral_state()
        with self._shard_locks_guard:
            lock = self._shard_locks.get(rel)
            if not isinstance(lock, _ShardRWLock):
                lock = _ShardRWLock()
                self._shard_locks[rel] = lock
            return lock

    def _stable_key_file(self):
        return None

    def _save_keys(self) -> None:
        return

    def _invalidate_cache(self, rel: Optional[str] = None) -> None:
        self._ensure_ephemeral_state()
        if rel:
            rw = self._shard_rwlock(rel)
            rw.acquire_write()
            try:
                self._page_tags.pop(rel, None)
                self._dirty_wal_pages.pop(rel, None)
                self._stamp_cache.pop(rel, None)
                self._shard_tables_cache.pop(rel, None)
                with self._polled_gen_lock:
                    for key in [k for k in self._polled_shard_gen if k[0] == rel]:
                        self._polled_shard_gen.pop(key, None)
                dst = os.path.join(self.workdir, rel.replace(os.sep, "__"))
                for target in (dst, dst + ".stamp", dst + "-wal", dst + "-shm"):
                    try:
                        os.remove(target)
                    except OSError:
                        pass
            finally:
                rw.release_write()
            return
        # Acquire all known shard write locks in deterministic sorted order before wiping workdir cache.
        with self._shard_locks_guard:
            ordered_locks = [
                self._shard_locks[k]
                for k in sorted(self._shard_locks)
                if isinstance(self._shard_locks[k], _ShardRWLock)
            ]
        for rw in ordered_locks:
            rw.acquire_write()
        try:
            self._page_tags.clear()
            self._dirty_wal_pages.clear()
            with self._polled_gen_lock:
                self._polled_shard_gen.clear()
            self._stamp_cache.clear()
            self._shard_tables_cache.clear()
            super()._invalidate_cache()
        finally:
            for rw in reversed(ordered_locks):
                rw.release_write()

    def _required_key_rels(self) -> List[str]:
        """Return DBs actually needed by this app so key scanning can stop early."""
        required: List[str] = []
        for rel, path, _ in self._db_files:
            base = os.path.basename(path).casefold()
            if base in {"contact.db", "session.db"} or _MSG_DB_RE.match(rel.replace(os.sep, "/")):
                required.append(rel)
        return required

    def _load_or_extract_keys(self, master_key=None) -> None:
        self._ensure_ephemeral_state()
        self._keys = {}
        self.master_key = None
        self.cfg_dword = None
        if master_key:
            self._keys.update(self.derive_keys_from_master(master_key))
            self.master_key = master_key
        else:
            try:
                cfg_info = self.extract_master_key()
            except Exception as exc:
                LOGGER.debug("读取微信 cfg 主密钥失败，将使用内存扫描主路径：%s", exc)
                cfg_info = None
            if cfg_info:
                master, cfg_dword, current_wxid = cfg_info
                if current_wxid and current_wxid != self.wxid:
                    raise RuntimeError(
                        f"当前微信进程登录的是 {current_wxid}，请选择对应的账号目录"
                    )
                self.cfg_dword = cfg_dword
            # 微信 4.1.13+ 的 cfg 密钥字段已不能可靠派生数据库密钥；
            # Config.Cipher 扫描结果经过每个数据库页 1 的 HMAC 校验，作为主路径。
            required_rels = self._required_key_rels()
            try:
                extracted = self.extract_keys(required_rels=required_rels or None)
            except TypeError:
                extracted = self.extract_keys()
            self._keys.update(extracted)
            if not self._keys and cfg_info:
                derived = self.derive_keys_from_master(master)
                if derived:
                    self.master_key = master
                    self._keys.update(derived)
        self.unkeyed = [
            rel for rel, _, _ in self._db_files
            if rel not in self._keys or not self._key_works(rel)
        ]

    def _source_generation(self, rel: str) -> tuple:
        """Read lightweight (src_mtime_ns, src_size, wal_mtime_ns, wal_size, wal_salt, src_mtime, wal_mtime)."""
        src = self._db_path(rel)
        src_stat = os.stat(src)
        wal = src + "-wal"
        try:
            with open(wal, "rb") as handle:
                wal_stat = os.fstat(handle.fileno())
                salt = handle.read(24)[16:24]
        except OSError:
            return (
                src_stat.st_mtime_ns, src_stat.st_size,
                0, 0, b"", src_stat.st_mtime, 0.0,
            )
        return (
            src_stat.st_mtime_ns, src_stat.st_size,
            wal_stat.st_mtime_ns, wal_stat.st_size, salt,
            src_stat.st_mtime, wal_stat.st_mtime,
        )

    def _shard_last_mtime(self, rel: str) -> float:
        """Return max(main_mtime, wal_mtime) for lightweight shard ordering/pruning."""
        try:
            gen = self._source_generation(rel)
            return max(float(gen[5]), float(gen[6]))
        except OSError:
            return 0.0

    def _message_dbs(self) -> List[str]:
        tls = getattr(self, "_tls", None)
        scoped = getattr(tls, "scoped_message_dbs", None) if tls is not None else None
        if scoped is not None:
            return list(scoped)
        legacy_scoped = getattr(self, "_scoped_message_dbs", None)
        if legacy_scoped is not None:
            return list(legacy_scoped)
        return super()._message_dbs()

    def _snapshot_wal_consistent(
        self,
        rel: str,
        snap_wal: str,
        expected_main: tuple,
        *,
        expected_salt: Optional[bytes] = None,
    ) -> Optional[tuple]:
        """Copy the tiny -wal file only while main file and WAL salt remain stable.

        Note: WeChat 4.x (WCDB) pre-allocates persistent -wal files to 4 MiB
        (4,194,304 bytes = 32 + 1018*4120 + 112 trailing padding bytes), so we
        MUST NOT require ``(wal_size - 32) % 4120 == 0``; ``_merge_wal`` reads
        exact whole frames up to the first salt mismatch.
        """
        wal_path = self._wal_path(rel)
        if not wal_path:
            return None
        for attempt in range(3):
            try:
                before = self._source_generation(rel)
                if before[:2] != expected_main or before[3] < self.WAL_HEADER_SZ:
                    return None
                if expected_salt is not None and before[4] != expected_salt:
                    return None
                shutil.copyfile(wal_path, snap_wal)
                after = self._source_generation(rel)
                if after[:2] != expected_main or after[4] != before[4]:
                    time.sleep(0.03)
                    continue
                if attempt < 2:
                    if after[2] == before[2] and after[3] == before[3]:
                        return before
                elif after[3] >= before[3]:
                    return before
            except OSError:
                pass
            time.sleep(0.03)
        return None

    def _open(self, rel: str) -> sqlite3.Connection:
        """Open a validated read-only decrypted view without redundant multi-GB copies.

        1. Unchanged source + WAL -> instant cached open (<1 ms).
        2. Same main file + same WAL generation -> copy only the tiny -wal (~4 MiB)
           and incrementally merge newly committed frames (~5 ms).
        3. Checkpointed/changed main file -> delta-sync only pages whose 16-byte
           encrypted HMAC changed (or were dirtied by prior WAL merges), avoiding
           multi-GB re-decryption on every WeChat checkpoint.
        4. First open -> single streaming decrypt pass (no extra multi-GB snapshot
           copy) followed by small WAL snapshot merge.
        """
        self._ensure_ephemeral_state()
        if self._closed:
            raise RuntimeError("数据库连接已关闭")
        if rel not in self._keys:
            return super()._open(rel)

        src = self._db_path(rel)
        dst = os.path.join(self.workdir, rel.replace(os.sep, "__"))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        stamp_path = Path(dst + ".stamp")
        key = self._keys[rel]
        rw = self._shard_rwlock(rel)

        def open_ro_holding_read(gen_key: Optional[tuple] = None) -> sqlite3.Connection:
            try:
                conn = sqlite3.connect(
                    _sqlite_ro_uri(dst), uri=True, factory=_TrackedShardConnection,
                )
                conn.row_factory = sqlite3.Row
                conn.text_factory = _sqlite_text_factory
                try:
                    conn.execute("PRAGMA query_only = ON")
                    conn.execute("PRAGMA temp_store = MEMORY")
                    conn.execute("PRAGMA cache_size = -16384")
                except sqlite3.Error:
                    pass
                if (
                    gen_key is not None
                    and _MSG_DB_RE.match(rel.replace(os.sep, "/"))
                    and (self._shard_tables_cache.get(rel) or (None,))[0] != gen_key
                ):
                    self._record_shard_tables(rel, conn, gen_key)
                conn.attach_shard_rwlock(rw)
                return conn
            except Exception:
                rw.release_read()
                raise

        def write_stamp(gen: tuple, applied: int) -> None:
            stamp_info = _StampInfo(
                version=STAMP_VERSION,
                src_mtime=gen[5],
                src_size=gen[1],
                wal_mtime=gen[6],
                wal_size=gen[3],
                applied=applied,
                wal_salt=gen[4].hex(),
            )
            stamp_path.write_text(stamp_info.serialize(), encoding="ascii")
            self._stamp_cache[rel] = (gen[:5], applied)
            self._shard_tables_cache.pop(rel, None)

        # Fast-path: shared read lock when in-memory nanosecond generation matches cached decrypted copy!
        rw.acquire_read()
        fast_handed_off = False
        try:
            if self._closed:
                raise RuntimeError("数据库连接已关闭")
            cached_entry = self._stamp_cache.get(rel)
            current_fast = None
            if cached_entry is not None and os.path.exists(dst):
                try:
                    current_fast = self._source_generation(rel)
                except OSError:
                    current_fast = None
            if current_fast is not None and cached_entry is not None and current_fast[:5] == cached_entry[0]:
                fast_handed_off = True
                return open_ro_holding_read(current_fast[:5])
        finally:
            if not fast_handed_off:
                rw.release_read()

        # Exclusive write lock for decrypt / delta-sync / WAL merge, then atomically downgrade to read lock.
        rw.acquire_write()
        handed_off = False
        try:
            if self._closed:
                raise RuntimeError("数据库连接已关闭")
            current = self._source_generation(rel)
            # 路径 1 & 2：缓存完全一致（瞬时复用）或仅 WAL 同世代增长（毫秒级增量合并）。
            if os.path.exists(dst) and stamp_path.exists():
                try:
                    cached_entry = self._stamp_cache.get(rel)
                    if cached_entry is not None and current[:5] == cached_entry[0]:
                        rw.downgrade_write_to_read()
                        handed_off = True
                        return open_ro_holding_read(current[:5])
                    info = _StampInfo.parse(stamp_path.read_text(encoding="ascii"))
                    current_salt_hex = current[4].hex()
                    if (
                        info
                        and info.version == STAMP_VERSION
                        and info.src_mtime == current[5]
                        and info.src_size == current[1]
                        and (
                            info.wal_salt == current_salt_hex
                            or (info.wal_salt == "" and info.applied == 0)
                        )
                    ):
                        if (
                            info.wal_salt == current_salt_hex
                            and info.wal_mtime == current[6]
                            and info.wal_size == current[3]
                            and (cached_entry is None or cached_entry[0] == current[:5])
                        ):
                            self._stamp_cache[rel] = (current[:5], info.applied)
                            rw.downgrade_write_to_read()
                            handed_off = True
                            return open_ro_holding_read(current[:5])
                        if current[3] >= info.wal_size and current[3] > self.WAL_HEADER_SZ:
                            snap_wal = f"{dst}.wal.{os.getpid()}.{threading.get_ident()}.tmp"
                            try:
                                wal_gen = self._snapshot_wal_consistent(
                                    rel, snap_wal, current[:2], expected_salt=current[4],
                                )
                                if wal_gen is not None and wal_gen[4] == current[4]:
                                    dirty = self._dirty_wal_pages.setdefault(rel, set())
                                    start_frame = info.applied if info.wal_salt == wal_gen[4].hex() else 0
                                    applied = self._merge_wal(
                                        dst, snap_wal, key, start_frame, touched_pages=dirty,
                                    )
                                    if applied >= 0 and self._check_merged(dst):
                                        write_stamp(wal_gen, applied)
                                        rw.downgrade_write_to_read()
                                        handed_off = True
                                        return open_ro_holding_read(wal_gen[:5])
                            finally:
                                try:
                                    os.remove(snap_wal)
                                except OSError:
                                    pass
                except (OSError, sqlite3.Error, UnicodeDecodeError) as exc:
                    LOGGER.debug("读取或增量合并缓存失败（%s）：%s", rel, exc)

            # 路径 3 & 4：增量页同步（已有指纹）或单遍流式解密（首次打开），绝不做多 GB 冗余拷贝。
            last_error: Optional[Exception] = None
            snap_wal = f"{dst}.wal.{os.getpid()}.{threading.get_ident()}.tmp"
            for attempt in range(1, 3):
                before = self._source_generation(rel)
                try:
                    used_delta = False
                    if (
                        os.path.exists(dst)
                        and rel in self._page_tags
                        and before[1] >= PAGE_SZ
                    ):
                        try:
                            new_tags, _updated = self._sync_decrypted_file(
                                src, dst, key, self._page_tags[rel],
                                dirty_pages=self._dirty_wal_pages.get(rel),
                            )
                            self._page_tags[rel] = new_tags
                            self._dirty_wal_pages[rel] = set()
                            used_delta = True
                        except OSError as exc:
                            LOGGER.debug("增量页同步回退为全量解密（%s）：%s", rel, exc)
                    if not used_delta:
                        new_tags = bytearray()
                        self._decrypt_file(src, dst, key, page_tags_out=new_tags)
                        self._page_tags[rel] = new_tags
                        self._dirty_wal_pages[rel] = set()

                    mid = self._source_generation(rel)
                    if mid[:2] != before[:2] and attempt == 1:
                        # 微信恰好在解密期间完成一次 checkpoint；下轮立即走增量页同步（仅补少量变更页）。
                        time.sleep(0.15)
                        continue

                    applied = 0
                    wal_merged_ok = True
                    final_gen = mid
                    if mid[3] > self.WAL_HEADER_SZ:
                        wal_gen = self._snapshot_wal_consistent(rel, snap_wal, mid[:2])
                        if wal_gen is not None:
                            try:
                                dirty = self._dirty_wal_pages.setdefault(rel, set())
                                applied = self._merge_wal(
                                    dst, snap_wal, key, 0, touched_pages=dirty,
                                )
                                final_gen = wal_gen
                            finally:
                                try:
                                    os.remove(snap_wal)
                                except OSError:
                                    pass
                        else:
                            wal_merged_ok = False

                    if wal_merged_ok and self._check_merged(dst):
                        write_stamp(final_gen, applied)
                        rw.downgrade_write_to_read()
                        handed_off = True
                        return open_ro_holding_read(final_gen[:5])

                    if attempt == 1:
                        if not wal_merged_ok:
                            time.sleep(0.15)
                            continue
                        # WAL 合并后校验失败时，下轮增量同步会还原 WAL 脏页；若未合并仍失败则清指纹全量重试。
                        if not self._dirty_wal_pages.get(rel):
                            self._page_tags.pop(rel, None)
                        time.sleep(0.15)
                        continue

                    # 第 2 轮仍遇并发 checkpoint 或 WAL 异常：回退到已校验的纯主文件只读快照。
                    if self._dirty_wal_pages.get(rel) and rel in self._page_tags:
                        try:
                            restored_tags, _ = self._sync_decrypted_file(
                                src, dst, key, self._page_tags[rel],
                                dirty_pages=self._dirty_wal_pages.get(rel),
                            )
                            self._page_tags[rel] = restored_tags
                            self._dirty_wal_pages[rel] = set()
                        except OSError:
                            fb_tags = bytearray()
                            self._decrypt_file(src, dst, key, page_tags_out=fb_tags)
                            self._page_tags[rel] = fb_tags
                    elif not self._check_merged(dst):
                        fb_tags = bytearray()
                        self._decrypt_file(src, dst, key, page_tags_out=fb_tags)
                        self._page_tags[rel] = fb_tags
                    if self._check_merged(dst):
                        LOGGER.warning("数据库 %s 的 WAL 快照并发竞争，已回退至主文件只读快照", rel)
                        fb_gen = self._source_generation(rel)
                        # Stamp WAL-empty generation so the very next _open() retries incremental WAL merge
                        # instead of caching a WAL-less snapshot as current for the live WAL.
                        wal_empty_gen = (fb_gen[0], fb_gen[1], 0, 0, b"", fb_gen[5], 0.0)
                        write_stamp(wal_empty_gen, 0)
                        rw.downgrade_write_to_read()
                        handed_off = True
                        return open_ro_holding_read(wal_empty_gen[:5])
                    last_error = RuntimeError(f"数据库校验失败: {rel}")
                except OSError as exc:
                    last_error = exc
                    LOGGER.debug("第 %s 次打开数据库失败（%s）：%s", attempt, rel, exc)
                    time.sleep(0.15)
                finally:
                    try:
                        os.remove(snap_wal)
                    except OSError:
                        pass
            raise last_error or RuntimeError(f"无法打开数据库: {rel}")
        finally:
            if not handed_off:
                rw.release_write()

    def get_latest_messages_fast(self, user: str, limit: int = 50) -> List[dict]:
        """Read latest messages newest-shard-first, skipping older untouched shards.

        On accounts with 1GB+ historical shards (e.g. message_0.db unchanged for
        hours/days while message_1.db receives live traffic), initializing live
        monitoring no longer needs to decrypt historical shards at startup.
        """
        self._ensure_ephemeral_state()
        rels = self._message_dbs()
        if not rels:
            return []
        # Stat each shard ONCE for ordering, mtime pruning, and watermark seeding (cuts startup I/O by 67%).
        shard_meta: List[Tuple[str, float, tuple]] = []
        for rel in rels:
            try:
                g = self._source_generation(rel)
                shard_meta.append((rel, max(float(g[5]), float(g[6])), g[:5]))
            except OSError:
                shard_meta.append((rel, 0.0, ()))
        shard_meta.sort(key=lambda item: item[1], reverse=True)
        rows = []
        best_create_time = 0
        shard_gens: Dict[str, tuple] = {}
        for rel, shard_mtime, pre_gen in shard_meta:
            if rows and best_create_time > 0 and shard_mtime > 0 and (shard_mtime + 300.0) < best_create_time:
                if pre_gen:
                    shard_gens[rel] = pre_gen
                continue
            for attempt in (0, 1):
                conn = None
                try:
                    conn = self._open(rel)
                    found = self._find_msg_tables(user, [conn])
                    if found:
                        shard_rows = self._shard_rows(
                            found, "", order_ext=self._MSG_ORDER_DESC, per_shard_limit=limit,
                            include_media_cols=False,
                        )
                        rows.extend(shard_rows)
                        for r in shard_rows:
                            ct = int(r["create_time"] or 0)
                            if ct > best_create_time:
                                best_create_time = ct
                    cached_stamp = self._stamp_cache.get(rel)
                    if cached_stamp is not None and (not pre_gen or cached_stamp[0] == pre_gen):
                        shard_gens[rel] = cached_stamp[0]
                    elif pre_gen and cached_stamp is None:
                        shard_gens[rel] = pre_gen
                    break
                except sqlite3.DatabaseError as exc:
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass
                        conn = None
                    if attempt or "malformed" not in str(exc).lower():
                        raise
                    self._invalidate_cache(rel)
                finally:
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass
        if not rows:
            return []
        rows.sort(key=lambda r: r["sort_seq"], reverse=True)
        max_seq = int(rows[0]["sort_seq"] or 0)
        if shard_gens and max_seq > 0:
            # Seed watermark at max(0, max_seq - 1) so read_new_many()'s overlap query
            # (watermark - 1) immediately skips untouched historical shards on the very first poll.
            seed_seq = max(0, max_seq - 1)
            with self._polled_gen_lock:
                for rel, g_key in shard_gens.items():
                    self._polled_shard_gen[(rel, user)] = (g_key, seed_seq)
        return self._msg_rows_to_dicts(rows[:limit], user)

    def get_new_messages_batch(self, cursors: Dict[str, int]) -> Dict[str, List[dict]]:
        """Poll only message shards whose main file or WAL actually changed since last poll."""
        self._ensure_ephemeral_state()
        clean = {
            str(user): max(0, int(since_seq))
            for user, since_seq in dict(cursors or {}).items()
            if user
        }
        if not clean:
            return {}
        rels = self._message_dbs()
        changed_by_rel: List[Tuple[str, tuple, List[str]]] = []
        with self._polled_gen_lock:
            polled_snapshot = dict(self._polled_shard_gen)
        for rel in rels:
            try:
                gen_key = self._source_generation(rel)[:5]
            except OSError:
                gen_key = ()
            users_needed = []
            for user in clean:
                if not gen_key:
                    users_needed.append(user)
                    continue
                prev_mark = polled_snapshot.get((rel, user))
                if (
                    isinstance(prev_mark, tuple)
                    and len(prev_mark) == 2
                    and isinstance(prev_mark[0], tuple)
                    and isinstance(prev_mark[1], int)
                    and prev_mark[0] == gen_key
                    and prev_mark[1] <= clean[user]
                ):
                    continue
                users_needed.append(user)
            if users_needed:
                changed_by_rel.append((rel, gen_key, users_needed))
        if not changed_by_rel:
            return {user: [] for user in clean}

        if len(changed_by_rel) >= 2:
            self._prewarm_shards_parallel([rel for rel, _, _ in changed_by_rel])

        rows_by_user: Dict[str, list] = {user: [] for user in clean}
        completed_marks: List[Tuple[str, str, tuple]] = []
        for rel, gen_key, users_needed in changed_by_rel:
            for attempt in (0, 1):
                conn = None
                try:
                    conn = self._open(rel)
                    tables_by_user = self._find_msg_tables_batch(users_needed, [conn])
                    for user in users_needed:
                        tables = tables_by_user.get(user, [])
                        if not tables:
                            continue
                        rows_by_user[user].extend(
                            self._shard_rows(
                                tables, "WHERE sort_seq > ?", (clean[user],),
                                order_ext=self._MSG_ORDER_ASC, strict=True,
                                include_media_cols=False,
                            )
                        )
                    cached_stamp = self._stamp_cache.get(rel)
                    # Record the exact generation confirmed by _open() (never post-query live stat).
                    if cached_stamp is not None and (not gen_key or cached_stamp[0] == gen_key):
                        opened_gen = cached_stamp[0]
                        for user in users_needed:
                            completed_marks.append((rel, user, opened_gen))
                    elif cached_stamp is None and gen_key:
                        for user in users_needed:
                            completed_marks.append((rel, user, gen_key))
                    break
                except sqlite3.DatabaseError as exc:
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass
                        conn = None
                    if attempt or "malformed" not in str(exc).lower():
                        raise
                    self._invalidate_cache(rel)
                finally:
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass

        result: Dict[str, List[dict]] = {}
        for user in clean:
            rows = rows_by_user[user]
            rows.sort(key=lambda row: (row["sort_seq"], row["local_id"]))
            result[user] = self._msg_rows_to_dicts(rows, user)
        if completed_marks:
            with self._polled_gen_lock:
                for rel, user, opened_gen in completed_marks:
                    self._polled_shard_gen[(rel, user)] = (opened_gen, clean[user])
        return result

    def _prewarm_shards_parallel(
        self, rels: List[str], *, precomputed_gens: Optional[Dict[str, tuple]] = None,
    ) -> None:
        """Decrypt or delta-sync multiple uncached/stale WeChat message shards in parallel across CPU cores."""
        self._ensure_ephemeral_state()
        if len(rels) < 2 or not getattr(self, "_keys", None):
            return
        to_warm: List[str] = []
        for rel in rels:
            if rel not in self._keys:
                continue
            dst = os.path.join(self.workdir, rel.replace(os.sep, "__"))
            if not os.path.exists(dst):
                to_warm.append(rel)
                continue
            try:
                cur = (
                    precomputed_gens[rel]
                    if precomputed_gens is not None and rel in precomputed_gens
                    else self._source_generation(rel)
                )
            except OSError:
                to_warm.append(rel)
                continue
            # Fast-path: check in-memory nanosecond _stamp_cache before touching disk .stamp.
            cached_stamp = self._stamp_cache.get(rel)
            if cached_stamp is not None:
                if cur[:5] != cached_stamp[0]:
                    to_warm.append(rel)
                continue
            stamp_file = dst + ".stamp"
            if not os.path.exists(stamp_file):
                to_warm.append(rel)
                continue
            # Cold fallback: parse disk .stamp including wal_salt check.
            try:
                info = _StampInfo.parse(Path(stamp_file).read_text(encoding="ascii"))
                if (
                    info is None
                    or info.version != STAMP_VERSION
                    or info.src_mtime != cur[5]
                    or info.src_size != cur[1]
                    or info.wal_mtime != cur[6]
                    or info.wal_size != cur[3]
                    or info.wal_salt != cur[4].hex()
                ):
                    to_warm.append(rel)
            except (OSError, UnicodeDecodeError):
                to_warm.append(rel)
        if len(to_warm) < 2:
            return
        max_workers = min(4, len(to_warm))
        per_shard_workers = max(1, (os.cpu_count() or 4) // max_workers)

        def _warm_one(rel_path: str) -> None:
            conn = None
            self._tls.decrypt_workers = per_shard_workers
            try:
                conn = self._open(rel_path)
            except Exception as exc:
                LOGGER.debug("并行预解密分片 %s 遇错（将由主流程处理）：%s", rel_path, exc)
            finally:
                self._tls.decrypt_workers = None
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass

        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="wx-decrypt") as pool:
            futs = [pool.submit(_warm_one, rel) for rel in to_warm]
            for fut in futs:
                fut.result()

    def _shard_has_msg_table(
        self, rel: str, target_table: str, *, cur_gen: Optional[tuple] = None,
    ) -> Optional[bool]:
        """Return cached True/False if shard's current generation table index is known, else None."""
        self._ensure_ephemeral_state()
        entry = self._shard_tables_cache.get(rel)
        if entry is None:
            return None
        if cur_gen is None:
            try:
                cur_gen = self._source_generation(rel)[:5]
            except OSError:
                return None
        if entry[0] != cur_gen:
            return None
        return target_table in entry[1]

    def _record_shard_tables(self, rel: str, conn: sqlite3.Connection, gen_key: tuple) -> None:
        self._ensure_ephemeral_state()
        try:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'"
            ).fetchall()
            self._shard_tables_cache[rel] = (gen_key, frozenset(str(r[0]) for r in rows))
        except sqlite3.Error:
            pass

    def get_messages_in_range(
        self, user: str, start_ts: int, end_ts: int,
        text_only: bool = False, max_rows: int = 250_001,
    ) -> List[dict]:
        """Range query skipping untouched historical shards & shards known not to hold Msg_<md5>."""
        start_ts, end_ts = int(start_ts), int(end_ts)
        if end_ts < start_ts:
            raise ValueError("end_ts must be greater than or equal to start_ts")
        if start_ts <= 0 or not hasattr(self, "_db_files"):
            return super().get_messages_in_range(
                user, start_ts, end_ts, text_only=text_only, max_rows=max_rows,
            )
        all_rels = self._message_dbs()
        # Stat each shard ONCE per range query (reused for mtime filter, table routing & parallel prewarm).
        gens: Dict[str, tuple] = {}
        mtime_rels: List[str] = []
        for rel in all_rels:
            try:
                g = self._source_generation(rel)
                gens[rel] = g
                mtime = max(float(g[5]), float(g[6]))
            except OSError:
                mtime = 0.0
            if mtime <= 0 or mtime >= (start_ts - 86400):
                mtime_rels.append(rel)
        candidate_rels = mtime_rels if mtime_rels else all_rels
        target_table = "Msg_" + _md5_hex(str(user).encode("utf-8"))
        eligible_rels = [
            rel for rel in candidate_rels
            if self._shard_has_msg_table(
                rel, target_table, cur_gen=(gens[rel][:5] if rel in gens else None),
            ) is not False
        ]
        if not eligible_rels:
            return []
        self._prewarm_shards_parallel(eligible_rels, precomputed_gens=gens)
        if len(eligible_rels) == len(all_rels):
            return super().get_messages_in_range(
                user, start_ts, end_ts, text_only=text_only, max_rows=max_rows,
            )
        self._ensure_ephemeral_state()
        self._tls.scoped_message_dbs = eligible_rels
        try:
            return super().get_messages_in_range(
                user, start_ts, end_ts, text_only=text_only, max_rows=max_rows,
            )
        finally:
            self._tls.scoped_message_dbs = None


class WeChat4Reader:
    """Owns one selected account and deletes decrypted working copies on close."""

    def __init__(self):
        self.db: Optional[EphemeralWeChatDB] = None
        self.account = ""
        self._self_username = ""
        self._self_nickname = ""
        self._self_info_loaded = False
        self._temp: Optional[tempfile.TemporaryDirectory] = None
        self._member_cache: Dict[str, Dict[str, str]] = {}
        self._member_cache_time: Dict[str, float] = {}
        self._private_chat_ids: Set[str] = set()
        self._live_seen: Dict[str, Tuple[int, Set[tuple]]] = {}
        self._lock = threading.RLock()

    @staticmethod
    def clear_process_cache() -> None:
        global _PROCESS_CACHE_VALUE, _PROCESS_CACHE_TS
        with _PROCESS_CACHE_LOCK:
            _PROCESS_CACHE_VALUE = None
            _PROCESS_CACHE_TS = 0.0

    @staticmethod
    def is_wechat_running(*, force_refresh: bool = False) -> bool:
        """Check whether WeChat is running, using a short TTL cache to avoid repeated process scans."""
        global _PROCESS_CACHE_VALUE, _PROCESS_CACHE_TS
        now = time.monotonic()
        with _PROCESS_CACHE_LOCK:
            if (
                not force_refresh
                and _PROCESS_CACHE_VALUE is not None
                and (now - _PROCESS_CACHE_TS) < PROCESS_CHECK_TTL_SECONDS
            ):
                return _PROCESS_CACHE_VALUE

        try:
            import psutil
            running = any(
                (proc.info.get("name") or "").lower() in {"weixin.exe", "wechat.exe"}
                for proc in psutil.process_iter(["name"])
            )
        except Exception as exc:
            LOGGER.debug("检测微信进程失败：%s", exc)
            running = False

        with _PROCESS_CACHE_LOCK:
            _PROCESS_CACHE_VALUE = running
            _PROCESS_CACHE_TS = time.monotonic()
        return running

    @staticmethod
    def accounts() -> List[dict]:
        result = []
        for item in list_accounts(db_dir=detect_db_dir()):
            result.append({
                "account": item.get("account", ""),
                "wxid": item.get("wxid", ""),
                "last_activity": item.get("last_activity", 0),
            })
        return result

    def connect(self, account: str) -> dict:
        if not account:
            raise ValueError("请选择微信账号")
        with self._lock:
            self.close()
            self._temp = tempfile.TemporaryDirectory(prefix="wechat-ai-summary-")
            workdir = str(Path(self._temp.name) / "decrypted")
            keys_file = str(Path(self._temp.name) / "disabled-keys.json")
            try:
                self.db = EphemeralWeChatDB(
                    db_dir=detect_db_dir(),
                    account=account,
                    workdir=workdir,
                    keys_file=keys_file,
                )
                self.account = account
                message_databases = self.db._message_dbs()
                if not message_databases:
                    raise RuntimeError(
                        "当前账号目录中没有找到微信 4.x 消息数据库，请确认选择了"
                        "正在登录的账号，或在微信中打开一次任意聊天后重试"
                    )
                unavailable_messages = [
                    rel for rel in message_databases
                    if rel not in self.db._keys or not self.db._key_works(rel)
                ]
                if unavailable_messages:
                    raise RuntimeError(
                        "有 %d 个消息分片无法解密（%s）。请保持当前账号登录；"
                        "若微信以管理员身份运行，本程序也需使用管理员权限"
                        % (
                            len(unavailable_messages),
                            "、".join(Path(rel).name for rel in unavailable_messages[:3]),
                        )
                    )
                info = self.db.get_self_info()
                self._self_username = str(info.get("username") or self.db.wxid)
                self._self_nickname = self._clean_name(info.get("nick_name"))
                self._self_info_loaded = True
                if not self.db._keys:
                    raise RuntimeError("未能从微信进程取得数据库解密信息，请确认微信已登录并允许读取进程")
                return {
                    "account": account,
                    "wxid": self._self_username,
                    "nickname": self._self_nickname or self.db.wxid,
                    "unavailable_databases": len(self.db.unkeyed),
                }
            except Exception:
                self.close()
                raise

    def close(self) -> None:
        with self._lock:
            if self.db is not None:
                # Mark DB closed first so in-flight readers fail cleanly without spawning tasklist.exe.
                locks_guard = getattr(self.db, "_shard_locks_guard", None)
                shard_locks = getattr(self.db, "_shard_locks", None)
                ordered_locks = []
                if locks_guard is not None and isinstance(shard_locks, dict):
                    with locks_guard:
                        self.db._closed = True
                        ordered_locks = [
                            shard_locks[k]
                            for k in sorted(shard_locks)
                            if isinstance(shard_locks[k], _ShardRWLock)
                        ]
                else:
                    self.db._closed = True
                for rw in ordered_locks:
                    rw.acquire_write()
                try:
                    self.db._keys.clear()
                    self.db.master_key = None
                    polled_lock = getattr(self.db, "_polled_gen_lock", None)
                    sender_cache_lock = getattr(self.db, "_group_sender_cache_lock", None)
                    for attr in ("_page_tags", "_dirty_wal_pages", "_polled_shard_gen", "_stamp_cache", "_shard_tables_cache", "_group_sender_id_cache"):
                        mapping = getattr(self.db, attr, None)
                        if isinstance(mapping, dict):
                            if attr == "_polled_shard_gen" and polled_lock is not None:
                                with polled_lock:
                                    mapping.clear()
                            elif attr == "_group_sender_id_cache" and sender_cache_lock is not None:
                                with sender_cache_lock:
                                    mapping.clear()
                            else:
                                mapping.clear()
                    self.db = None
                finally:
                    for rw in reversed(ordered_locks):
                        rw.release_write()
            self.account = ""
            self._self_username = ""
            self._self_nickname = ""
            self._self_info_loaded = False
            self._member_cache.clear()
            self._member_cache_time.clear()
            self._private_chat_ids.clear()
            self._live_seen.clear()
            gc.collect()
            if self._temp is not None:
                temp_obj = self._temp
                self._temp = None
                try:
                    temp_obj.cleanup()
                except OSError:
                    gc.collect()
                    time.sleep(0.05)
                    try:
                        temp_obj.cleanup()
                    except OSError as exc:
                        LOGGER.debug("清理临时解密目录遇文件占用，改用容错清理：%s", exc)
                        shutil.rmtree(temp_obj.name, ignore_errors=True)

    @property
    def connected(self) -> bool:
        return self.db is not None

    def _require_db(self) -> EphemeralWeChatDB:
        if self.db is None:
            raise RuntimeError("尚未连接微信数据库")
        return self.db

    def groups(self, *, include_private: bool = False) -> List[dict]:
        db = self._require_db()
        try:
            raw_groups = db.get_groups(include_members=False)
        except TypeError:
            raw_groups = db.get_groups()
        groups = []
        for item in raw_groups:
            groups.append({
                "id": item.get("username", ""),
                "name": item.get("name", ""),
                "member_count": item.get("member_count", 0),
                "is_private": False,
            })
        groups.sort(key=lambda item: item["name"].casefold())
        if include_private:
            groups.extend(self.private_chats(limit=80))
        return groups

    def private_chats(self, limit: int = 80) -> List[dict]:
        """Return recent 1-on-1 private chat sessions from session.db + contact.db nicknames."""
        db = self._require_db()
        get_sessions = getattr(db, "get_sessions", None)
        if not callable(get_sessions):
            return []
        try:
            sessions = get_sessions(limit=max(10, min(int(limit or 80) * 2, 300)))
        except Exception as exc:
            LOGGER.debug("读取最近私聊会话失败（已忽略）：%s", exc)
            return []
        usernames: List[str] = []
        for item in sessions:
            uname = str(item.get("username") or "").strip()
            low = uname.casefold()
            if (
                not uname
                or low.endswith("@chatroom")
                or low.startswith(("gh_", "fake_", "chatroom_"))
                or low in _IGNORED_SYSTEM_SESSIONS
            ):
                continue
            usernames.append(uname)
            if len(usernames) >= limit:
                break
        if not usernames:
            return []
        get_nicks = getattr(db, "get_nicknames", None)
        nicks = get_nicks(usernames) if callable(get_nicks) else {}
        chats: List[dict] = []
        private_ids: Set[str] = set()
        for uname in dict.fromkeys(usernames):
            display = self._clean_name(nicks.get(uname)) or uname
            private_ids.add(uname)
            chats.append({
                "id": uname,
                "name": display,
                "member_count": 2,
                "is_private": True,
            })
        with self._lock:
            self._private_chat_ids = private_ids
        return chats

    @staticmethod
    def _clean_name(value) -> str:
        return " ".join(str(value or "").replace("\x00", "").split()).strip()

    def _members(self, group_id: str, force: bool = False) -> Dict[str, str]:
        with self._lock:
            refreshed_at = self._member_cache_time.get(group_id, 0.0)
            cached = self._member_cache.get(group_id)
            if (
                not force
                and cached is not None
                and time.monotonic() - refreshed_at < 60.0
            ):
                return dict(cached)
            db = self._require_db()
        # Query contact.db outside self._lock so concurrent readers on other groups never stall.
        members: Dict[str, str] = {}
        for item in db.get_group_members(group_id):
            username = str(item.get("username") or "").strip()
            if not username:
                continue
            display_name = self._clean_name(item.get("display_name"))
            nickname = self._clean_name(item.get("nick_name"))
            members[username] = display_name or nickname or username
        with self._lock:
            if self.db is db:
                self._member_cache[group_id] = members
                self._member_cache_time[group_id] = time.monotonic()
            return dict(members)

    def _is_private_chat_id(self, group_id: str) -> bool:
        gid = str(group_id or "").strip()
        if not gid:
            return False
        if gid in getattr(self, "_private_chat_ids", ()):
            return True
        return gid.startswith("wxid_") and not gid.endswith("@chatroom")

    def _members_for_rows(self, group_id: str, rows: List[dict]) -> Dict[str, str]:
        """Refresh once for unknown senders, then bulk-resolve WeChat nicknames."""
        if not rows:
            return {}
        # 1-on-1 private chats have no chat_room membership rows; skip 2x wasted contact.db opens.
        if self._is_private_chat_id(group_id):
            return {}
        members = self._members(group_id)
        unknown = {
            str(row.get("sender_username") or "").strip()
            for row in rows
            if row.get("sender_username")
            and str(row.get("sender_username") or "").strip() not in members
        }
        if unknown:
            with self._lock:
                age = time.monotonic() - self._member_cache_time.get(group_id, 0.0)
            # Skip redundant 2nd contact.db open if _members() already returned populated members <1s ago.
            if not members or age >= 1.0:
                members = self._members(group_id, force=True)
                unknown = {username for username in unknown if username not in members}
        if unknown:
            db = self._require_db()
            fallback = db.get_nicknames(unknown)
            with self._lock:
                cached = self._member_cache.setdefault(group_id, dict(members)) if self.db is db else None
                for username in unknown:
                    resolved = self._clean_name(fallback.get(username)) or username
                    if cached is not None:
                        cached[username] = resolved
                    members[username] = resolved
        return members

    def _self_identity(self, db: EphemeralWeChatDB) -> Tuple[str, str]:
        """Cache self username and nickname once per connection to avoid per-message contact.db opens."""
        if not self._self_info_loaded:
            info = db.get_self_info() if hasattr(db, "get_self_info") else {}
            if not isinstance(info, dict):
                info = {}
            self._self_username = str(info.get("username") or getattr(db, "wxid", "") or "")
            self._self_nickname = self._clean_name(info.get("nick_name"))
            self._self_info_loaded = True
        return self._self_username or getattr(db, "wxid", ""), self._self_nickname

    def self_display_names(self, group_id: str = "") -> List[str]:
        """Return deduplicated display names (group nickname + account nickname) for @me detection."""
        names: List[str] = []
        if self.db is None:
            return names
        try:
            self_id, self_nick = self._self_identity(self.db)
            if group_id and self_id and not self._is_private_chat_id(group_id):
                members = self._members(group_id)
                group_nick = str(members.get(self_id) or "").strip()
                if group_nick and group_nick != self_id:
                    names.append(group_nick)
            if self_nick:
                names.append(self_nick)
        except Exception:
            pass
        return list(dict.fromkeys(n for n in names if n))

    def _convert(
        self,
        group_id: str,
        group_name: str,
        row: dict,
        members: Optional[Dict[str, str]] = None,
        *,
        db: Optional[EphemeralWeChatDB] = None,
        is_private: Optional[bool] = None,
        self_identity: Optional[Tuple[str, str]] = None,
    ) -> ChatMessage:
        if db is None:
            db = self._require_db()
        if members is None:
            members = self._members(group_id)
        is_self_flag = row.get("is_self")
        if is_self_flag is True or (
            is_self_flag is None
            and not row.get("sender_username")
            and row.get("sender_id") in (2, "2", 3, "3")
        ):
            sender_id, self_nickname = self_identity if self_identity is not None else self._self_identity(db)
            sender = members.get(sender_id) or self_nickname or "我"
        elif (is_private if is_private is not None else self._is_private_chat_id(group_id)):
            # 1-on-1 private chat incoming message belongs to the peer contact.
            sender_id = str(row.get("sender_username") or group_id or "")
            sender = group_name or self._clean_name(db.get_nickname(sender_id)) or sender_id
        else:
            sender_id = row.get("sender_username") or str(row.get("sender_id") or "")
            sender = members.get(sender_id)
            if not sender:
                # 纯数字 sender_id 是 message_resource 的内部 rowid，不是微信号；
                # 映射缺失时避免为每条消息重复打开 contact.db 做无效查询。
                if sender_id and not sender_id.isdigit():
                    resolved = self._clean_name(db.get_nickname(sender_id)) or sender_id
                    members[sender_id] = resolved
                    with self._lock:
                        cached = self._member_cache.get(group_id) if self.db is db else None
                        if cached is not None:
                            cached[sender_id] = resolved
                    sender = resolved
                else:
                    sender = "未知成员"
        if not sender:
            sender = "未知成员"
        elif "\x00" in sender or "  " in sender:
            sender = self._clean_name(sender) or "未知成员"
        raw_type = str(row.get("type") or "other")
        msg_id = _safe_int(row.get("sort_seq"), 0) or _safe_int(row.get("local_id"), 0)
        return ChatMessage(
            id=msg_id,
            timestamp=_safe_timestamp(row.get("create_time")),
            group_name=group_name,
            sender_nickname=sender,
            sender_id=sender_id,
            content=_sanitize_message_content(row.get("content")),
            msg_type=_RICH_TEXT_TYPE_MAP.get(raw_type, raw_type),
        )

    def read_range(
        self,
        group_id: str,
        group_name: str,
        start: datetime,
        end: datetime,
        text_only: bool = True,
        page_size: int = 500,
        max_messages: int = 250_000,
        progress: Optional[Callable[[int, str], None]] = None,
    ) -> List[ChatMessage]:
        if end < start:
            raise ValueError("结束时间不能早于开始时间")
        db = self._require_db()
        start_ts, end_ts = int(start.timestamp()), int(end.timestamp())
        if progress:
            progress(5, "正在打开并校验微信消息数据库")
        rows = None
        for attempt in range(3):
            try:
                rows = db.get_messages_in_range(
                    group_id, start_ts, end_ts,
                    text_only=text_only, max_rows=max_messages + 1,
                )
                break
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                if ("locked" in msg or "busy" in msg) and attempt < 2:
                    time.sleep(0.2 * (attempt + 1))
                    continue
                if "locked" in msg or "busy" in msg:
                    raise RuntimeError("微信数据库正在同步写入（短暂锁库），请稍后重试") from None
                raise
        rows = rows or []
        if len(rows) > max_messages:
            rows.clear()
            raise RuntimeError("所选范围超过 25 万条文字消息，请缩短时间范围")
        if progress:
            progress(70, f"已定位 {len(rows)} 条文字消息，正在解析群成员")
        members = self._members_for_rows(group_id, rows)
        is_private = self._is_private_chat_id(group_id)
        self_ident = self._self_identity(db)
        total = max(len(rows), 1)
        row_count = len(rows)
        convert = self._convert
        messages: List[ChatMessage] = []
        append_msg = messages.append
        if progress:
            for idx in range(row_count):
                row = rows[idx]
                rows[idx] = None  # Release raw dict immediately to cut peak RAM on 100K+ ranges.
                append_msg(convert(
                    group_id, group_name, row, members,
                    db=db, is_private=is_private, self_identity=self_ident,
                ))
                index = idx + 1
                if index == total or index % 1000 == 0:
                    progress(70 + round(index / total * 30), f"正在解析聊天记录 {index}/{row_count}")
        else:
            for idx in range(row_count):
                row = rows[idx]
                rows[idx] = None
                append_msg(convert(
                    group_id, group_name, row, members,
                    db=db, is_private=is_private, self_identity=self_ident,
                ))
        rows.clear()
        return messages

    def latest_sequence(self, group_id: str) -> int:
        db = self._require_db()
        fast_latest = getattr(db, "get_latest_messages_fast", None)
        if callable(fast_latest):
            rows = fast_latest(group_id, limit=50)
        else:
            rows = db.get_messages(group_id, limit=1000)
        latest = max((int(row.get("sort_seq") or 0) for row in rows), default=0)
        keys = {
            self._row_identity(row) for row in rows
            if int(row.get("sort_seq") or 0) == latest
        }
        with self._lock:
            self._live_seen[group_id] = (latest, keys)
        return latest

    @staticmethod
    def _row_identity(row: dict) -> tuple:
        server_id = row.get("server_id")
        if server_id not in (None, "", 0, "0"):
            return ("server", str(server_id))
        return (
            "local", int(row.get("sort_seq") or 0),
            int(row.get("local_id") or 0),
            str(row.get("sender_username") or row.get("sender_id") or ""),
            int(row.get("create_time") or 0), str(row.get("content") or ""),
        )

    def _convert_live_rows(
        self, group_id: str, group_name: str, since_seq: int, rows: List[dict],
    ) -> dict:
        """Deduplicate the overlap boundary and advance a lossless watermark."""
        with self._lock:
            seen_seq, seen_keys = self._live_seen.get(group_id, (-1, set()))
            boundary_seen = set(seen_keys) if seen_seq == since_seq else set()

        unique_rows = []
        batch_seen = set()
        for row in rows:
            seq = int(row.get("sort_seq") or 0)
            identity = self._row_identity(row)
            if identity in batch_seen:
                continue
            batch_seen.add(identity)
            if seq < since_seq:
                continue
            if seq == since_seq and (seen_seq != since_seq or identity in boundary_seen):
                continue
            unique_rows.append(row)

        latest = max(
            [since_seq] + [int(row.get("sort_seq") or 0) for row in rows]
        )
        latest_keys = {
            self._row_identity(row) for row in rows
            if int(row.get("sort_seq") or 0) == latest
        }
        if latest == since_seq:
            latest_keys.update(boundary_seen)
        if len(latest_keys) > 4096:
            latest_keys = set(list(latest_keys)[-4096:])

        members = self._members_for_rows(group_id, unique_rows)
        db = self.db
        if unique_rows:
            db = self._require_db()
            is_private = self._is_private_chat_id(group_id)
            self_ident = self._self_identity(db)
            convert = self._convert
            converted = [
                convert(
                    group_id, group_name, row, members,
                    db=db, is_private=is_private, self_identity=self_ident,
                )
                for row in unique_rows if row.get("type") in _RICH_TEXT_TYPE_MAP
            ]
        else:
            converted = []
        converted.sort(key=lambda item: (item.timestamp, item.id or 0))
        # Advance the in-memory dedupe cursor only after name resolution and
        # conversion succeed and the reader has not been closed/reconnected concurrently.
        with self._lock:
            if db is not None and self.db is db:
                self._live_seen[group_id] = (latest, latest_keys)
        return {"messages": converted, "latest_seq": latest}

    def read_new(self, group_id: str, group_name: str, since_seq: int) -> dict:
        db = self._require_db()
        page_size = 500
        rows = []
        offset = 0
        query_since = max(0, int(since_seq) - 1) if since_seq else 0
        # 同一轮使用固定 since_seq 并排空全部分页后才推进水位。否则当两次轮询
        # 之间累积超过 500 条（尤其边界上 sort_seq 相同）时，后页会永久漏读。
        while True:
            page = db.get_new_messages(
                group_id, since_seq=query_since, limit=page_size, offset=offset,
            )
            rows.extend(page)
            if len(page) < page_size:
                break
            offset += len(page)
        return self._convert_live_rows(group_id, group_name, int(since_seq), rows)

    def read_new_many(
        self, groups: List[dict], watermarks: Dict[str, int],
    ) -> Dict[str, dict]:
        """Read all selected groups from one consistent message snapshot."""
        db = self._require_db()
        group_map = {
            str(item.get("id") or ""): str(item.get("name") or "")
            for item in groups if item.get("id")
        }
        query_cursors = {
            group_id: max(0, int(watermarks.get(group_id, 0)) - 1)
            if int(watermarks.get(group_id, 0)) else 0
            for group_id in group_map
        }
        rows_by_group = db.get_new_messages_batch(query_cursors)
        with self._lock:
            previous_seen = {
                group_id: (
                    self._live_seen[group_id][0],
                    set(self._live_seen[group_id][1]),
                ) if group_id in self._live_seen else None
                for group_id in group_map
            }
        try:
            return {
                group_id: self._convert_live_rows(
                    group_id, group_name, int(watermarks.get(group_id, 0)),
                    list(rows_by_group.get(group_id, [])),
                )
                for group_id, group_name in group_map.items()
            }
        except Exception:
            with self._lock:
                for group_id, previous in previous_seen.items():
                    if previous is None:
                        self._live_seen.pop(group_id, None)
                    else:
                        self._live_seen[group_id] = previous
            polled = getattr(db, "_polled_shard_gen", None)
            polled_lock = getattr(db, "_polled_gen_lock", None)
            if isinstance(polled, dict):
                if polled_lock is not None:
                    with polled_lock:
                        for k in [k for k in list(polled) if isinstance(k, tuple) and len(k) == 2 and k[1] in group_map]:
                            polled.pop(k, None)
                else:
                    for k in [k for k in list(polled) if isinstance(k, tuple) and len(k) == 2 and k[1] in group_map]:
                        polled.pop(k, None)
            raise
