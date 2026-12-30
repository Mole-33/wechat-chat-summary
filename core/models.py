from dataclasses import dataclass, field
from datetime import datetime
from typing import List, Dict, Optional


@dataclass(slots=True)
class ChatMessage:
    """单个聊天消息数据模型"""
    timestamp: datetime
    group_name: str
    sender_nickname: str
    content: str
    msg_type: str = "text"  # text, image, emoji, voice, file, system, etc.
    sender_id: Optional[str] = None  # 微信号或wxid（若能获取到）
    id: Optional[int] = None

    @property
    def date_str(self) -> str:
        t = self.timestamp
        return f"{t.year:04d}-{t.month:02d}-{t.day:02d}"

    @property
    def time_str(self) -> str:
        t = self.timestamp
        return f"{t.hour:02d}:{t.minute:02d}:{t.second:02d}"

    @property
    def datetime_str(self) -> str:
        t = self.timestamp
        return f"{t.year:04d}-{t.month:02d}-{t.day:02d} {t.hour:02d}:{t.minute:02d}:{t.second:02d}"

    @property
    def hour(self) -> int:
        return self.timestamp.hour

    @property
    def word_count(self) -> int:
        if self.msg_type == "text":
            return len((self.content or "").strip())
        if self.msg_type == "quote":
            body = (self.content or "").strip()
            if body.startswith("[引用 "):
                return 0
            idx = body.rfind("[引用 ")
            if idx > 0 and body[idx - 1].isspace():
                return len(body[:idx].strip())
            return len(body)
        return 0


@dataclass(slots=True)
class MemberDailyStat:
    """单个群员一天的聊天统计数据"""
    nickname: str
    member_key: str = ""
    message_count: int = 0
    total_words: int = 0
    ratio: float = 0.0  # 占当天总发言比例 (0.0 - 1.0)
    first_msg_time: Optional[str] = None
    last_msg_time: Optional[str] = None
    rank: int = 0

    @property
    def avg_words_per_msg(self) -> float:
        if self.message_count == 0:
            return 0.0
        return round(self.total_words / self.message_count, 1)


@dataclass(slots=True)
class GroupDailySummary:
    """某一个群某一天的整体统计汇总"""
    group_name: str
    date_str: str
    total_messages: int = 0
    total_members_spoke: int = 0
    total_words: int = 0
    peak_hour: Optional[int] = None  # 最活跃的小时（0-23）
    peak_hour_count: int = 0
    member_stats: List[MemberDailyStat] = field(default_factory=list)
    hourly_distribution: Dict[int, int] = field(default_factory=lambda: {h: 0 for h in range(24)})
