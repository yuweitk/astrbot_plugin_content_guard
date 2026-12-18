"""端到端验证：on_llm_request 拦截后，主模型确实没有被调用。

这是本次改动的核心验收。用真实的 AstrMessageEvent + ProviderRequest，
走插件的 on_llm_request 钩子，断言：
1. 命中后事件被停止（stop_event），build_main_agent 会因此返回 None
2. 事件上没有任何待发送内容（静默丢弃）
3. 决策 provider 的调用次数为 0（规则层命中时）
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace as Obj

import pytest

from astrbot.api.provider import ProviderRequest
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform_metadata import PlatformMetadata

from astrbot_plugin_content_guard.core.rules_engine import Rule, build_ruleset
from astrbot_plugin_content_guard.main import ContentGuardPlugin


class CountingProvider:
    def __init__(self, answer: str = "YES"):
        self.answer = answer
        self.calls = 0

    async def text_chat(self, prompt=None, **kwargs):
        self.calls += 1
        return Obj(completion_text=self.answer)


def make_event(text: str) -> AstrMessageEvent:
    msg = AstrBotMessage()
    msg.type = MessageType.FRIEND_MESSAGE
    msg.self_id = "bot"
    msg.session_id = "test-session"
    msg.message_id = "m1"
    msg.sender = MessageMember(user_id="u1", nickname="tester")
    msg.message_str = text
    msg.message = []
    return AstrMessageEvent(
        message_str=text,
        message_obj=msg,
        platform_meta=PlatformMetadata("test", "test", "test-bot"),
        session_id="test-session",
    )


def make_plugin(tmp_path, provider, *, notify: bool = False) -> ContentGuardPlugin:
    async def get_using_provider_async(umo=None, **kw):
        return provider

    async def get_provider_by_id(pid):
        return provider

    ctx = Obj(
        get_using_provider_async=get_using_provider_async,
        get_provider_by_id=get_provider_by_id,
        decision=None,
    )
    cfg = {
        "enabled": True,
        "pregate": {
            "enabled": True,
            "notify": notify,
            "model": {
                "enabled": True,
                "provider_id": "",
                "threshold": 0.6,
                "timeout": 3.0,
                "fail_open": True,
            },
            "cache": {"enabled": True, "max_entries": 128, "ttl": 3600},
        },
        "thresholds": {"block": 8, "review": 5},
        "actions": {"block_replace": True, "review_block": False},
        "messages": {"blocked": "已拦截", "pregate_blocked": "前置已拦截"},
        "lexicon": {"extra_dirs": [], "extra_words": []},
        "audit": {"enabled": False, "path": "", "log_pass": False},
    }
    plugin = ContentGuardPlugin(ctx, cfg)
    # 只装一条确定性规则，避免依赖真实词库
    plugin._ruleset = build_ruleset(
        [Rule("t.hit", "test", 10, keywords=("绝对违禁词",))]
    )
    plugin._sig = ("test",)
    # 钩子里会调 _reload_rules 热更新词库，测试必须隔离掉，
    # 否则真实词库会覆盖上面这条确定性规则。
    plugin._reload_rules = lambda force=False: None  # type: ignore[method-assign]
    plugin._audit_path = None
    plugin._build_gate()
    return plugin


def test_rule_hit_stops_event_and_skips_model(tmp_path):
    provider = CountingProvider("YES")
    plugin = make_plugin(tmp_path, provider)
    event = make_event("这里有绝对违禁词")
    req = ProviderRequest(prompt="这里有绝对违禁词")

    asyncio.run(plugin.on_llm_request(event, req))

    assert event.is_stopped(), "命中后必须停止事件，否则主模型仍会被调用"
    assert not event.call_llm, "必须禁止默认 LLM 请求"
    # stop_event() 会创建一个空 chain 的结果对象，这正是「静默」状态：
    # 事件被停止，且没有任何可发送内容，用户收不到任何提示。
    result = event.get_result()
    assert result is None or not result.chain, "默认应静默丢弃，不产生任何待发送内容"
    assert provider.calls == 0, "规则命中时决策模型不应被调用"


def test_pregate_notify_sends_message(tmp_path):
    provider = CountingProvider("YES")
    plugin = make_plugin(tmp_path, provider, notify=True)
    event = make_event("这里有绝对违禁词")
    req = ProviderRequest(prompt="这里有绝对违禁词")

    asyncio.run(plugin.on_llm_request(event, req))

    assert event.is_stopped()
    result = event.get_result()
    assert result is not None, "notify 开启时应留下提示"
    assert "前置已拦截" in "".join(
        comp.text for comp in result.chain if hasattr(comp, "text")
    )


def test_clean_input_lets_llm_run(tmp_path):
    provider = CountingProvider("NO")
    plugin = make_plugin(tmp_path, provider)
    event = make_event("今天天气不错")
    req = ProviderRequest(prompt="今天天气不错")

    asyncio.run(plugin.on_llm_request(event, req))

    assert not event.is_stopped(), "正常内容不能被拦，否则聊天会失效"
    assert provider.calls == 1, "正常内容应交给决策模型判定一次"


def test_pregate_disabled_does_nothing(tmp_path):
    provider = CountingProvider("YES")
    plugin = make_plugin(tmp_path, provider)
    plugin._gate = None
    event = make_event("这里有绝对违禁词")
    req = ProviderRequest(prompt="这里有绝对违禁词")

    asyncio.run(plugin.on_llm_request(event, req))

    assert not event.is_stopped()
    assert provider.calls == 0


def test_second_identical_hit_uses_cache(tmp_path):
    provider = CountingProvider("YES")
    plugin = make_plugin(tmp_path, provider)
    text = "缓存测试绝对违禁词"

    # 第一次走规则层
    e1 = make_event(text)
    asyncio.run(plugin.on_llm_request(e1, ProviderRequest(prompt=text)))
    assert e1.is_stopped()

    # 把规则清空，模拟「规则没命中但缓存记得」
    plugin._ruleset = build_ruleset([])
    e2 = make_event(text)
    asyncio.run(plugin.on_llm_request(e2, ProviderRequest(prompt=text)))
    assert e2.is_stopped(), "缓存命中应同样拦截"
    assert provider.calls == 0, "缓存命中不应调用决策模型"
