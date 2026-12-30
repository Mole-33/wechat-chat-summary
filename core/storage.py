"""Persistent aggregate statistics. Message bodies are never stored here."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import random
import shutil
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from config import DB_PATH
from core.models import GroupDailySummary, MemberDailyStat


LOGGER = logging.getLogger("wechat_ai_summary")
SCHEMA_VERSION = 3
BUSY_TIMEOUT_MS = 5000
_WRITE_MAX_RETRIES = 4


def _is_busy_error(exc: sqlite3.DatabaseError) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _is_corruption_error(exc: sqlite3.DatabaseError) -> bool:
    msg = str(exc).lower()
    return any(
        tok in msg
        for tok in ("malformed", "not a database", "file is encrypted", "corrupt", "disk image")
    )


class StorageManager:
    def __init__(self, db_path: Optional[Path] = None):
        self.db_path = Path(db_path or DB_PATH)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.RLock()
        self.recovered_from_corruption = False
        self.corrupt_backup_path: Optional[Path] = None
        self.init_db()

    @contextlib.contextmanager
    def _get_connection(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA temp_store = MEMORY")
            conn.execute("PRAGMA cache_size = -8192")
            yield conn
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @contextlib.contextmanager
    def _read_snapshot(self):
        """Hold one consistent WAL read snapshot across multi-table SELECT queries."""
        conn = sqlite3.connect(self.db_path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
            conn.execute("PRAGMA temp_store = MEMORY")
            conn.execute("PRAGMA cache_size = -8192")
            for attempt in range(_WRITE_MAX_RETRIES):
                try:
                    conn.execute("BEGIN")
                    break
                except sqlite3.OperationalError as exc:
                    if not _is_busy_error(exc) or attempt + 1 >= _WRITE_MAX_RETRIES:
                        raise
                    time.sleep(0.03 * (2 ** attempt) * random.uniform(0.8, 1.2))
            yield conn
        finally:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.DatabaseError:
                pass
            conn.close()

    @contextlib.contextmanager
    def _write_transaction(self):
        """Serialize intra-process writes with RLock + BEGIN IMMEDIATE + synchronous=NORMAL + busy retry."""
        with self._write_lock:
            conn = sqlite3.connect(self.db_path, timeout=10, isolation_level=None)
            conn.row_factory = sqlite3.Row
            began = False
            try:
                conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
                conn.execute("PRAGMA synchronous = NORMAL")
                conn.execute("PRAGMA foreign_keys = ON")
                conn.execute("PRAGMA temp_store = MEMORY")
                conn.execute("PRAGMA cache_size = -8192")
                for attempt in range(_WRITE_MAX_RETRIES):
                    try:
                        conn.execute("BEGIN IMMEDIATE")
                        began = True
                        break
                    except sqlite3.OperationalError as exc:
                        if not _is_busy_error(exc) or attempt + 1 >= _WRITE_MAX_RETRIES:
                            raise
                        time.sleep(0.05 * (2 ** attempt) * random.uniform(0.8, 1.2))
                yield conn
                conn.execute("COMMIT")
                began = False
            except Exception:
                if began:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.DatabaseError:
                        pass
                raise
            finally:
                conn.close()

    def _quarantine_corrupted_db(self) -> Optional[Path]:
        """Move a malformed SQLite database aside and clear orphan WAL/SHM sidecars for clean rebuild."""
        backup: Optional[Path] = None
        stamp = int(time.time())
        if self.db_path.exists():
            backup = self.db_path.with_name(f"{self.db_path.name}.corrupt.{stamp}.bak")
            try:
                os.replace(self.db_path, backup)
            except OSError:
                try:
                    shutil.copy2(self.db_path, backup)
                    self.db_path.unlink(missing_ok=True)
                except OSError:
                    backup = None
        # Only remove WAL/SHM sidecars if the main DB file was actually moved/removed;
        # deleting sidecars of a still-open healthy DB corrupts it.
        if not self.db_path.exists():
            for suffix in ("-wal", "-shm"):
                sidecar = Path(f"{self.db_path}{suffix}")
                try:
                    sidecar.unlink(missing_ok=True)
                except OSError:
                    pass
        self.recovered_from_corruption = True
        self.corrupt_backup_path = backup
        LOGGER.warning("检测到统计数据库损坏，已自动隔离备份（%s）并重建空库", backup or "无备份")
        return backup

    def check_integrity(self) -> bool:
        """Run a lightweight SQLite quick_check; returns False only on corruption, never transient lock/IO errors."""
        if not self.db_path.exists() or self.db_path.stat().st_size == 0:
            return True
        for attempt in range(_WRITE_MAX_RETRIES):
            try:
                with self._get_connection() as conn:
                    row = conn.execute("PRAGMA quick_check(1)").fetchone()
                    return bool(row and str(row[0]).strip().lower() == "ok")
            except sqlite3.DatabaseError as exc:
                msg = str(exc).lower()
                is_transient = _is_busy_error(exc) or any(
                    tok in msg for tok in ("unable to open", "disk i/o", "readonly")
                )
                if is_transient:
                    if attempt + 1 < _WRITE_MAX_RETRIES:
                        time.sleep(0.04 * (2 ** attempt) + random.uniform(0.0, 0.02))
                        continue
                    raise
                if _is_corruption_error(exc):
                    return False
                raise
        return True

    def checkpoint_wal(self, mode: str = "PASSIVE") -> bool:
        """Best-effort WAL checkpoint serialized with writers so shutdown leaves a compact DB."""
        clean_mode = mode if mode in {"PASSIVE", "FULL", "RESTART", "TRUNCATE"} else "PASSIVE"
        try:
            with self._write_lock:
                with self._get_connection() as conn:
                    conn.execute(f"PRAGMA wal_checkpoint({clean_mode})")
            return True
        except sqlite3.DatabaseError:
            return False

    def get_storage_stats(self) -> Dict[str, Any]:
        """Return privacy-safe SQLite health & aggregate row metrics using a single read connection."""
        db_exists = self.db_path.exists()
        db_bytes = self.db_path.stat().st_size if db_exists else 0
        wal_path = Path(f"{self.db_path}-wal")
        wal_bytes = wal_path.stat().st_size if wal_path.exists() else 0
        days_count = 0
        topic_count = 0
        integrity_ok = True
        if db_exists and db_bytes > 0:
            try:
                with self._read_snapshot() as conn:
                    row = conn.execute("PRAGMA quick_check(1)").fetchone()
                    integrity_ok = bool(row and str(row[0]).strip().lower() == "ok")
                    if integrity_ok:
                        days_count = int(conn.execute("SELECT COUNT(*) FROM daily_group_stats").fetchone()[0] or 0)
                        topic_count = int(conn.execute("SELECT COUNT(*) FROM daily_topic_index").fetchone()[0] or 0)
            except sqlite3.DatabaseError as exc:
                if _is_corruption_error(exc):
                    integrity_ok = False
        return {
            "db_size_bytes": db_bytes,
            "wal_size_bytes": wal_bytes,
            "integrity_ok": integrity_ok,
            "recovered_from_corruption": bool(self.recovered_from_corruption),
            "cached_days_count": days_count,
            "cached_topic_terms_count": topic_count,
        }

    def prune_old_stats(self, keep_days: int = 365) -> int:
        """Trim aggregate stats and topic rows older than keep_days to keep long-running DBs compact."""
        from datetime import date, timedelta

        days = max(7, min(int(keep_days or 365), 3650))
        cutoff = (date.today() - timedelta(days=days)).isoformat()
        with self._write_transaction() as conn:
            deleted = conn.execute(
                "DELETE FROM daily_group_stats WHERE date_str < ?", (cutoff,)
            ).rowcount
            conn.execute("DELETE FROM daily_member_stats WHERE date_str < ?", (cutoff,))
            conn.execute("DELETE FROM daily_hour_stats WHERE date_str < ?", (cutoff,))
            conn.execute("DELETE FROM daily_topic_index WHERE date_str < ?", (cutoff,))
            if deleted:
                try:
                    conn.execute("PRAGMA optimize")
                except sqlite3.DatabaseError:
                    pass
        if deleted:
            self.checkpoint_wal("TRUNCATE")
        return int(deleted or 0)

    def init_db(self) -> None:
        with self._write_lock:
            if self.db_path.exists() and self.db_path.stat().st_size > 0 and not self.check_integrity():
                self._quarantine_corrupted_db()
            for attempt in range(_WRITE_MAX_RETRIES):
                try:
                    self._init_schema()
                    break
                except sqlite3.DatabaseError as exc:
                    if _is_busy_error(exc) and attempt + 1 < _WRITE_MAX_RETRIES:
                        time.sleep(0.05 * (2 ** attempt) * random.uniform(0.8, 1.2))
                        continue
                    if not _is_corruption_error(exc):
                        raise
                    self._quarantine_corrupted_db()
                    self._init_schema()
                    break

    def _init_schema(self) -> None:
        with self._get_connection() as conn:
            try:
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("PRAGMA synchronous = NORMAL")
            except sqlite3.DatabaseError:
                pass
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS daily_group_stats (
                    group_id TEXT NOT NULL,
                    group_name TEXT NOT NULL,
                    date_str TEXT NOT NULL,
                    total_messages INTEGER NOT NULL,
                    total_members INTEGER NOT NULL,
                    total_words INTEGER NOT NULL,
                    peak_hour INTEGER,
                    peak_hour_count INTEGER NOT NULL,
                    refreshed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (group_id, date_str)
                );
                CREATE TABLE IF NOT EXISTS daily_member_stats (
                    group_id TEXT NOT NULL,
                    date_str TEXT NOT NULL,
                    member_key TEXT NOT NULL,
                    nickname TEXT NOT NULL,
                    message_count INTEGER NOT NULL,
                    total_words INTEGER NOT NULL,
                    first_time TEXT,
                    last_time TEXT,
                    rank_no INTEGER NOT NULL,
                    PRIMARY KEY (group_id, date_str, member_key)
                );
                CREATE TABLE IF NOT EXISTS daily_hour_stats (
                    group_id TEXT NOT NULL,
                    date_str TEXT NOT NULL,
                    hour_no INTEGER NOT NULL,
                    message_count INTEGER NOT NULL,
                    PRIMARY KEY (group_id, date_str, hour_no)
                );
                CREATE TABLE IF NOT EXISTS daily_topic_index (
                    group_id TEXT NOT NULL,
                    date_str TEXT NOT NULL,
                    term TEXT NOT NULL,
                    hit_count INTEGER NOT NULL,
                    PRIMARY KEY (group_id, date_str, term)
                );
                CREATE TABLE IF NOT EXISTS app_meta (
                    meta_key TEXT PRIMARY KEY,
                    meta_value TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_daily_group_stats_date
                    ON daily_group_stats(date_str);
                CREATE INDEX IF NOT EXISTS idx_daily_member_stats_date
                    ON daily_member_stats(date_str);
                CREATE INDEX IF NOT EXISTS idx_daily_hour_stats_date
                    ON daily_hour_stats(date_str);
                CREATE INDEX IF NOT EXISTS idx_daily_topic_term_date
                    ON daily_topic_index(term, date_str DESC);
                CREATE INDEX IF NOT EXISTS idx_daily_topic_group_date
                    ON daily_topic_index(group_id, date_str DESC);
                CREATE INDEX IF NOT EXISTS idx_daily_topic_date_hits
                    ON daily_topic_index(date_str DESC, hit_count DESC);
                CREATE INDEX IF NOT EXISTS idx_daily_topic_date
                    ON daily_topic_index(date_str);
                """
            )
            columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(daily_member_stats)")
            }
            if "member_key" not in columns:
                # Older releases keyed rows by nickname. Preserve their
                # aggregate history; refreshed dates receive hashed identities.
                conn.execute("ALTER TABLE daily_member_stats RENAME TO daily_member_stats_legacy")
                conn.execute(
                    """CREATE TABLE daily_member_stats (
                        group_id TEXT NOT NULL,
                        date_str TEXT NOT NULL,
                        member_key TEXT NOT NULL,
                        nickname TEXT NOT NULL,
                        message_count INTEGER NOT NULL,
                        total_words INTEGER NOT NULL,
                        first_time TEXT,
                        last_time TEXT,
                        rank_no INTEGER NOT NULL,
                        PRIMARY KEY (group_id, date_str, member_key)
                    )"""
                )
                conn.execute(
                    """INSERT INTO daily_member_stats
                    (group_id,date_str,member_key,nickname,message_count,total_words,
                     first_time,last_time,rank_no)
                    SELECT group_id,date_str,'legacy:' || nickname,nickname,
                           message_count,total_words,first_time,last_time,rank_no
                    FROM daily_member_stats_legacy"""
                )
                conn.execute("DROP TABLE daily_member_stats_legacy")
            conn.execute(
                """CREATE INDEX IF NOT EXISTS idx_daily_member_stats_group_date_rank
                ON daily_member_stats(group_id, date_str, rank_no)"""
            )
            current_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if current_version < SCHEMA_VERSION:
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.commit()

    @staticmethod
    def _normalize_topic_rows(
        group_id: str, date_str: str, hot_words: List[Dict[str, Any]],
    ) -> List[tuple]:
        rows = []
        seen = set()
        for item in (hot_words or [])[:24]:
            if not isinstance(item, dict):
                continue
            term = str(item.get("word") or item.get("term") or "").strip()[:32]
            try:
                cnt = int(item.get("count") or item.get("hit_count") or 0)
            except (TypeError, ValueError):
                cnt = 0
            if not term or cnt <= 0 or term.casefold() in seen:
                continue
            seen.add(term.casefold())
            rows.append((group_id, date_str, term, cnt))
        return rows

    def replace_daily_summary(
        self,
        group_id: str,
        summary: GroupDailySummary,
        *,
        hot_words: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        """Replace one day's aggregates (and optional hot-word index) atomically without message bodies."""
        with self._write_transaction() as conn:
            conn.execute(
                """INSERT INTO daily_group_stats
                (group_id, group_name, date_str, total_messages, total_members,
                 total_words, peak_hour, peak_hour_count, refreshed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(group_id, date_str) DO UPDATE SET
                  group_name=excluded.group_name,
                  total_messages=excluded.total_messages,
                  total_members=excluded.total_members,
                  total_words=excluded.total_words,
                  peak_hour=excluded.peak_hour,
                  peak_hour_count=excluded.peak_hour_count,
                  refreshed_at=CURRENT_TIMESTAMP""",
                (
                    group_id, summary.group_name, summary.date_str,
                    summary.total_messages, summary.total_members_spoke,
                    summary.total_words, summary.peak_hour, summary.peak_hour_count,
                ),
            )
            conn.execute(
                "DELETE FROM daily_member_stats WHERE group_id=? AND date_str=?",
                (group_id, summary.date_str),
            )
            conn.executemany(
                """INSERT OR REPLACE INTO daily_member_stats
                (group_id, date_str, member_key, nickname, message_count, total_words,
                 first_time, last_time, rank_no) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    (
                        group_id, summary.date_str,
                        stat.member_key or f"legacy:{stat.nickname}", stat.nickname,
                        stat.message_count, stat.total_words,
                        stat.first_msg_time, stat.last_msg_time, stat.rank,
                    )
                    for stat in summary.member_stats
                ],
            )
            conn.execute(
                "DELETE FROM daily_hour_stats WHERE group_id=? AND date_str=?",
                (group_id, summary.date_str),
            )
            conn.executemany(
                "INSERT INTO daily_hour_stats(group_id,date_str,hour_no,message_count) VALUES(?,?,?,?)",
                [(group_id, summary.date_str, hour, count) for hour, count in summary.hourly_distribution.items()],
            )
            if hot_words is not None and group_id and summary.date_str:
                topic_rows = self._normalize_topic_rows(group_id, summary.date_str, hot_words)
                conn.execute(
                    "DELETE FROM daily_topic_index WHERE group_id=? AND date_str=?",
                    (group_id, summary.date_str),
                )
                if topic_rows:
                    conn.executemany(
                        "INSERT INTO daily_topic_index(group_id, date_str, term, hit_count) VALUES(?,?,?,?)",
                        topic_rows,
                    )

    def get_daily_summary(self, group_id: str, date_str: str) -> Optional[GroupDailySummary]:
        with self._read_snapshot() as conn:
            group = conn.execute(
                "SELECT * FROM daily_group_stats WHERE group_id=? AND date_str=?",
                (group_id, date_str),
            ).fetchone()
            if not group:
                return None
            members = conn.execute(
                """SELECT * FROM daily_member_stats WHERE group_id=? AND date_str=?
                ORDER BY rank_no""",
                (group_id, date_str),
            ).fetchall()
            hours = conn.execute(
                "SELECT hour_no,message_count FROM daily_hour_stats WHERE group_id=? AND date_str=?",
                (group_id, date_str),
            ).fetchall()
        stats = []
        total = int(group["total_messages"])
        for row in members:
            stats.append(MemberDailyStat(
                nickname=row["nickname"],
                member_key=row["member_key"],
                message_count=row["message_count"],
                total_words=row["total_words"],
                ratio=(row["message_count"] / total) if total else 0.0,
                first_msg_time=row["first_time"],
                last_msg_time=row["last_time"],
                rank=row["rank_no"],
            ))
        hourly = {hour: 0 for hour in range(24)}
        hourly.update({row["hour_no"]: row["message_count"] for row in hours})
        return GroupDailySummary(
            group_name=group["group_name"],
            date_str=date_str,
            total_messages=total,
            total_members_spoke=group["total_members"],
            total_words=group["total_words"],
            peak_hour=group["peak_hour"],
            peak_hour_count=group["peak_hour_count"],
            member_stats=stats,
            hourly_distribution=hourly,
        )

    def replace_daily_topics(
        self, group_id: str, date_str: str, hot_words: List[Dict[str, Any]],
    ) -> None:
        """Persist aggregate hot-word frequency index (zero message bodies) for offline topic recall."""
        if not group_id or not date_str:
            return
        rows = self._normalize_topic_rows(group_id, date_str, hot_words)
        with self._write_transaction() as conn:
            conn.execute(
                "DELETE FROM daily_topic_index WHERE group_id=? AND date_str=?",
                (group_id, date_str),
            )
            if rows:
                conn.executemany(
                    "INSERT INTO daily_topic_index(group_id, date_str, term, hit_count) VALUES(?,?,?,?)",
                    rows,
                )

    def search_topic_history(
        self, query: str = "", *, group_id: str = "", limit: int = 30,
    ) -> List[Dict[str, Any]]:
        """Query cached aggregate hot-word history by topic/group without touching message bodies."""
        clean_q = str(query or "").strip()
        cap = max(1, min(int(limit or 30), 100))
        clauses: List[str] = []
        params: List[Any] = []
        if clean_q:
            escaped = clean_q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            clauses.append("t.term LIKE ? ESCAPE '\\'")
            params.append(f"%{escaped}%")
        if group_id:
            clauses.append("t.group_id = ?")
            params.append(str(group_id).strip())
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"""
            SELECT t.group_id,
                   COALESCE(g.group_name, t.group_id) AS group_name,
                   t.date_str,
                   t.term,
                   t.hit_count,
                   COALESCE(g.total_messages, 0) AS total_messages
            FROM daily_topic_index t
            LEFT JOIN daily_group_stats g
              ON g.group_id = t.group_id AND g.date_str = t.date_str
            {where_sql}
            ORDER BY t.date_str DESC, t.hit_count DESC
            LIMIT ?
        """
        params.append(cap)
        with self._read_snapshot() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [
            {
                "group_id": str(r["group_id"]),
                "group_name": str(r["group_name"]),
                "date": str(r["date_str"]),
                "term": str(r["term"]),
                "hit_count": int(r["hit_count"] or 0),
                "total_messages": int(r["total_messages"] or 0),
            }
            for r in rows
        ]

    def get_period_hot_words(
        self, group_id: str, *, days: int = 7, top_n: int = 12,
    ) -> List[Dict[str, Any]]:
        """Aggregate cached hot-word counts across the latest N cached days for one group."""
        if not group_id:
            return []
        cap = max(2, min(int(days or 7), 90))
        limit = max(1, min(int(top_n or 12), 30))
        with self._read_snapshot() as conn:
            day_rows = conn.execute(
                "SELECT date_str FROM daily_group_stats WHERE group_id=? ORDER BY date_str DESC LIMIT ?",
                (group_id, cap),
            ).fetchall()
            if not day_rows:
                return []
            dates = [str(r["date_str"]) for r in day_rows]
            placeholders = ",".join("?" * len(dates))
            rows = conn.execute(
                f"""SELECT term, SUM(hit_count) AS total_hits
                FROM daily_topic_index
                WHERE group_id=? AND date_str IN ({placeholders})
                GROUP BY term
                ORDER BY total_hits DESC, LENGTH(term) DESC, term ASC
                LIMIT ?""",
                (group_id, *dates, limit),
            ).fetchall()
        return [{"word": str(r["term"]), "count": int(r["total_hits"] or 0)} for r in rows if r["term"]]

    def get_group_trend(self, group_id: str, days: int = 14) -> List[Dict]:
        """Return recent cached daily aggregate counts for multi-day trend display."""
        if not group_id:
            return []
        cap = max(1, min(int(days or 14), 60))
        with self._read_snapshot() as conn:
            rows = conn.execute(
                """SELECT date_str, total_messages, total_members, total_words
                FROM daily_group_stats
                WHERE group_id=?
                ORDER BY date_str DESC
                LIMIT ?""",
                (group_id, cap),
            ).fetchall()
        result = [
            {
                "date": str(row["date_str"]),
                "total_messages": int(row["total_messages"] or 0),
                "total_members": int(row["total_members"] or 0),
                "total_words": int(row["total_words"] or 0),
            }
            for row in rows
        ]
        result.reverse()
        return result

    def get_period_summary(
        self, group_id: str, days: int = 7, *, fallback_group_name: str = "",
    ) -> tuple[Optional[GroupDailySummary], int]:
        """Aggregate cached daily summaries over the latest N days (e.g. 7-day weekly / 30-day monthly)."""
        if not group_id:
            return None, 0
        cap = max(2, min(int(days or 7), 90))
        with self._read_snapshot() as conn:
            day_rows = conn.execute(
                """SELECT date_str, group_name, total_messages, total_words
                FROM daily_group_stats
                WHERE group_id=?
                ORDER BY date_str DESC
                LIMIT ?""",
                (group_id, cap),
            ).fetchall()
            if not day_rows:
                return None, 0
            dates = [str(r["date_str"]) for r in day_rows]
            placeholders = ",".join("?" * len(dates))
            params = (group_id, *dates)
            member_rows = conn.execute(
                f"""SELECT member_key,
                           SUBSTR(
                               MAX(
                                   CASE
                                       WHEN nickname IN ('未知成员', '未知昵称', '')
                                       THEN '0000-00-00|' || nickname
                                       ELSE date_str || '|' || nickname
                                   END
                               ),
                               12
                           ) AS nickname,
                           SUM(message_count) AS total_count,
                           SUM(total_words) AS total_words,
                           MIN(NULLIF(first_time, '')) AS first_time,
                           MAX(NULLIF(last_time, '')) AS last_time
                FROM daily_member_stats
                WHERE group_id=? AND date_str IN ({placeholders})
                GROUP BY member_key
                ORDER BY total_count DESC, total_words DESC, nickname ASC""",
                params,
            ).fetchall()
            hour_rows = conn.execute(
                f"""SELECT hour_no, SUM(message_count) AS cnt
                FROM daily_hour_stats
                WHERE group_id=? AND date_str IN ({placeholders})
                GROUP BY hour_no""",
                params,
            ).fetchall()

        group_name = str(day_rows[0]["group_name"] or fallback_group_name or group_id)
        total_messages = sum(int(r["total_messages"] or 0) for r in day_rows)
        total_words = sum(int(r["total_words"] or 0) for r in day_rows)
        hourly = {h: 0 for h in range(24)}
        for hr in hour_rows:
            h_no = int(hr["hour_no"])
            if 0 <= h_no < 24:
                hourly[h_no] = int(hr["cnt"] or 0)
        peak_hour = None
        peak_count = 0
        for h_no, cnt in hourly.items():
            if cnt > peak_count:
                peak_hour = h_no
                peak_count = cnt

        member_stats: List[MemberDailyStat] = []
        for idx, row in enumerate(member_rows, 1):
            cnt = int(row["total_count"] or 0)
            member_stats.append(MemberDailyStat(
                nickname=str(row["nickname"] or "未知成员"),
                member_key=str(row["member_key"] or ""),
                message_count=cnt,
                total_words=int(row["total_words"] or 0),
                ratio=(cnt / total_messages) if total_messages > 0 else 0.0,
                first_msg_time=row["first_time"],
                last_msg_time=row["last_time"],
                rank=idx,
            ))

        date_span = f"{min(dates)} ~ {max(dates)}（共 {len(dates)} 天）"
        return GroupDailySummary(
            group_name=group_name,
            date_str=date_span,
            total_messages=total_messages,
            total_members_spoke=len(member_stats),
            total_words=total_words,
            peak_hour=peak_hour,
            peak_hour_count=peak_count,
            member_stats=member_stats,
            hourly_distribution=hourly,
        ), len(dates)

    def get_all_groups(self) -> List[Dict[str, str]]:
        """Return one entry per group_id using the most recent group_name."""
        with self._read_snapshot() as conn:
            rows = conn.execute(
                """SELECT group_id, group_name, date_str AS last_date
                FROM (
                    SELECT group_id, group_name, date_str,
                           ROW_NUMBER() OVER (
                               PARTITION BY group_id
                               ORDER BY date_str DESC, refreshed_at DESC
                           ) AS rn
                    FROM daily_group_stats
                )
                WHERE rn = 1
                ORDER BY group_name"""
            ).fetchall()
        return [dict(row) for row in rows]

    def get_available_dates(self, group_id: str) -> List[str]:
        with self._read_snapshot() as conn:
            rows = conn.execute(
                "SELECT date_str FROM daily_group_stats WHERE group_id=? ORDER BY date_str DESC",
                (group_id,),
            ).fetchall()
        return [row["date_str"] for row in rows]

    def set_meta(self, key: str, value) -> None:
        encoded = json.dumps(value, ensure_ascii=False)
        with self._write_transaction() as conn:
            conn.execute(
                """INSERT INTO app_meta(meta_key,meta_value) VALUES(?,?)
                ON CONFLICT(meta_key) DO UPDATE SET meta_value=excluded.meta_value""",
                (key, encoded),
            )

    def get_meta(self, key: str, default=None):
        with self._read_snapshot() as conn:
            row = conn.execute("SELECT meta_value FROM app_meta WHERE meta_key=?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["meta_value"])
        except json.JSONDecodeError:
            return default

    def get_meta_by_prefixes(self, prefixes) -> Dict[str, Any]:
        """Batch-load app_meta keys matching any prefix using PK B-tree range seeks (exact case)."""
        clean_prefixes = [str(p) for p in (prefixes or ()) if str(p or "")]
        if not clean_prefixes:
            return {}
        clauses = []
        params: List[str] = []
        for pref in clean_prefixes:
            if ord(pref[-1]) < 0x10FFFF:
                upper = pref[:-1] + chr(ord(pref[-1]) + 1)
                clauses.append("(meta_key >= ? AND meta_key < ?)")
                params.extend((pref, upper))
            else:
                esc = pref.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                clauses.append("meta_key LIKE ? ESCAPE '\\'")
                params.append(f"{esc}%")
        sql = f"SELECT meta_key, meta_value FROM app_meta WHERE {' OR '.join(clauses)}"
        with self._read_snapshot() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        out: Dict[str, Any] = {}
        for row in rows:
            try:
                out[str(row["meta_key"])] = json.loads(row["meta_value"])
            except json.JSONDecodeError:
                continue
        return out