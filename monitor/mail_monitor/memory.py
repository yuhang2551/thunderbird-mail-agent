"""记忆：判断一封新邮件之前，从数据库里捞出"这个发件人是谁、之前来过什么、同一话题之前说了什么"，
以及"你对之前的判断给过什么反馈"（Lark 卡片上点的 👍 👎，或者终端 review 里标的）。

这是 Agent 的"记忆"环节：把 SQLite 里的历史整理成一小段文字喂给模型，模型就能看出"这封是在催上次那件事"、
"这是导师不是陌生人"。记忆只是参考，要不要管仍以这封邮件自己的内容为准（见 classify.SYSTEM_PROMPT）。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field

from .models import MessageHeader
from .render import fmt_time
from .state import State

LABEL = {"yes": "需要处理", "no": "知道就行", "unsure": "拿不准"}
FEEDBACK = {"yes": "重要", "no": "不重要"}  # 你的标注
SOURCE_LABEL = {"user": "你设定", "rule": "规则设定", "llm": "模型判断"}


@dataclass
class HistoryItem:
    id: str
    received_at: str | None
    who: str
    what: str
    needs_action: str | None
    subject: str
    decided_by: str | None
    label: str | None = None  # 你的反馈：yes 重要，no 不重要

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "HistoryItem":
        return cls(
            id=row["id"], received_at=row["received_at"], who=row["who"] or "", what=row["what"] or "",
            needs_action=row["needs_action"], subject=row["subject"] or "", decided_by=row["decided_by"],
            label=row["label"] if "label" in row.keys() else None,
        )

    def line(self, timezone_name: str | None = None) -> str:
        stamp = fmt_time(self.received_at, timezone_name)
        if self.decided_by == "init" or not self.needs_action:
            return f"{stamp} {self.subject or '（无主题）'}（登记时未判断）"
        label = LABEL.get(self.needs_action, self.needs_action)
        summary = self.what or self.subject or "（无主题）"
        prefix = f"{self.who}：" if self.who else ""
        if self.label in FEEDBACK:
            return f"{stamp} {prefix}{summary}（当时判断：{label}；收件人反馈：{FEEDBACK[self.label]}）"
        return f"{stamp} {prefix}{summary}（{label}）"


@dataclass
class SenderMemo:
    email: str
    name: str | None
    relation: str | None
    relation_source: str | None
    total: int  # 之前一共几封（含首次登记的）
    needs_action: int  # 其中几封需要处理
    user_yes: int = 0  # 你标过几封重要
    user_no: int = 0  # 你标过几封不重要
    recent: list[HistoryItem] = field(default_factory=list)


@dataclass
class Memory:
    sender: SenderMemo | None = None
    thread: list[HistoryItem] = field(default_factory=list)
    corrections: list[HistoryItem] = field(default_factory=list)  # 你最近纠正过的判断（别的发件人的），当例子

    @property
    def relation(self) -> str | None:
        return self.sender.relation if self.sender else None

    def is_empty(self) -> bool:
        sender_blank = self.sender is None or (not self.sender.relation and self.sender.total == 0)
        return sender_blank and not self.thread and not self.corrections

    def render(self, timezone_name: str | None = None) -> str:
        """给模型看的文字。空记忆返回空字符串。"""
        if self.is_empty():
            return ""
        lines = ["记忆（我们之前的记录，仅供参考）："]
        sender = self.sender
        if sender and (sender.relation or sender.total):
            bits = []
            if sender.relation:
                bits.append(f"身份={sender.relation}（{SOURCE_LABEL.get(sender.relation_source or '', '来源不明')}）")
            if sender.total:
                bits.append(f"之前 {sender.total} 封，其中 {sender.needs_action} 封需要处理")
            if sender.user_yes or sender.user_no:
                bits.append(f"收件人反馈过 {sender.user_yes} 封重要、{sender.user_no} 封不重要")
            lines.append(f"- 发件人 {sender.email}：" + "；".join(bits))
            lines.extend("  · " + item.line(timezone_name) for item in sender.recent)
        if self.thread:
            lines.append("- 同一话题之前的邮件：")
            lines.extend("  · " + item.line(timezone_name) for item in self.thread)
        if self.corrections:
            lines.append("- 收件人最近纠正过的判断（别的发件人，看收件人觉得什么重要、什么不重要）：")
            lines.extend("  · " + item.line(timezone_name) for item in self.corrections)
        return "\n".join(lines)


def recall(state: State, header: MessageHeader, *, limit: int = 3, corrections: int = 5) -> Memory:
    """从数据库里取出和这封邮件有关的记忆。"""
    memory = Memory()
    thread_rows = state.thread_history(header, limit=limit)
    memory.thread = [HistoryItem.from_row(row) for row in reversed(thread_rows)]  # 按时间正序
    thread_ids = {item.id for item in memory.thread}

    email = header.sender_email
    if email:
        row = state.sender(email)
        total, needs_action = state.sender_counts(email, exclude_id=header.id)
        user_yes, user_no = state.sender_label_counts(email, exclude_id=header.id)
        if row is not None or total:
            recent = [HistoryItem.from_row(r) for r in reversed(state.sender_history(email, limit=limit, exclude_id=header.id))]
            memory.sender = SenderMemo(
                email=email,
                name=row["name"] if row else None,
                relation=row["relation"] if row else None,
                relation_source=row["relation_source"] if row else None,
                total=total,
                needs_action=needs_action,
                user_yes=user_yes,
                user_no=user_no,
                recent=[item for item in recent if item.id not in thread_ids],  # 同一话题里已经列过的不重复
            )
    if corrections:
        shown = thread_ids | {item.id for item in (memory.sender.recent if memory.sender else [])} | {header.id}
        rows = state.recent_corrections(limit=corrections * 2, exclude_ids=shown)
        same_sender = (email or "").lower()
        memory.corrections = [
            HistoryItem.from_row(r) for r in rows if (r["sender_email"] or "").lower() != same_sender
        ][:corrections]
    return memory
