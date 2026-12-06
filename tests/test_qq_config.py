"""Configuration must reach both QQ transports before resources are opened."""
import asyncio
from types import SimpleNamespace

import pytest
from botpy.http import Route

from qqrobot.media.qqmedia import QQMedia, QQMediaError, qq_api_base_url
from qqrobot.settings import Settings, validate_environment
from qqrobot.tasks.task_bot import RAW_EVENTS, TaskBot, install_raw_event_hook


@pytest.mark.parametrize("value", [
    "http://api.bot.qq.com", "https://", "https://api.bot.qq.com/v2",
    "https://user:password@api.bot.qq.com", "https://api.bot.qq.com?key=value",
    "https://api.bot.qq.com#fragment", "https://bad host.example",
    "https://api.bot.qq.com:bad", "https://api.bot.qq.com:0",
    "https://api.bot.qq.com\\proxy",
])
def test_qq_origin_rejects_unsupported_urls(value):
    with pytest.raises(ValueError, match="QQ_API_BASE_URL"):
        qq_api_base_url(value)


def test_qq_origin_defaults_and_normalizes(monkeypatch):
    monkeypatch.delenv("QQ_API_BASE_URL", raising=False)
    assert qq_api_base_url() == "https://api.bot.qq.com"
    assert qq_api_base_url(" HTTPS://QQ-API.EXAMPLE:8443/ ") == "https://qq-api.example:8443"


def test_taskbot_uses_same_origin_and_delivery_setting_for_both_transports(monkeypatch, tmp_path):
    monkeypatch.setenv("QQ_APPID", "fake-app")
    monkeypatch.setenv("QQ_SECRET", "fake-secret")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-key")
    monkeypatch.setenv("QQ_API_BASE_URL", "https://qq-api.example:8443/")
    monkeypatch.setenv("ACTIVE_DELIVERY", "false")
    monkeypatch.setattr(Route, "DOMAIN", Route.DOMAIN)
    monkeypatch.setattr("botpy.Client.__init__", lambda self, **kwargs: None)
    monkeypatch.setattr("qqrobot.tasks.task_bot.ModelClient", lambda *args, **kwargs: object())
    monkeypatch.setattr("qqrobot.tasks.task_bot.TaskStore", lambda directory: SimpleNamespace(
        root=directory, recover=lambda: None, cleanup=lambda ttl: None, pending_book_ids=lambda ttl: set()))
    bot = TaskBot(None, settings=Settings(data_dir=tmp_path, active_delivery=True))
    assert bot.media.base == "https://qq-api.example:8443"
    assert Route("GET", "/gateway").url == bot.media.base + "/gateway"
    assert bot.media.active_delivery is True


def test_invalid_origin_fails_before_sdk_or_store_construction(monkeypatch):
    monkeypatch.setenv("QQ_APPID", "fake-app")
    monkeypatch.setenv("QQ_SECRET", "fake-secret")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-key")
    monkeypatch.setenv("QQ_API_BASE_URL", "https://qq-api.example/unsupported-prefix")
    opened = []
    monkeypatch.setattr("botpy.Client.__init__", lambda self, **kwargs: opened.append("sdk"))
    monkeypatch.setattr("qqrobot.tasks.task_bot.TaskStore", lambda *args: opened.append("store"))
    with pytest.raises(ValueError, match="QQ_API_BASE_URL"):
        TaskBot(None)
    assert not opened


def test_direct_media_normalizes_boolean_and_keeps_the_startup_setting(monkeypatch):
    monkeypatch.setenv("ACTIVE_DELIVERY", " true ")
    media = QQMedia("fake-app", "fake-secret")
    assert media.active_delivery is True
    monkeypatch.setenv("ACTIVE_DELIVERY", "false")
    calls = []

    async def request(path, payload):
        calls.append((path, payload))
        return {}

    media._request = request
    asyncio.run(media.send_text("c2c", "user", "answer", None, None))
    assert len(calls) == 1 and "msg_id" not in calls[0][1]


def test_explicit_disabled_delivery_blocks_active_send(monkeypatch):
    monkeypatch.setenv("ACTIVE_DELIVERY", "true")
    media = QQMedia("fake-app", "fake-secret", active_delivery=False)
    with pytest.raises(QQMediaError, match="主动消息未启用"):
        asyncio.run(media.send_text("c2c", "user", "answer", None, None))


def test_max_concurrent_solves_validation_and_warning(monkeypatch):
    monkeypatch.setenv("MAX_CONCURRENT_SOLVES", "2")
    assert Settings().max_concurrent_solves == 2
    warnings = validate_environment(require_credentials=False)
    assert any("MAX_CONCURRENT_SOLVES=2" in warning for warning in warnings)
    for bad in ("0", "5", "abc"):
        monkeypatch.setenv("MAX_CONCURRENT_SOLVES", bad)
        with pytest.raises(ValueError, match="MAX_CONCURRENT_SOLVES"):
            Settings()


def test_install_raw_event_hook_is_idempotent(monkeypatch):
    from botpy.message import BaseMessage

    calls = []

    def original_init(self, api, event_id, data):
        calls.append((event_id, data))

    monkeypatch.setattr(BaseMessage, "__init__", original_init)
    monkeypatch.delitem(RAW_EVENTS, "hook-evt-1", raising=False)
    assert install_raw_event_hook() is True
    hooked = BaseMessage.__init__
    assert install_raw_event_hook() is False
    assert BaseMessage.__init__ is hooked

    msg = object.__new__(BaseMessage)
    BaseMessage.__init__(msg, None, "ev-1", {"id": "hook-evt-1", "content": "hi"})
    assert calls == [("ev-1", {"id": "hook-evt-1", "content": "hi"})]
    assert RAW_EVENTS["hook-evt-1"]["content"] == "hi"
    RAW_EVENTS.pop("hook-evt-1", None)
