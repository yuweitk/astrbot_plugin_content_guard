"""前置拦截的离线测试。

核心验收点：命中后主模型一次都不能被调用。
这里用假的 provider 记录调用次数，直接断言 token 消耗为 0。
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace as Obj

import pytest

from astrbot_plugin_content_guard.core.pregate import (
    DecisionCache,
    DecisionModel,
    PreGate,
)
from astrbot_plugin_content_guard.core.rules_engine import (
    Rule,
    RuleSet,
    Verdict,
    build_ruleset,
)


def ruleset_with(word: str, severity: int = 10) -> RuleSet:
    return build_ruleset(
        [Rule(rule_id="test.rule", category="test", severity=severity, keywords=(word,))]
    )


class CountingProvider:
    """记录被调用次数的假 provider。"""

    def __init__(self, answer: str = "NO"):
        self.answer = answer
        self.calls = 0
        self.prompts: list[str] = []

    async def text_chat(self, prompt=None, **kwargs):
        self.calls += 1
        self.prompts.append(prompt or "")
        return Obj(completion_text=self.answer)


def context_with(provider: CountingProvider | None, decision=None):
    async def get_using_provider_async(umo=None, **kw):
        return provider

    async def get_provider_by_id(pid):
        return provider

    return Obj(
        get_using_provider_async=get_using_provider_async,
        get_provider_by_id=get_provider_by_id,
        decision=decision,
    )


# ---------------------------------------------------------------------------
# 第一层：规则命中，决策模型不该被调用
# ---------------------------------------------------------------------------


def test_rule_hit_skips_model():
    provider = CountingProvider("YES")
    gate = PreGate(
        model=DecisionModel(context_with(provider), threshold=0.6),
        use_model=True,
        use_cache=True,
    )
    decision = asyncio.run(gate.judge("这是测试违禁词内容", ruleset_with("违禁词")))

    assert decision.verdict is Verdict.BLOCK
    assert decision.source == "rule"
    # 关键断言：规则层命中后，决策模型一次都没被调
    assert provider.calls == 0
    assert gate.stats()["model_calls"] == 0


# ---------------------------------------------------------------------------
# 第二层：缓存命中，规则与模型都不该被调用
# ---------------------------------------------------------------------------


def test_cache_hit_skips_model_and_rules():
    provider = CountingProvider("YES")
    gate = PreGate(
        model=DecisionModel(context_with(provider), threshold=0.6),
        use_model=True,
        use_cache=True,
    )
    text = "一段会被决策模型判定为违规的文本"

    first = asyncio.run(gate.judge(text, ruleset_with("不存在的词")))
    assert first.verdict is Verdict.BLOCK and first.source == "model"
    assert provider.calls == 1

    # 第二次同一段文本：规则不命中，但缓存命中，模型不该再被调
    second = asyncio.run(gate.judge(text, ruleset_with("不存在的词")))
    assert second.verdict is Verdict.BLOCK
    assert second.source == "cache"
    assert provider.calls == 1, "缓存命中后决策模型不应再次调用"
    assert gate.stats()["blocked_cache"] == 1


# ---------------------------------------------------------------------------
# 第三层：只有前两层都没结论时才问模型
# ---------------------------------------------------------------------------


def test_model_only_when_rules_and_cache_miss():
    provider = CountingProvider("NO")
    gate = PreGate(
        model=DecisionModel(context_with(provider), threshold=0.6),
        use_model=True,
        use_cache=True,
    )
    decision = asyncio.run(gate.judge("正常聊天内容", ruleset_with("违禁词")))

    assert decision.verdict is Verdict.PASS
    assert decision.source == "model"
    assert provider.calls == 1
    assert gate.stats()["model_calls"] == 1


def test_model_disabled_never_calls_provider():
    provider = CountingProvider("YES")
    gate = PreGate(model=None, use_model=False, use_cache=True)
    decision = asyncio.run(gate.judge("正常内容", ruleset_with("违禁词")))

    assert decision.verdict is Verdict.PASS
    assert provider.calls == 0
    assert gate.stats()["model_calls"] == 0


# ---------------------------------------------------------------------------
# 缓存行为
# ---------------------------------------------------------------------------


def test_cache_ttl_expiry():
    cache = DecisionCache(ttl=0.05, ttl_block=0.05)
    cache.put("文本", Verdict.BLOCK, "model", "判定违规")
    assert cache.get("文本") is not None
    time.sleep(0.08)
    assert cache.get("文本") is None, "TTL 到期后应失效"


def test_cache_lru_eviction():
    cache = DecisionCache(max_entries=2, ttl=3600, ttl_block=3600)
    cache.put("a", Verdict.BLOCK, "model", "x")
    cache.put("b", Verdict.BLOCK, "model", "x")
    cache.put("c", Verdict.BLOCK, "model", "x")
    assert cache.stats()["entries"] == 2
    assert cache.get("a") is None, "最久未使用的应被淘汰"


def test_fail_open_not_cached():
    """决策模型故障时不能把「放行」写进缓存，否则会永久放过同类输入。"""
    cache = DecisionCache()
    cache.put("文本", Verdict.PASS, "fail_open", "模型不可用")
    assert cache.get("文本") is None


def test_cache_key_does_not_store_plaintext():
    cache = DecisionCache()
    secret = "这是很敏感的原文本"
    cache.put(secret, Verdict.BLOCK, "model", "x")
    keys = list(cache._data.keys())
    assert secret not in keys
    assert all(len(k) == 32 for k in keys), "键应为定长摘要"


# ---------------------------------------------------------------------------
# 决策模型：故障与超时都必须放行且不阻塞
# ---------------------------------------------------------------------------


def test_model_failure_fails_open():
    class Broken:
        async def text_chat(self, **kw):
            raise RuntimeError("provider down")

    gate = PreGate(
        model=DecisionModel(context_with(Broken()), threshold=0.6),
        use_model=True,
        use_cache=True,
        fail_open=True,
    )
    decision = asyncio.run(gate.judge("正常内容", ruleset_with("违禁词")))
    assert decision.verdict is Verdict.PASS
    assert decision.source == "fail_open"
    assert gate.stats()["fail_open"] == 1


def test_model_failure_fail_closed():
    class Broken:
        async def text_chat(self, **kw):
            raise RuntimeError("provider down")

    gate = PreGate(
        model=DecisionModel(context_with(Broken()), threshold=0.6),
        use_model=True,
        use_cache=True,
        fail_open=False,
    )
    decision = asyncio.run(gate.judge("正常内容", ruleset_with("违禁词")))
    assert decision.verdict is Verdict.BLOCK
    assert decision.source == "fail_open"


def test_model_timeout_does_not_hang():
    class Slow:
        async def text_chat(self, **kw):
            await asyncio.sleep(5)
            return Obj(completion_text="NO")

    gate = PreGate(
        model=DecisionModel(context_with(Slow()), threshold=0.6),
        use_model=True,
        use_cache=True,
        model_timeout=0.1,
    )
    started = time.perf_counter()
    decision = asyncio.run(gate.judge("正常内容", ruleset_with("违禁词")))
    elapsed = time.perf_counter() - started

    assert decision.verdict is Verdict.PASS
    assert elapsed < 1.0, "超时必须及时返回，不能拖住消息链路"


# ---------------------------------------------------------------------------
# 决策模型优先走 DecisionService
# ---------------------------------------------------------------------------


def test_prefers_decision_service():
    provider = CountingProvider("YES")

    class FakeDecision:
        def __init__(self):
            self.calls = 0

        async def yes_no(self, question, **kw):
            self.calls += 1
            return True

    service = FakeDecision()
    model = DecisionModel(context_with(provider, decision=service), threshold=0.6)
    assert asyncio.run(model.judge("文本", timeout=2)) is True
    assert service.calls == 1
    # 走 DecisionService 时不应退到普通 chat provider
    assert provider.calls == 0


def test_falls_back_when_decision_service_missing():
    provider = CountingProvider("YES")
    model = DecisionModel(context_with(provider, decision=None), threshold=0.6)
    assert asyncio.run(model.judge("文本", timeout=2)) is True
    assert provider.calls == 1


# ---------------------------------------------------------------------------
# 空输入
# ---------------------------------------------------------------------------


def test_blank_input_passes_without_any_work():
    provider = CountingProvider("YES")
    gate = PreGate(model=DecisionModel(context_with(provider)), use_model=True)
    decision = asyncio.run(gate.judge("   \n  ", ruleset_with("违禁词")))
    assert decision.verdict is Verdict.PASS
    assert decision.source == "empty"
    assert provider.calls == 0
