"""Persistent aggregate statistics. Message bodies are never stored here."""

from __future__ import annotations

import contextlib
import json
import sqlite3
from pathlib import Path
from typing import Dict, List, Optional

from config import DB_PATH
from core.models import GroupDailySummary, MemberDailyStat


SCHEMA_VERSION = 2
BUSY_TIMEOUT_MS = 5000


class StorageManager:
    def __init__(self, db_path: Optional[Path] = None):
        self.db_path = Path(db_path or DB_PATH)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_db()

    @contextlib.contextmanager
    def _get_connection(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
            conn.execute("PRAGMA foreign_keys = ON")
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
            conn.execute("BEGIN")
            yield conn
        finally:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.DatabaseError:
                pass
            conn.close()

    @contextlib.contextmanager
    def _write_transaction(self):
        """Acquire a write lock upfront with BEGIN IMMEDIATE to avoid WAL upgrade SQLITE_BUSY."""
        conn = sqlite3.connect(self.db_path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.DatabaseError:
                pass
            raise
        finally:
            conn.close()

    def init_db(self) -> None:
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
                CREATE TABLE IF NOT EXISTS app_meta (
                    meta_key TEXT PRIMARY KEY,
                    meta_value TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_daily_group_stats_group_date
                    ON daily_group_stats(group_id, date_str DESC);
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

    def replace_daily_summary(self, group_id: str, summary: GroupDailySummary) -> None:
        """Replace one day's aggregates without persisting any message content."""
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
                """INSERT INTO daily_member_stats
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

    def get_group_trend(self, group_id: str, days: int = 14) -> List[Dict]:
        """Return recent cached daily aggregate counts for multi-day trend display."""
        if not group_id:
            return []
        cap = max(1, min(int(days or 14), 60))
        with self._get_connection() as conn:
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
                           MAX(nickname) AS nickname,
                           SUM(message_count) AS total_count,
                           SUM(total_words) AS total_words,
                           MIN(first_time) AS first_time,
                           MAX(last_time) AS last_time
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
        with self._get_connection() as conn:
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
        with self._get_connection() as conn:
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
        with self._get_connection() as conn:
            row = conn.execute("SELECT meta_value FROM app_meta WHERE meta_key=?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["meta_value"])
        except json.JSONDecodeError:
            return default