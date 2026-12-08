import base64
import hashlib
import hmac
import json

import httpx
import pytest

from mail_monitor.notify import (
    LarkAppNotifier,
    LarkWebhookNotifier,
    NotifyError,
    NotifyHubNotifier,
    Push,
    build_notifier,
    infer_receive_id_type,
    lark_webhook_sign,
)
from mail_monitor.config import Settings


def test_webhook_signature_matches_lark_algorithm():
    expected = base64.b64encode(hmac.new(b"1700000000\nsecret", b"", hashlib.sha256).digest()).decode()
    assert lark_webhook_sign("secret", 1700000000) == expected


async def test_webhook_sends_text_with_signature():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"code": 0, "msg": "success"})

    notifier = LarkWebhookNotifier("https://open.larksuite.com/open-apis/bot/v2/hook/abc", "secret", transport=httpx.MockTransport(handler))
    await notifier.send(Push.plain("你好"))
    body = json.loads(seen[0].content)
    assert body["msg_type"] == "text" and body["content"] == {"text": "你好"}
    assert body["sign"] == lark_webhook_sign("secret", int(body["timestamp"]))


async def test_webhook_error_code_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 19021, "msg": "sign match fail"})

    notifier = LarkWebhookNotifier("https://example.invalid/hook", transport=httpx.MockTransport(handler))
    with pytest.raises(NotifyError, match="19021"):
        await notifier.send(Push.plain("x"))


async def test_app_notifier_fetches_token_then_sends():
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path.endswith("/tenant_access_token/internal"):
            assert json.loads(request.content) == {"app_id": "cli_x", "app_secret": "s"}
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-1", "expire": 7200})
        assert request.headers["Authorization"] == "Bearer t-1"
        assert request.url.params["receive_id_type"] == "open_id"
        body = json.loads(request.content)
        assert body["receive_id"] == "ou_me" and json.loads(body["content"]) == {"text": "hi"}
        return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_1"}})

    notifier = LarkAppNotifier(domain="https://open.larksuite.com", app_id="cli_x", app_secret="s", receive_id="ou_me", transport=httpx.MockTransport(handler))
    await notifier.send(Push.plain("hi"))
    await notifier.send(Push.plain("hi"))
    paths = [c.url.path for c in calls]
    assert paths.count("/open-apis/auth/v3/tenant_access_token/internal") == 1  # token 有缓存
    assert paths.count("/open-apis/im/v1/messages") == 2


async def test_app_notifier_lists_chats_and_looks_up_open_id():
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-1", "expire": 7200})
        if path == "/open-apis/im/v1/chats":
            if request.url.params.get("page_token") == "p2":
                return httpx.Response(200, json={"code": 0, "data": {"items": [{"chat_id": "oc_2", "name": "第二群"}], "has_more": False}})
            return httpx.Response(200, json={"code": 0, "data": {"items": [{"chat_id": "oc_1", "name": "邮件雷达"}], "has_more": True, "page_token": "p2"}})
        if path == "/open-apis/contact/v3/users/batch_get_id":
            assert request.url.params["user_id_type"] == "open_id"
            assert json.loads(request.content) == {"emails": ["me@example.com"]}
            return httpx.Response(200, json={"code": 0, "data": {"user_list": [{"user_id": "ou_me", "email": "me@example.com"}]}})
        raise AssertionError(path)

    notifier = LarkAppNotifier(domain="https://open.larksuite.com", app_id="cli_x", app_secret="s", receive_id="", transport=httpx.MockTransport(handler))
    assert await notifier.list_chats() == [{"chat_id": "oc_1", "name": "邮件雷达"}, {"chat_id": "oc_2", "name": "第二群"}]
    assert await notifier.lookup_open_id("me@example.com") == "ou_me"
    with pytest.raises(NotifyError, match="LARK_RECEIVE_ID"):
        await notifier.send(Push.plain("x"))


def test_build_notifier_validates_config():
    assert build_notifier(Settings()).name == "console"
    with pytest.raises(NotifyError, match="LARK_WEBHOOK_URL"):
        build_notifier(Settings(notify_backend="lark_webhook"))
    with pytest.raises(NotifyError, match="LARK_APP_ID"):
        build_notifier(Settings(notify_backend="lark_app"))
    assert build_notifier(Settings(notify_backend="lark_webhook", lark_webhook_url="https://x.example/hook")).name == "lark_webhook"


@pytest.mark.parametrize(
    ("receive_id", "expected"),
    [
        ("oc_example", "chat_id"),
        ("ou_example", "open_id"),
        ("on_example", "union_id"),
        ("me@example.com", "email"),
        ("", "open_id"),
        (None, "open_id"),
    ],
)
def test_infer_receive_id_type(receive_id, expected):
    assert infer_receive_id_type(receive_id) == expected


async def test_app_notifier_sends_to_chat_when_type_left_empty():
    """只填了群 id、没填 LARK_RECEIVE_ID_TYPE：按群发，而不是当成个人 id 发。"""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-1", "expire": 7200})
        seen.append(request.url.params["receive_id_type"])
        return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_1"}})

    settings = Settings(notify_backend="lark_app", lark_app_id="cli_x", lark_app_secret="s", lark_receive_id="oc_1")
    notifier = build_notifier(settings)
    assert notifier.receive_id_type == "chat_id"
    await notifier.aclose()
    notifier._client = httpx.AsyncClient(base_url="https://open.larksuite.com", transport=httpx.MockTransport(handler))
    await notifier.send(Push.plain("hi"))
    await notifier.aclose()
    assert seen == ["chat_id"]


