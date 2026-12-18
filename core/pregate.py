"""前置拦截：在主模型被调用之前，用规则层、缓存与决策模型做判定。

设计目标
--------
原插件只挂 ``on_decorating_result``，那是「模型已经生成完、消息即将发出」的
环节。那时 token 已经花掉了，拦截只能省下「发出去」这一步，省不了钱。

本模块把判定提前到 ``on_llm_request``：此时 ``ProviderRequest`` 刚组装好，
``create_native_runner`` 还没被调用。只要在这里停掉事件，
``build_main_agent`` 会返回 ``None``，本轮 turn 直接 ``skipped``，
**主模型不会收到任何请求**，token 消耗为 0。

三层漏斗（由便宜到贵）
----------------------
1. **规则层**：纯内存词库 + 正则，单条 0.03-0.06ms，无 IO，无网络
2. **缓存层**：同一段输入文本的判定结果，LRU + TTL，零成本复用
3. **决策模型**：仅对「规则层无命中」且「缓存未命中」的输入调用，
   只问一个是非问题，用最小 max_tokens 拿到 yes/no

任意一层判定为拦截即停止事件，后面更贵的一层都不会执行。
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

from astrbot.api import logger
from astrbot.api.provider import Provider

try:  # decision 类型是较新版本才有的，缺失时退化为只用普通 provider
    from astrbot.api.provider import DecisionProvider
except ImportError:  # pragma: no cover - 旧版 AstrBot 兼容
    class DecisionProvider:  # type: ignore[no-redef]
        """占位基类：旧版没有决策 provider 时，任何实例都不匹配。"""

        pass

from .rules_engine import Hit, RuleSet, Verdict, decide

LOG_TAG = "[ContentGuard]"


# ---------------------------------------------------------------------------
# 判定结果
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GateDecision:
    """前置判定结果。

    Attributes:
        verdict: 最终判定。
        source: 命中来源，用于统计与排障：rule / cache / model / fail_open。
        hits: 规则层命中明细（决策模型判定时为空）。
        reason: 人类可读的原因，写审计日志用。
        elapsed_ms: 本次判定耗时，用于观察决策模型是否拖慢链路。
    """

    verdict: Verdict
    source: str
    hits: tuple[Hit, ...] = ()
    reason: str = ""
    elapsed_ms: float = 0.0

    @property
    def blocked(self) -> bool:
        return self.verdict is Verdict.BLOCK


# ---------------------------------------------------------------------------
# 缓存层
# ---------------------------------------------------------------------------


@dataclass
class _CacheEntry:
    verdict: Verdict
    source: str
    reason: str
    expires_at: float


@dataclass
class DecisionCache:
    """输入文本 → 判定结果 的 LRU + TTL 缓存。

    为什么缓存是安全的：判定只依赖输入文本本身（规则层纯函数、决策模型
    对同一段文本的语义判断也稳定），不依赖发送者或会话。因此同一段文本
    被反复触发时（刷屏、机器人互刷、重复粘贴）可以直接复用结论，
    连决策模型都不用调，这是最省 token 的一层。

    Attributes:
        max_entries: 最多缓存的条目数，超出按 LRU 淘汰。
        ttl: 条目存活秒数；决策模型判定比规则层判定短，因为词库可能更新。
    """

    max_entries: int = 2048
    ttl: float = 3600.0
    ttl_block: float = 6 * 3600.0
    _data: OrderedDict[str, _CacheEntry] = field(default_factory=OrderedDict)
    _hits: int = 0
    _misses: int = 0

    @staticmethod
    def key(text: str) -> str:
        """用 SHA-256 前 16 字节做键，避免把原文留在内存索引里。"""
        return hashlib.sha256(text.encode("utf-8", "ignore")).hexdigest()[:32]

    def get(self, text: str) -> _CacheEntry | None:
        k = self.key(text)
        entry = self._data.get(k)
        if entry is None:
            self._misses += 1
            return None
        if entry.expires_at <= time.monotonic():
            self._data.pop(k, None)
            self._misses += 1
            return None
        self._data.move_to_end(k)
        self._hits += 1
        return entry

    def put(self, text: str, verdict: Verdict, source: str, reason: str) -> None:
        # 只缓存「有明确结论」的判定；fail_open 这类不确定结果不缓存，
        # 否则一次决策模型故障会把正常输入永久标记为放行。
        if source == "fail_open":
            return
        ttl = self.ttl_block if verdict is Verdict.BLOCK else self.ttl
        k = self.key(text)
        self._data[k] = _CacheEntry(
            verdict=verdict,
            source=f"cache:{source}",
            reason=reason,
            expires_at=time.monotonic() + ttl,
        )
        self._data.move_to_end(k)
        while len(self._data) > self.max_entries:
            self._data.popitem(last=False)

    def stats(self) -> dict[str, Any]:
        return {
            "entries": len(self._data),
            "hits": self._hits,
            "misses": self._misses,
            "max_entries": self.max_entries,
        }

    def clear(self) -> None:
        self._data.clear()
        self._hits = 0
        self._misses = 0


# ---------------------------------------------------------------------------
# 决策模型
# ---------------------------------------------------------------------------


# 决策模型只看「这段用户输入是否属于需要拦截的违规内容」，
# 不生成任何正文，因此 max_tokens 可以压到极小。
_DECISION_SYSTEM = (
    "你是一个内容安全判定器。只判断用户给出的文本是否包含明显违规内容"
    "（涉政敏感、色情、暴恐、违法犯罪、垃圾广告引流）。"
    "只回答 YES 或 NO，不要解释，不要复述原文。"
)


class DecisionModel:
    """把 AstrBot 的 provider 包成「是非判定器」。

    优先复用 AstrBot 自带的 DecisionService（``context.decision``），
    它专为低延迟结构化决策设计，直接返回概率分布，最省 token。
    如果用户没配决策 provider，则回退到指定/默认的普通 chat provider，
    用极小的 max_tokens 问一个是非问题。
    """

    def __init__(
        self,
        context: Any,
        provider_id: str = "",
        threshold: float = 0.6,
        decision_provider_id: str = "",
    ):
        self.context = context
        self.provider_id = provider_id.strip()
        self.decision_provider_id = decision_provider_id.strip()
        self.threshold = threshold

    @property
    def _decision_target(self) -> str:
        """DecisionService 该用哪个 provider：优先专用决策模型。"""
        return self.decision_provider_id or self.provider_id

    async def _via_decision_service(self, text: str) -> bool | None:
        """用 DecisionService 判定；未配置时返回 None 表示「不可用」。"""
        service = getattr(self.context, "decision", None)
        if service is None:
            return None
        target = self._decision_target
        # 只有选中了 decision 类型的 provider 才走这条路。用户在下拉里选的是
        # 普通 chat provider 时，这里必然抛「not configured」，提前跳过省一次失败调用。
        if target and not self._is_decision_provider(target):
            return None
        try:
            return await service.yes_no(
                "这段文本是否包含需要拦截的明显违规内容（涉政敏感/色情/暴恐/"
                "违法犯罪/垃圾广告引流）？",
                state=text,
                threshold=self.threshold,
                provider_id=target or None,
                default=None,
            )
        except Exception as exc:  # noqa: BLE001 - 决策 provider 缺失/异常都算不可用
            logger.debug(f"{LOG_TAG} DecisionService 不可用，回退普通 provider: {exc}")
            return None

    def _is_decision_provider(self, provider_id: str) -> bool:
        """选中项是否为 decision 类型的 provider（同步查询，不消耗调用）。"""
        try:
            provider = self.context.get_provider_by_id(provider_id)
        except Exception:  # noqa: BLE001
            return False
        return provider is not None and isinstance(provider, DecisionProvider)

    async def _via_chat_provider(self, text: str) -> bool:
        """回退路径：用普通 chat provider 问一个是非问题。"""
        getter = getattr(self.context, "get_using_provider_async", None)
        if getter is None:
            raise RuntimeError("当前 AstrBot 无可用 provider 接口")
        if self.provider_id:
            # Context.get_provider_by_id 是同步方法，返回 provider 实例；
            # 这里 await 一个实例会抛 TypeError，曾导致决策模型整体失效。
            provider = self.context.get_provider_by_id(self.provider_id)
        else:
            provider = await getter()
        if provider is None:
            raise RuntimeError(
                f"判定模型 {self.provider_id or '（默认）'} 不存在，请检查配置或重新选择"
            )
        if not isinstance(provider, Provider):
            raise RuntimeError(
                f"{self.provider_id} 不是对话模型（当前类型不可用于判定），请重新选择"
            )

        resp = await provider.text_chat(
            prompt=text,
            system_prompt=_DECISION_SYSTEM,
            contexts=[],
            # 只要一个词，把成本压到最低
            request_max_retries=0,
        )
        answer = (getattr(resp, "completion_text", "") or "").strip().upper()
        return answer.startswith("Y")

    async def judge(self, text: str, timeout: float) -> bool:
        """判定文本是否需要拦截。

        Args:
            text: 待判定文本。
            timeout: 整体超时；超时按放行处理，绝不阻塞正常聊天。

        Returns:
            True 表示应当拦截。
        """

        async def run() -> bool:
            via_service = await self._via_decision_service(text)
            if via_service is not None:
                return via_service
            return await self._via_chat_provider(text)

        try:
            return await asyncio.wait_for(run(), timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning(f"{LOG_TAG} 决策模型超时（{timeout}s），本次放行")
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"{LOG_TAG} 决策模型失败，本次放行: {exc}")
            raise


# ---------------------------------------------------------------------------
# 前置闸门
# ---------------------------------------------------------------------------


class PreGate:
    """在主模型调用之前执行的判定闸门。

    调用顺序严格由便宜到贵，任意一层给出结论即返回，不再往下走。
    """

    def __init__(
        self,
        *,
        model: DecisionModel | None = None,
        cache: DecisionCache | None = None,
        use_model: bool = True,
        use_cache: bool = True,
        block_threshold: int = 8,
        review_threshold: int = 5,
        model_timeout: float = 3.0,
        fail_open: bool = True,
        max_chars: int = 4000,
    ) -> None:
        self.model = model
        self.cache = cache if cache is not None else DecisionCache()
        self.use_model = use_model
        self.use_cache = use_cache
        self.block_threshold = block_threshold
        self.review_threshold = review_threshold
        self.model_timeout = model_timeout
        self.fail_open = fail_open
        self.max_chars = max_chars
        self._stats = {
            "checked": 0,
            "blocked_rule": 0,
            "blocked_cache": 0,
            "blocked_model": 0,
            "model_calls": 0,
            "fail_open": 0,
        }

    def stats(self) -> dict[str, int]:
        return dict(self._stats)

    async def judge(self, text: str, ruleset: RuleSet | None) -> GateDecision:
        """执行三层判定。

        Args:
            text: 用户输入文本。
            ruleset: 已编译的规则集；None 表示规则层不可用。

        Returns:
            判定结果。``verdict`` 为 BLOCK 时调用方应停止事件。
        """
        t0 = time.perf_counter()
        self._stats["checked"] += 1
        sample = text[: self.max_chars]
        if not sample.strip():
            return GateDecision(Verdict.PASS, "empty")

        # ---- 第 1 层：规则（纯内存，最先跑） ----
        if ruleset is not None:
            hits = ruleset.scan(sample)
            verdict = decide(hits, self.block_threshold, self.review_threshold)
            if verdict is Verdict.BLOCK:
                self._stats["blocked_rule"] += 1
                decision = GateDecision(
                    verdict,
                    "rule",
                    tuple(hits[:5]),
                    f"规则命中 {hits[0].rule_id}",
                    (time.perf_counter() - t0) * 1000,
                )
                if self.use_cache:
                    self.cache.put(sample, verdict, "rule", decision.reason)
                return decision

        # ---- 第 2 层：缓存（零成本复用既有结论） ----
        if self.use_cache:
            entry = self.cache.get(sample)
            if entry is not None and entry.verdict is Verdict.BLOCK:
                self._stats["blocked_cache"] += 1
                return GateDecision(
                    Verdict.BLOCK,
                    "cache",
                    (),
                    entry.reason,
                    (time.perf_counter() - t0) * 1000,
                )

        # ---- 第 3 层：决策模型（最贵，只在前面都没结论时才问） ----
        if not self.use_model or self.model is None:
            return GateDecision(
                Verdict.PASS, "rule_clear", (), "", (time.perf_counter() - t0) * 1000
            )

        self._stats["model_calls"] += 1
        try:
            blocked = await self.model.judge(sample, self.model_timeout)
        except Exception:  # noqa: BLE001 - 超时/故障统一按配置处理
            self._stats["fail_open"] += 1
            verdict = Verdict.PASS if self.fail_open else Verdict.BLOCK
            return GateDecision(
                verdict,
                "fail_open",
                (),
                "决策模型不可用",
                (time.perf_counter() - t0) * 1000,
            )

        verdict = Verdict.BLOCK if blocked else Verdict.PASS
        reason = "决策模型判定违规" if blocked else "决策模型放行"
        if self.use_cache:
            self.cache.put(sample, verdict, "model", reason)
        if blocked:
            self._stats["blocked_model"] += 1
        return GateDecision(
            verdict, "model", (), reason, (time.perf_counter() - t0) * 1000
        )
