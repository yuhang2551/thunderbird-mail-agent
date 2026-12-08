"""反馈：把你在 Lark 推送卡片上点的表情读回来，存成你的标注。

👍 = 这封确实重要（label yes），👎 = 不用推给我（label no）。每次巡检时，回头看最近几天推出去、记下了 Lark 消息 id 的卡片，
通过 notify-hub reactions 读一遍上面的表情。不用常驻进程：你点表情的时候 Mac 睡着也没关系，下次巡检就读到。

规则：
- 只认人点的（by = user），机器人点的不算。
- 同一张卡上 👍 👎 都点了，以最后点的为准。
- 表情取消了，之前从 Lark 读来的标注也撤回；你在终端 mail-monitor review 里标的，不会被表情改掉。
标注有两个用处：mail-monitor eval 用它算准确率；判断新邮件时，memory.py 把它当成「你的反馈」喂给模型。
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from .state import State

log = logging.getLogger(__name__)

# Lark 的表情名。👍 是 THUMBSUP；👎 官方写法是 ThumbsDown，大小写不一，统一转小写比
YES_EMOJIS = {"thumbsup"}
NO_EMOJIS = {"thumbsdown"}
BATCH = 50  # 一次让 notify-hub 读这么多条


def label_from_reactions(reactions: list[dict[str, Any]]) -> str | None:
    """一张卡上的表情 → yes / no / None（没点 👍 👎）。都点了以最后点的为准。"""
    latest: tuple[int, str] | None = None
    for item in reactions:
        if item.get("by") != "user":
            continue
        emoji = str(item.get("emoji", "")).lower()
        label = "yes" if emoji in YES_EMOJIS else "no" if emoji in NO_EMOJIS else None
        if label is None:
            continue
        try:
            stamp = int(item.get("time") or 0)
        except (TypeError, ValueError):
            stamp = 0
        if latest is None or stamp >= latest[0]:
            latest = (stamp, label)
    return latest[1] if latest else None


async def collect_feedback(state: State, notifier: Any, *, days: int, now: datetime | None = None) -> int:
    """读最近 days 天推送上的 👍 👎，存成标注，返回这次新记下（或改动、撤回）了几条。
    推送工具读不了表情（不是 notify_hub）就什么都不做；读的时候出错抛 NotifyError，由调用方记进运行报告。"""
    reader = getattr(notifier, "reactions", None)
    if reader is None or days <= 0:
        return 0
    since = ((now or datetime.now(timezone.utc)) - timedelta(days=days)).isoformat(timespec="seconds")
    rows = state.feedback_candidates(since)
    by_lark_id = {row["lark_message_id"]: row for row in rows}
    changed = 0
    ids = list(by_lark_id)
    for start in range(0, len(ids), BATCH):
        found = await reader(ids[start : start + BATCH])
        for lark_id, item in found.items():
            row = by_lark_id.get(lark_id)
            if row is None or "error" in item:
                if row is not None:
                    log.debug("读不了 %s 的表情：%s", lark_id, item.get("error"))
                continue
            label = label_from_reactions(item.get("reactions") or [])
            if label == row["label"]:
                continue
            state.set_label(row["id"], label, source="lark")
            changed += 1
    return changed
