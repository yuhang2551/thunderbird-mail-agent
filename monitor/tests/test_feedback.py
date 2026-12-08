"""你在 Lark 卡片上点的 👍 👎：读回来存成标注，再喂给下一次判断。"""
from datetime import datetime, timedelta, timezone

import pytest

from mail_monitor.feedback import collect_feedback, label_from_reactions
from mail_monitor.memory import recall
from mail_monitor.models import Decision, MessageHeader
from mail_monitor.notify import ConsoleNotifier, NotifyError
from mail_monitor.pipeline import run_once
from mail_monitor.state import State


def r(emoji, time=1, by="user"):
    return {"emoji": emoji, "by": by, "operator_id": "ou_me", "time": str(time)}


@pytest.mark.parametrize(
    ("reactions", "label"),
    [
        ([], None),
        ([r("THUMBSUP")], "yes"),
        ([r("ThumbsDown")], "no"),
        ([r("THUMBSDOWN")], "no"),
        ([r("SMILE")], None),  # 别的表情不算反馈
        ([r("THUMBSUP", by="app")], None),  # 机器人点的不算
        ([r("THUMBSUP", time=5), r("ThumbsDown", time=9)], "no"),  # 都点了，以最后点的为准
        ([r("ThumbsDown", time=9), r("THUMBSUP", time=5)], "no"),
    ],
)
def test_label_from_reactions(reactions, label):
    assert label_from_reactions(reactions) == label


class LarkLike(ConsoleNotifier):
    """像 notify-hub 0.4：推送交回 om_ 消息 id，能读表情。"""

    name = "notify_hub"

    def __init__(self):
        super().__init__()
        self.table: dict[str, list] = {}
        self.asked: list[list[str]] = []
        self.fail: str | None = None

    async def send(self, push):
        await super().send(push)
        return f"om_{len(self.pushes)}"

    async def reactions(self, ids):
        self.asked.append(list(ids))
        if self.fail:
            raise NotifyError(self.fail)
        return {i: {"reactions": self.table.get(i, [])} for i in ids}


def _labels(state):
    rows = state.conn.execute(
        "SELECT lark_message_id, label, label_source FROM messages WHERE lark_message_id IS NOT NULL ORDER BY lark_message_id"
    ).fetchall()
    return {row["lark_message_id"]: (row["label"], row["label_source"]) for row in rows}


async def test_reactions_on_pushed_cards_become_labels(settings):
    state = State(":memory:")
    notifier = LarkLike()
    first = await run_once(settings, state=state, notifier=notifier)
    assert first.pushed == 3 and first.feedback == 0
    assert set(_labels(state)) == {"om_1", "om_2", "om_3"}  # 每张即时推送的卡都记下了消息 id

    notifier.table = {"om_1": [r("ThumbsDown")], "om_2": [r("THUMBSUP", by="app")], "om_3": [r("THUMBSUP")]}
    second = await run_once(settings, state=state, notifier=notifier)
    assert second.feedback == 2 and "读到你的反馈 2 条" in second.summary()
    assert _labels(state) == {"om_1": ("no", "lark"), "om_2": (None, None), "om_3": ("yes", "lark")}

    # 改主意：om_3 的 👍 取消了，标注也撤回；om_1 在终端 review 里改成了重要，表情不再覆盖它
    notifier.table = {"om_1": [r("ThumbsDown")]}
    row = state.conn.execute("SELECT id FROM messages WHERE lark_message_id = 'om_1'").fetchone()
    state.set_label(row["id"], "yes", source="review")
    third = await run_once(settings, state=state, notifier=notifier)
    assert third.feedback == 1
    assert _labels(state) == {"om_1": ("yes", "review"), "om_2": (None, None), "om_3": (None, None)}
    assert "om_1" not in notifier.asked[-1]


async def test_only_recent_pushes_are_read(settings):
    state = State(":memory:")
    notifier = LarkLike()
    await run_once(settings, state=state, notifier=notifier)
    later = datetime.now(timezone.utc) + timedelta(days=settings.feedback_days + 1)
    notifier.asked.clear()
    assert await collect_feedback(state, notifier, days=settings.feedback_days, now=later) == 0
    assert notifier.asked == []  # 两个多星期前的卡不再回头看


async def test_a_reading_failure_does_not_stop_the_run(settings):
    state = State(":memory:")
    notifier = LarkLike()
    await run_once(settings, state=state, notifier=notifier)
    notifier.fail = "读不了表情回应：没有权限"
    report = await run_once(settings, state=state, notifier=notifier)
    assert report.errors == ["读不了 Lark 上的表情反馈：读不了表情回应：没有权限"]
    assert report.fetched == 6  # 照常巡检


async def test_dry_run_and_plain_notifiers_skip_feedback(settings):
    assert await collect_feedback(State(":memory:"), ConsoleNotifier(), days=14) == 0
    notifier = LarkLike()
    await run_once(settings, notifier=notifier, dry_run=True)
    assert notifier.asked == []


BASE = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)


def _header(mid, subject, author, hours=0.0, thread=None):
    return MessageHeader(
        id=mid, folderPath="INBOX", threadId=thread or hash(mid) % 1000, author=author, subject=subject,
        date=BASE + timedelta(hours=hours), account_name="Gmail",
    )


def test_feedback_reaches_the_memory_the_model_sees():
    state = State(":memory:")
    news = "Career Center <news@uni.example>"
    state.record(_header("n1", "Weekly jobs digest", news), Decision(who="就业中心", what="本周岗位汇总", needs_action="yes", decided_by="llm"), notify_mode="instant", pushed=True)
    state.record(_header("n2", "Career fair recap", news, hours=24), Decision(who="就业中心", what="招聘会回顾", needs_action="yes", decided_by="llm"), notify_mode="instant", pushed=True)
    state.set_label("n1", "no", source="lark")
    state.set_label("n2", "no", source="lark")
    other = "Shop <deals@shop.example>"
    state.record(_header("s1", "Your order shipped", other, hours=30), Decision(who="网店", what="订单已发货", needs_action="no", decided_by="llm"), notify_mode="digest", pushed=False)
    state.set_label("s1", "yes", source="lark")  # 你觉得这个其实要马上知道
    agreed = "Prof <prof@uni.example>"
    state.record(_header("p1", "Draft", agreed, hours=31), Decision(who="导师", what="改稿", needs_action="yes", decided_by="llm"), notify_mode="instant", pushed=True)
    state.set_label("p1", "yes", source="lark")  # 判对了：不算纠正

    memory = recall(state, _header("n3", "Weekly jobs digest", news, hours=48))
    assert (memory.sender.user_yes, memory.sender.user_no) == (0, 2)
    assert [item.id for item in memory.corrections] == ["s1"]  # 别的发件人、判错了的才当例子；同一发件人的不重复
    text = memory.render("Asia/Dubai")
    assert "收件人反馈过 0 封重要、2 封不重要" in text
    assert "本周岗位汇总（当时判断：需要处理；收件人反馈：不重要）" in text
    assert "收件人最近纠正过的判断" in text and "订单已发货（当时判断：知道就行；收件人反馈：重要）" in text

    fresh = recall(state, _header("x1", "Hello", "New <new@else.example>"))
    assert not fresh.is_empty() and fresh.sender is None and len(fresh.corrections) == 3  # 新发件人也带上你的纠正当例子
    assert recall(state, _header("x2", "Hi", "New <new@else.example>"), corrections=0).is_empty()
