"""Group chat daily aggregate statistics engine with precision system-message filtering."""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from typing import Dict, List

from core.models import ChatMessage, GroupDailySummary, MemberDailyStat


_MAX_SYSTEM_NOTICE_LEN = 160

# Match actual WeChat system notice templates rather than broad substrings
# like "邀请了" or "拍了拍" that frequently appear in normal user messages.
_SYSTEM_REGEXES = (
    re.compile(r"^.{1,60}(?:加入了群聊|通过扫描.{1,40}分享的二维码加入群聊|扫码加入群聊)$"),
    re.compile(r"^.{1,60}(?:将.{1,40}移出了群聊|被移出了群聊|移出群聊)$"),
    re.compile(r'^(?:你|".{1,40}"|“[^”]{1,40}”|.{1,30})邀请(?:".{1,40}"|“[^”]{1,40}”|.{1,30})加入了群聊$'),
    re.compile(r'^(?:你|".{1,40}"|“[^”]{1,40}”|.{1,40})撤回了一条消息(?:[，,\s].{0,40})?$'),
    re.compile(r'^(?:我|你|".{1,40}"|“[^”]{1,40}”)拍了拍(?:自己|我|".{1,40}"|“[^”]{1,40}”).{0,30}$'),
    re.compile(r'^.{1,40}修改群名为[“"].{1,60}[”"]$'),
    re.compile(r'^.{1,40}(?:修改了群公告|发布了一条群公告|开启了群待办|关闭了群待办)$'),
    re.compile(r'^(?:你已成为新群主|.{1,40}将群主转让给了.{1,40})$'),
    re.compile(r"^群主已(?:开启|关闭)群聊邀请确认$"),
    re.compile(r"^.{1,40}解散了群聊$"),
    re.compile(r"^(?:以下为新消息|以上是历史消息|以上是打招呼的内容|你们已经是好友了，现在可以开始聊天了|.{1,40}加入了群聊，快和他打招呼吧)$"),
)


class StatsEngine:
    """群聊消息聚合统计核心计算引擎"""

    def __init__(self, filter_system_messages: bool = True):
        self.filter_system_messages = filter_system_messages

    def is_system_message(self, content: str, msg_type: str = "text") -> bool:
        """识别是否为群系统提示而非群员实际发言"""
        if not self.filter_system_messages:
            return False
        if str(msg_type or "").lower() == "system":
            return True
        clean = (content or "").strip()
        if not clean or len(clean) > _MAX_SYSTEM_NOTICE_LEN or "\n" in clean:
            return False
        return any(pattern.match(clean) for pattern in _SYSTEM_REGEXES)

    def compute_daily_summary(
        self,
        messages: List[ChatMessage],
        group_name: str,
        date_str: str,
    ) -> GroupDailySummary:
        """
        计算某一个群在一天的完整统计汇总
        :param messages: 待统计的消息列表（属于该群该天）
        :param group_name: 群名称
        :param date_str: 日期字符串 YYYY-MM-DD
        """
        valid_messages: List[ChatMessage] = [
            m for m in messages if not self.is_system_message(m.content, m.msg_type)
        ]

        total_messages = len(valid_messages)
        total_words = 0

        # 按群员身份分组聚合。昵称可能重复，“未知成员”也可能对应多人；
        # 有 sender_id 时必须用稳定身份聚合，避免把不同成员错误合并。
        member_dict: Dict[str, Dict] = defaultdict(lambda: {
            "nickname": "未知昵称",
            "member_key": "",
            "count": 0,
            "words": 0,
            "first_time": None,
            "last_time": None,
        })

        hourly_dist: Dict[int, int] = {h: 0 for h in range(24)}

        for m in valid_messages:
            nick = (m.sender_nickname or "").strip() or "未知昵称"
            sender_id = str(m.sender_id).strip() if m.sender_id is not None else ""
            member_key = f"id:{sender_id}" if sender_id else f"nickname:{nick}"
            info = member_dict[member_key]
            if info["count"] == 0 or nick not in ("未知昵称", "未知成员") or info["nickname"] in ("未知昵称", "未知成员"):
                info["nickname"] = nick
            info["member_key"] = member_key
            wc = m.word_count
            total_words += wc
            info["count"] += 1
            info["words"] += wc
            time_str = m.time_str
            if info["first_time"] is None or time_str < info["first_time"]:
                info["first_time"] = time_str
            if info["last_time"] is None or time_str > info["last_time"]:
                info["last_time"] = time_str

            hourly_dist[m.hour] += 1

        member_stats: List[MemberDailyStat] = []
        for info in member_dict.values():
            count = info["count"]
            ratio = (count / total_messages) if total_messages > 0 else 0.0
            member_stats.append(MemberDailyStat(
                nickname=info["nickname"],
                member_key=hashlib.sha256(info["member_key"].encode("utf-8")).hexdigest(),
                message_count=count,
                total_words=info["words"],
                ratio=ratio,
                first_msg_time=info["first_time"],
                last_msg_time=info["last_time"],
            ))

        member_stats.sort(
            key=lambda x: (-x.message_count, -x.total_words, x.first_msg_time or "99:99:99", x.nickname)
        )
        for idx, stat in enumerate(member_stats, 1):
            stat.rank = idx

        peak_hour = None
        peak_hour_count = 0
        for h, cnt in hourly_dist.items():
            if cnt > peak_hour_count:
                peak_hour = h
                peak_hour_count = cnt

        return GroupDailySummary(
            group_name=group_name,
            date_str=date_str,
            total_messages=total_messages,
            total_members_spoke=len(member_stats),
            total_words=total_words,
            peak_hour=peak_hour,
            peak_hour_count=peak_hour_count,
            member_stats=member_stats,
            hourly_distribution=hourly_dist,
        )