def test_explicit_receive_id_type_wins():
    settings = Settings(
        notify_backend="lark_app", lark_app_id="cli_x", lark_app_secret="s",
        lark_receive_id="oc_1", lark_receive_id_type="open_id",
    )
    assert build_notifier(settings).receive_id_type == "open_id"


def test_empty_receive_id_type_in_env_file_means_infer(tmp_path):
    from mail_monitor.config import load_settings

    env = tmp_path / ".env"
    env.write_text("MAIL_MONITOR_NOTIFY=lark_app\nLARK_APP_ID=cli_x\nLARK_APP_SECRET=s\nLARK_RECEIVE_ID=oc_1\nLARK_RECEIVE_ID_TYPE=\n", encoding="utf-8")
    settings = load_settings(env)
    assert settings.lark_receive_id_type is None
    assert build_notifier(settings).receive_id_type == "chat_id"


def test_push_plain_splits_title_and_body():
    push = Push.plain("第一行\n第二行\n第三行", level="urgent")
    assert push.title == "第一行" and push.body == "第二行\n第三行" and push.level == "urgent"
    assert push.text == "第一行\n第二行\n第三行"


def _calls(log):
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def test_notify_hub_command_puts_the_title_after_the_options():
    command = NotifyHubNotifier("/x/notify-hub").command(Push(text="t", title="-奇怪的标题", body="b", level="urgent"))
    assert command == [
        "/x/notify-hub", "send", "--body", "-", "--level", "urgent", "--source", "mail", "--json", "--", "-奇怪的标题"
    ]


async def test_notify_hub_gets_the_body_on_stdin(fake_notify_hub):
    binary, log = fake_notify_hub
    notifier = NotifyHubNotifier(binary)
    message_id = await notifier.send(Push(text="全文", title="导师：周五前交数字", body="需要处理 · 紧急\n期限：周五"))
    [call] = _calls(log)
    assert call["args"] == ["send", "--body", "-", "--level", "normal", "--source", "mail", "--json", "--", "导师：周五前交数字"]
    assert call["body"] == "需要处理 · 紧急\n期限：周五"
    assert message_id == "om_1"  # notify-hub 0.4 交回 Lark 消息 id，以后读表情回应用


async def test_old_notify_hub_still_pushes_without_an_id(fake_notify_hub, monkeypatch):
    binary, log = fake_notify_hub
    monkeypatch.setenv("FAKE_NOTIFY_HUB_VERSION", "0.3.0")
    notifier = NotifyHubNotifier(binary)
    assert await notifier.send(Push.plain("第一条")) is None
    assert await notifier.send(Push.plain("第二条")) is None
    calls = _calls(log)
    assert [("--json" in c["args"]) for c in calls] == [False, False]  # 不认 --json 的那次没写进日志，退回去发了
    assert notifier.last_output == "✅ 已推送" and notifier.json_ok is False


async def test_reactions_are_read_through_notify_hub(fake_notify_hub, monkeypatch):
    monkeypatch.setenv(
        "FAKE_NOTIFY_HUB_REACTIONS",
        json.dumps({"om_1": {"reactions": [{"emoji": "THUMBSUP", "by": "user", "operator_id": "ou_me", "time": "5"}]}}),
    )
    notifier = NotifyHubNotifier(fake_notify_hub[0])
    found = await notifier.reactions(["om_1", "om_2"])
    assert found["om_1"]["reactions"][0]["emoji"] == "THUMBSUP" and found["om_2"] == {"reactions": []}
    assert await notifier.reactions([]) == {}


@pytest.mark.parametrize(("version", "spec", "message"), [("0.4.0", "denied", "没有权限"), ("0.3.0", "{}", "升级到 0.4")])
async def test_reactions_failures_raise(fake_notify_hub, monkeypatch, version, spec, message):
    monkeypatch.setenv("FAKE_NOTIFY_HUB_VERSION", version)
    monkeypatch.setenv("FAKE_NOTIFY_HUB_REACTIONS", spec)
    with pytest.raises(NotifyError, match=message):
        await NotifyHubNotifier(fake_notify_hub[0]).reactions(["om_1"])


@pytest.mark.parametrize(
    ("mode", "message"),
    [
        ("down", "退出码 1：❌ 没发出去：.*连不上 Lark"),  # notify-hub 自己重试完还是不行：算推送失败，这封转进汇总
        ("bad", "退出码 2：❌ 级别只能是"),
        ("slow", "没有返回"),
    ],
)
async def test_notify_hub_failures_raise(fake_notify_hub, monkeypatch, mode, message):
    monkeypatch.setenv("FAKE_NOTIFY_HUB_MODE", mode)
    with pytest.raises(NotifyError, match=message):
        await NotifyHubNotifier(fake_notify_hub[0], timeout=1).send(Push.plain("x"))


async def test_notify_hub_not_installed(tmp_path):
    notifier = NotifyHubNotifier(str(tmp_path / "missing" / "notify-hub"))
    with pytest.raises(NotifyError, match="MAIL_MONITOR_NOTIFY_HUB_BIN"):
        await notifier.send(Push.plain("x"))
    with pytest.raises(NotifyError, match="uv tool install"):
        notifier.version()


def test_notify_hub_version_and_local_bin_fallback(fake_notify_hub, tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".local" / "bin").mkdir(parents=True)
    (home / ".local" / "bin" / "notify-hub").symlink_to(fake_notify_hub[0])  # uv tool install 装到这里
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")  # launchd 里 PATH 没有 ~/.local/bin
    notifier = build_notifier(Settings(notify_backend="notify_hub"))
    assert notifier.name == "notify_hub" and notifier.binary == str(home / ".local" / "bin" / "notify-hub")
    assert notifier.version() == "notify-hub 0.4.0"
