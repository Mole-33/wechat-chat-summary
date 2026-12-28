"""Privacy-bounded read-only adapter for Windows WeChat 4.x databases."""

from __future__ import annotations

from dataclasses import dataclass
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
    STAMP_VERSION,
    WeChatDB,
    _sqlite_ro_uri,
    _sqlite_text_factory,
    auto_detect_db_dir,
    list_accounts,
)


LOGGER = logging.getLogger("wechat_ai_summary")
LARGE_DB_THRESHOLD_BYTES = 64 * 1024 * 1024
PROCESS_CHECK_TTL_SECONDS = 2.5

_PROCESS_CACHE_LOCK = threading.Lock()
_PROCESS_CACHE_VALUE: Optional[bool] = None
_PROCESS_CACHE_TS: float = 0.0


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

    def _stable_key_file(self):
        return None

    def _save_keys(self) -> None:
        return

    def _load_or_extract_keys(self, master_key=None) -> None:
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
            self._keys.update(self.extract_keys())
            if not self._keys and cfg_info:
                derived = self.derive_keys_from_master(master)
                if derived:
                    self.master_key = master
                    self._keys.update(derived)
        self.unkeyed = [
            rel for rel, _, _ in self._db_files
            if rel not in self._keys or not self._key_works(rel)
        ]

    def _open(self, rel: str) -> sqlite3.Connection:
        """Retry live WAL races, then fall back to a validated main-file snapshot.

        Old message shards can retain a WAL generation that is being checkpointed
        while we copy it. The encrypted main database is still a valid historical
        snapshot. Falling back keeps reads available without touching WeChat.
        """
        def source_generation():
            src_stat = os.stat(src)
            wal = self._wal_path(rel)
            if not wal:
                return (
                    src_stat.st_mtime_ns, src_stat.st_size,
                    0, 0, b"", src_stat.st_mtime, 0.0,
                )
            try:
                wal_stat = os.stat(wal)
                with open(wal, "rb") as handle:
                    salt = handle.read(24)[16:24]
            except OSError:
                # A checkpoint can remove the WAL after _wal_path observed it.
                return (
                    src_stat.st_mtime_ns, src_stat.st_size,
                    0, 0, b"", src_stat.st_mtime, 0.0,
                )
            return (
                src_stat.st_mtime_ns, src_stat.st_size,
                wal_stat.st_mtime_ns, wal_stat.st_size, salt,
                src_stat.st_mtime, wal_stat.st_mtime,
            )

        def generation_is_compatible(before, after):
            main_unchanged = before[:2] == after[:2]
            before_wal_size, after_wal_size = before[3], after[3]
            same_wal_generation = before[4] == after[4]
            return main_unchanged and same_wal_generation and after_wal_size >= before_wal_size

        def discard_rel_cache():
            dst_path = os.path.join(self.workdir, rel.replace(os.sep, "__"))
            for suffix in ("", ".stamp", "-wal", "-shm"):
                try:
                    os.remove(dst_path + suffix)
                except OSError:
                    pass

        last_error = None
        src = self._db_path(rel)
        dst = os.path.join(self.workdir, rel.replace(os.sep, "__"))
        stamp_path = Path(dst + ".stamp")
        current = source_generation()
        is_large = current[1] > LARGE_DB_THRESHOLD_BYTES

        # 快速路径：源文件与 WAL 均未发生变化时，直接复用已校验的私有解密副本，
        # 避免每次 2 秒轮询对每个未变化分片重复执行 stat/WAL 读取。
        cache_current = False
        if rel in self._keys and os.path.exists(dst) and stamp_path.exists():
            try:
                info = _StampInfo.parse(stamp_path.read_text(encoding="ascii"))
                current_salt_hex = current[4].hex()
                if (
                    info
                    and info.version == STAMP_VERSION
                    and info.src_mtime == current[5]
                    and info.src_size == current[1]
                    and info.wal_salt == current_salt_hex
                ):
                    if info.wal_mtime == current[6] and info.wal_size == current[3]:
                        conn = sqlite3.connect(_sqlite_ro_uri(dst), uri=True)
                        conn.row_factory = sqlite3.Row
                        conn.text_factory = _sqlite_text_factory
                        return conn
                    if is_large and info.wal_size <= current[3]:
                        cache_current = True
            except (OSError, sqlite3.Error) as exc:
                LOGGER.debug("读取缓存标记失败（%s）：%s", rel, exc)
                cache_current = False

        # 大型库首次打开或源文件已变化时，直接走下方的一致性快照路径。
        # 避免先对活跃库完整解密数次，又因 checkpoint 世代变化全部丢弃。
        attempts = 1 if (not is_large or cache_current) else 0
        for _ in range(attempts):
            before = source_generation()
            try:
                conn = super()._open(rel)
            except (RuntimeError, OSError) as exc:
                last_error = exc
                time.sleep(0.25)
                continue
            after = source_generation()
            if generation_is_compatible(before, after):
                return conn
            conn.close()
            discard_rel_cache()
            last_error = RuntimeError(f"数据库正在 checkpoint，已自动重试: {rel}")
            time.sleep(0.15)
        if last_error is None:
            last_error = RuntimeError(f"正在创建数据库一致性快照: {rel}")
        if rel not in self._keys:
            raise last_error
        wal_path = self._wal_path(rel)
        snap_db = dst + ".encrypted-snapshot"
        snap_wal = snap_db + "-wal"
        if wal_path:
            for attempt in range(1, 4):
                try:
                    main_before = os.stat(src)
                    wal_stat_before = os.stat(wal_path)
                    with open(wal_path, "rb") as handle:
                        wal_salt_before = handle.read(24)[16:24]
                    shutil.copyfile(src, snap_db)
                    shutil.copyfile(wal_path, snap_wal)
                    main_after = os.stat(src)
                    with open(wal_path, "rb") as handle:
                        wal_salt_after = handle.read(24)[16:24]
                    snap_wal_size = os.path.getsize(snap_wal)
                    if (
                        (main_before.st_mtime_ns, main_before.st_size)
                        != (main_after.st_mtime_ns, main_after.st_size)
                        or wal_salt_before != wal_salt_after
                        or snap_wal_size < self.WAL_HEADER_SZ
                        or (snap_wal_size - self.WAL_HEADER_SZ) % self.WAL_FRAME_SZ
                    ):
                        LOGGER.debug("第 %s 次 WAL 一致性快照检测到并发变更（%s），将重试", attempt, rel)
                        time.sleep(0.15)
                        continue
                    self._decrypt_file(snap_db, dst, self._keys[rel])
                    applied = self._merge_wal(dst, snap_wal, self._keys[rel], 0)
                    if self._check_merged(dst):
                        stamp_info = _StampInfo(
                            version=STAMP_VERSION,
                            src_mtime=main_before.st_mtime,
                            src_size=main_before.st_size,
                            wal_mtime=wal_stat_before.st_mtime,
                            wal_size=snap_wal_size,
                            applied=applied,
                            wal_salt=wal_salt_after.hex(),
                        )
                        stamp_path.write_text(stamp_info.serialize(), encoding="ascii")
                        conn = sqlite3.connect(_sqlite_ro_uri(dst), uri=True)
                        conn.row_factory = sqlite3.Row
                        conn.text_factory = _sqlite_text_factory
                        return conn
                except OSError as exc:
                    LOGGER.debug("第 %s 次创建 WAL 一致性快照失败（%s）：%s", attempt, rel, exc)
                finally:
                    for snapshot in (snap_db, snap_wal):
                        try:
                            os.remove(snapshot)
                        except OSError:
                            pass
                time.sleep(0.2)
            LOGGER.warning("数据库 %s 的 WAL 一致性快照重试均失败，回退至主文件只读快照", rel)
        self._decrypt_file(src, dst, self._keys[rel])
        if not self._check_merged(dst):
            raise last_error
        src_stat = os.stat(src)
        src_mtime, src_size = src_stat.st_mtime, src_stat.st_size
        wal_mtime, wal_size, wal_salt = 0.0, 0, ""
        if wal_path:
            try:
                wal_stat = os.stat(wal_path)
                with open(wal_path, "rb") as handle:
                    wal_salt = handle.read(24)[16:24].hex()
                wal_mtime, wal_size = wal_stat.st_mtime, wal_stat.st_size
            except OSError:
                # WeChat may checkpoint and remove the WAL between retries.
                wal_mtime, wal_size, wal_salt = 0.0, 0, ""
        stamp_info = _StampInfo(
            version=STAMP_VERSION,
            src_mtime=src_mtime,
            src_size=src_size,
            wal_mtime=wal_mtime,
            wal_size=wal_size,
            applied=0,
            wal_salt=wal_salt,
        )
        stamp_path.write_text(stamp_info.serialize(), encoding="ascii")
        conn = sqlite3.connect(_sqlite_ro_uri(dst), uri=True)
        conn.row_factory = sqlite3.Row
        conn.text_factory = _sqlite_text_factory
        return conn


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
                self.db._keys.clear()
                self.db.master_key = None
                self.db = None
            self.account = ""
            self._self_username = ""
            self._self_nickname = ""
            self._self_info_loaded = False
            self._member_cache.clear()
            self._member_cache_time.clear()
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

    def groups(self) -> List[dict]:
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
            })
        groups.sort(key=lambda item: item["name"].casefold())
        return groups

    @staticmethod
    def _clean_name(value) -> str:
        return " ".join(str(value or "").replace("\x00", "").split()).strip()

    def _members(self, group_id: str, force: bool = False) -> Dict[str, str]:
        with self._lock:
            refreshed_at = self._member_cache_time.get(group_id, 0.0)
            if (
                force or group_id not in self._member_cache
                or time.monotonic() - refreshed_at >= 60.0
            ):
                db = self._require_db()
                members: Dict[str, str] = {}
                for item in db.get_group_members(group_id):
                    username = str(item.get("username") or "").strip()
                    if not username:
                        continue
                    display_name = self._clean_name(item.get("display_name"))
                    nickname = self._clean_name(item.get("nick_name"))
                    members[username] = display_name or nickname or username
                self._member_cache[group_id] = members
                self._member_cache_time[group_id] = time.monotonic()
            return self._member_cache[group_id]

    def _members_for_rows(self, group_id: str, rows: List[dict]) -> Dict[str, str]:
        """Refresh once for unknown senders, then bulk-resolve WeChat nicknames."""
        if not rows:
            return {}
        members = self._members(group_id)
        unknown = {
            str(row.get("sender_username") or "").strip()
            for row in rows
            if row.get("sender_username")
            and str(row.get("sender_username") or "").strip() not in members
        }
        if unknown:
            members = self._members(group_id, force=True)
            unknown = {username for username in unknown if username not in members}
        if unknown:
            db = self._require_db()
            fallback = db.get_nicknames(unknown)
            with self._lock:
                members = self._member_cache.setdefault(group_id, members)
                for username in unknown:
                    members[username] = self._clean_name(fallback.get(username)) or username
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

    def _convert(
        self,
        group_id: str,
        group_name: str,
        row: dict,
        members: Optional[Dict[str, str]] = None,
    ) -> ChatMessage:
        db = self._require_db()
        if members is None:
            members = self._members(group_id)
        if row.get("is_self") or row.get("sender_id") in (2, "2", 3, "3"):
            sender_id, self_nickname = self._self_identity(db)
            sender = members.get(sender_id) or self_nickname or "我"
        else:
            sender_id = row.get("sender_username") or str(row.get("sender_id") or "")
            sender = members.get(sender_id)
            if not sender:
                # 纯数字 sender_id 是 message_resource 的内部 rowid，不是微信号；
                # 映射缺失时避免为每条消息重复打开 contact.db 做无效查询。
                if sender_id and not sender_id.isdigit():
                    resolved = self._clean_name(db.get_nickname(sender_id)) or sender_id
                    members[sender_id] = resolved
                    sender = resolved
                else:
                    sender = "未知成员"
        if not sender:
            sender = "未知成员"
        elif "\x00" in sender or "  " in sender:
            sender = self._clean_name(sender) or "未知成员"
        return ChatMessage(
            id=int(row.get("sort_seq") or row.get("local_id") or 0),
            timestamp=_safe_timestamp(row.get("create_time")),
            group_name=group_name,
            sender_nickname=sender,
            sender_id=sender_id,
            content=str(row.get("content") or ""),
            msg_type="text" if row.get("type") == "文本" else str(row.get("type") or "other"),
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
        rows = db.get_messages_in_range(
            group_id, start_ts, end_ts,
            text_only=text_only, max_rows=max_messages + 1,
        )
        if len(rows) > max_messages:
            rows.clear()
            raise RuntimeError("所选范围超过 25 万条文字消息，请缩短时间范围")
        if progress:
            progress(70, f"已定位 {len(rows)} 条文字消息，正在解析群成员")
        messages: List[ChatMessage] = []
        members = self._members_for_rows(group_id, rows)
        total = max(len(rows), 1)
        for index, row in enumerate(rows, 1):
            messages.append(self._convert(group_id, group_name, row, members))
            if progress and (index == total or index % 1000 == 0):
                progress(70 + round(index / total * 30), f"正在解析聊天记录 {index}/{len(rows)}")
        rows.clear()
        return messages

    def latest_sequence(self, group_id: str) -> int:
        rows = self._require_db().get_messages(group_id, limit=1000)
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
        converted = [
            self._convert(group_id, group_name, row, members)
            for row in unique_rows if row.get("type") == "文本"
        ]
        converted.sort(key=lambda item: (item.timestamp, item.id or 0))
        # Advance the in-memory dedupe cursor only after name resolution and
        # conversion succeed. A transient contact DB error must be retryable.
        with self._lock:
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
            raise
