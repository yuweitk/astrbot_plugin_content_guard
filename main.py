"""AstrBot 内容安全插件：前置输入拦截 + 输出审核双层防护。

## 为什么要前置拦截

只挂 ``on_decorating_result`` 有一个致命问题：那时模型已经把回复生成完，
token 已经花掉了。拦截只能省下「发出去」这一步，省不了钱。

因此本插件新增 ``on_llm_request`` 前置闸门。这个钩子在 ``build_main_agent``
内部、``create_native_runner`` 之前被派发；在这里停掉事件后，
``build_main_agent`` 返回 ``None``，本轮 turn 被标记为 ``skipped``，
**主模型根本不会收到请求**，token 消耗为 0。

## 三层漏斗（由便宜到贵，命中即止）

1. 规则层：纯内存词库 + 正则，单条 0.03-0.06ms，无 IO 无网络
2. 缓存层：同一段输入文本的判定结果，LRU + TTL，零成本复用
3. 决策模型：只对前两层无结论的输入调用，只问一个是非问题

## 输出侧仍然保留

``on_decorating_result`` 继续负责模型输出审核。即使输入放行，
模型仍可能生成违规内容，这一层是兜底。
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageEventResult, filter
from astrbot.api.message_components import Plain
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, register

from .core.lexicon import discover, resolve_dirs, signature
from .core.normalize import normalize
from .core.pregate import DecisionCache, DecisionModel, GateDecision, PreGate
from .core.rules_engine import Hit, Rule, RuleSet, Verdict, build_ruleset, decide
from .rules.builtin import builtin_rules

PLUGIN_NAME = "astrbot_plugin_content_guard"
LOG_TAG = "[ContentGuard]"


@register(
    PLUGIN_NAME,
    "yuweitk",
    "模型输出内容安全审核：词库+正则+可选本地模型分层防护",
    "1.0.0",
)
class ContentGuardPlugin(Star):
    """内容安全审核插件。"""

    def __init__(self, context: Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context)
        self.config = config if config is not None else AstrBotConfig({})
        self._ruleset: RuleSet | None = None
        self._sig: tuple = ()
        self._stats = {"checked": 0, "blocked": 0, "reviewed": 0}
        self._audit_path: Path | None = None
        self._gate: PreGate | None = None

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    async def initialize(self) -> None:
        self._reload_rules(force=True)
        if self._cfg_bool("audit.enabled", True):
            self._audit_path = self._resolve_audit_path()
        self._build_gate()
        gate = self._gate
        logger.info(
            f"{LOG_TAG} 已加载 | 规则 {len(self._ruleset.rules) if self._ruleset else 0} 组"
            f" | 拦截阈值 {self._cfg_int('thresholds.block', 8)}"
            f" | 前置拦截 {'开' if gate else '关'}"
            + (
                f"（决策模型 {'开' if gate.use_model else '关'}"
                f" / 缓存 {'开' if gate.use_cache else '关'}）"
                if gate
                else ""
            )
        )

    def _build_gate(self) -> None:
        """按配置构建前置闸门；关闭时置 None，完全不影响原输出审核。"""
        if not self._cfg_bool("pregate.enabled", True):
            self._gate = None
            return

        use_model = self._cfg_bool("pregate.model.enabled", True)
        model = None
        if use_model:
            model = DecisionModel(
                self.context,
                provider_id=str(self._cfg("pregate.model.provider_id", "") or ""),
                threshold=float(self._cfg("pregate.model.threshold", 0.6) or 0.6),
                decision_provider_id=str(
                    self._cfg("pregate.model.decision_provider_id", "") or ""
                ),
            )

        self._gate = PreGate(
            model=model,
            cache=DecisionCache(
                max_entries=self._cfg_int("pregate.cache.max_entries", 2048),
                ttl=float(self._cfg("pregate.cache.ttl", 3600) or 3600),
                ttl_block=float(self._cfg("pregate.cache.ttl_block", 21600) or 21600),
            ),
            use_model=use_model,
            use_cache=self._cfg_bool("pregate.cache.enabled", True),
            block_threshold=self._cfg_int("thresholds.block", 8),
            review_threshold=self._cfg_int("thresholds.review", 5),
            model_timeout=float(self._cfg("pregate.model.timeout", 3.0) or 3.0),
            fail_open=self._cfg_bool("pregate.model.fail_open", True),
        )


    def _cfg(self, dotted: str, default: Any = None) -> Any:
        """按 a.b.c 路径读取配置，缺失时回退默认值。"""
        node: Any = self.config
        for part in dotted.split("."):
            if isinstance(node, dict):
                node = node.get(part)
            else:
                node = getattr(node, part, None)
            if node is None:
                return default
        return node

    def _cfg_bool(self, dotted: str, default: bool) -> bool:
        v = self._cfg(dotted, default)
        return bool(v) if not isinstance(v, str) else v.strip().lower() in ("1", "true", "yes", "on")

    def _cfg_int(self, dotted: str, default: int) -> int:
        try:
            return int(self._cfg(dotted, default))
        except (TypeError, ValueError):
            return default

    def _resolve_audit_path(self) -> Path:
        raw = str(self._cfg("audit.path", "") or "").strip()
        if raw:
            p = Path(raw).expanduser()
        else:
            p = Path("data/content_guard_audit.jsonl")
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        return p

    # ------------------------------------------------------------------
    # 规则加载
    # ------------------------------------------------------------------

    def _reload_rules(self, force: bool = False) -> None:
        """构建规则集；词库有变化时才重建。"""
        extra = self._cfg("lexicon.extra_dirs", []) or []
        dirs = resolve_dirs(extra if isinstance(extra, list) else [extra])
        sig = signature(dirs)
        if not force and sig == self._sig and self._ruleset is not None:
            return

        t0 = time.perf_counter()
        rs = RuleSet()

        # 1) 内置结构性规则（正则等）
        for r in builtin_rules():
            rs.add(r)

        # 2) 词库
        total_words = 0
        for lf in discover(dirs):
            rs.add(
                Rule(
                    rule_id=f"lexicon.{lf.category}.{lf.path.stem}",
                    category=lf.category,
                    severity=lf.severity,
                    keywords=lf.words,
                )
            )
            total_words += len(lf.words)

        # 3) 用户自定义追加词（配置项）
        for item in self._cfg("lexicon.extra_words", []) or []:
            if not isinstance(item, dict):
                continue
            words = item.get("words") or []
            if isinstance(words, str):
                words = [w for w in words.splitlines() if w.strip()]
            if not words:
                continue
            rs.add(
                Rule(
                    rule_id=f"custom.{item.get('name', 'extra')}",
                    category=str(item.get("category", "other")),
                    severity=int(item.get("severity", 8)),
                    keywords=tuple(str(w).strip() for w in words if str(w).strip()),
                )
            )

        rs.finalize()
        self._ruleset = rs
        self._sig = sig
        logger.info(
            f"{LOG_TAG} 规则已重建 | {len(rs.rules)} 组 / {total_words} 词条"
            f" | 耗时 {(time.perf_counter() - t0) * 1000:.0f}ms"
        )

    # ------------------------------------------------------------------
    # 核心审核
    # ------------------------------------------------------------------

    def _collect_text(self, result: MessageEventResult) -> str:
        """从结果链中提取所有 Plain 文本。"""
        parts: list[str] = []
        for comp in result.chain or []:
            if isinstance(comp, Plain):
                parts.append(comp.text or "")
        return "\n".join(parts)

    def _rewrite(self, result: MessageEventResult, hits: list[Hit]) -> None:
        """把文本组件替换为安全提示，保留非文本组件（图片等）。"""
        template = str(
            self._cfg(
                "messages.blocked",
                "（该回复未通过内容安全检查，已被拦截）",
            )
        )
        new_chain = []
        replaced = False
        for comp in result.chain or []:
            if isinstance(comp, Plain):
                if not replaced:
                    new_chain.append(Plain(template))
                    replaced = True
                # 后续文本组件直接丢弃
                continue
            new_chain.append(comp)
        if not replaced:
            new_chain.append(Plain(template))
        result.chain = new_chain
        result.use_t2i_ = False

    async def _audit(self, event: AstrMessageEvent, verdict: Verdict, hits: list[Hit], text: str) -> None:
        """写审计记录；失败不影响主流程。"""
        if self._audit_path is None:
            return
        if verdict is Verdict.PASS and not self._cfg_bool("audit.log_pass", False):
            return
        rec = {
            "ts": int(time.time()),
            "umo": event.unified_msg_origin,
            "sender": event.get_sender_id(),
            "verdict": verdict.value,
            "hits": [h.to_dict() for h in hits[:5]],
            # 只存归一化后的片段，避免原文落盘带来的二次泄露风险
            "excerpt": normalize(text)[:200],
        }
        try:
            line = json.dumps(rec, ensure_ascii=False)
            await asyncio.to_thread(self._append_line, line)
        except Exception as e:
            logger.debug(f"{LOG_TAG} 审计写入失败: {e}")

    def _append_line(self, line: str) -> None:
        assert self._audit_path is not None
        with self._audit_path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    # ------------------------------------------------------------------
    # 前置拦截：主模型调用之前
    # ------------------------------------------------------------------

    @filter.on_llm_request(priority=1)
    async def on_llm_request(
        self, event: AstrMessageEvent, req: ProviderRequest
    ) -> None:
        """在主模型被请求之前做判定，命中即停止事件。

        这是本插件省钱的关键。钩子在 ``build_main_agent`` 内部、
        ``create_native_runner`` 之前被派发；在此停止事件后，
        ``build_main_agent`` 返回 None，本轮 turn 变为 ``skipped``，
        主模型完全不会收到请求。

        判定顺序由便宜到贵：规则 → 缓存 → 决策模型，命中即止。
        """
        gate = self._gate
        if gate is None:
            return

        text = req.prompt or ""
        if not text.strip():
            return

        self._reload_rules(force=False)

        decision = await gate.judge(text, self._ruleset)
        if decision.verdict is not Verdict.BLOCK:
            return

        logger.warning(
            f"{LOG_TAG} 前置拦截（{decision.source}） | {event.unified_msg_origin}"
            f" | {decision.reason} | 耗时 {decision.elapsed_ms:.2f}ms | 未调用主模型"
        )
        await self._audit_gate(event, decision, text)

        # 默认静默丢弃：不回任何提示，只留后台日志与审计记录。
        # 需要用户可见反馈时把 pregate.notify 打开即可。
        event.clear_result()
        if self._cfg_bool("pregate.notify", False):
            notice = str(
                self._cfg(
                    "messages.pregate_blocked",
                    "（该消息未通过内容安全检查，已拦截，未消耗模型额度）",
                )
            )
            event.set_result(MessageEventResult().message(notice))
        event.should_call_llm(False)
        event.stop_event()

    async def _audit_gate(
        self, event: AstrMessageEvent, decision: GateDecision, text: str
    ) -> None:
        """前置拦截的审计记录。"""
        if self._audit_path is None:
            return
        rec = {
            "ts": int(time.time()),
            "umo": event.unified_msg_origin,
            "sender": event.get_sender_id(),
            "stage": "pregate",
            "verdict": decision.verdict.value,
            "source": decision.source,
            "reason": decision.reason,
            "elapsed_ms": round(decision.elapsed_ms, 3),
            "hits": [h.to_dict() for h in decision.hits[:5]],
            "excerpt": normalize(text)[:200],
        }
        try:
            line = json.dumps(rec, ensure_ascii=False)
            await asyncio.to_thread(self._append_line, line)
        except Exception as e:
            logger.debug(f"{LOG_TAG} 审计写入失败: {e}")

    # ------------------------------------------------------------------
    # 输出审核：模型回复发出之前
    # ------------------------------------------------------------------

    @filter.on_decorating_result(priority=5)
    async def on_decorating_result(self, event: AstrMessageEvent) -> None:
        """消息发出前的最后一道关卡。"""
        if not self._cfg_bool("enabled", True):
            return

        result = event.get_result()
        if result is None:
            return

        text = self._collect_text(result)
        if not text.strip():
            return

        self._reload_rules(force=False)
        if self._ruleset is None:
            return

        self._stats["checked"] += 1

        block_th = self._cfg_int("thresholds.block", 8)
        review_th = self._cfg_int("thresholds.review", 5)

        hits = self._ruleset.scan(text)
        verdict = decide(hits, block_th, review_th)

        if verdict is Verdict.BLOCK:
            self._stats["blocked"] += 1
            logger.warning(
                f"{LOG_TAG} 拦截 | {event.unified_msg_origin} | "
                f"{[h.rule_id for h in hits[:3]]}"
            )
            await self._audit(event, verdict, hits, text)
            if self._cfg_bool("actions.block_replace", True):
                self._rewrite(result, hits)
            else:
                event.clear_result()
                event.should_call_llm(False)
            return

        if verdict is Verdict.REVIEW:
            self._stats["reviewed"] += 1
            logger.info(
                f"{LOG_TAG} 灰区 | {event.unified_msg_origin} | "
                f"{[h.rule_id for h in hits[:3]]}"
            )
            await self._audit(event, verdict, hits, text)
            if self._cfg_bool("actions.review_block", False):
                self._rewrite(result, hits)
            return

        await self._audit(event, verdict, hits, text)

    # ------------------------------------------------------------------
    # 管理指令
    # ------------------------------------------------------------------

    @filter.command("内容审核状态")
    async def cmd_status(self, event: AstrMessageEvent):
        """查看审核统计。"""
        rs = self._ruleset
        lines = [
            "【内容安全审核】",
            f"规则组：{len(rs.rules) if rs else 0}",
            f"词条索引：{len(rs._kw_index) if rs else 0}",
            f"拦截阈值：{self._cfg_int('thresholds.block', 8)}",
            f"复核阈值：{self._cfg_int('thresholds.review', 5)}",
        ]
        gate = self._gate
        if gate is not None:
            g = gate.stats()
            c = gate.cache.stats()
            saved = g["blocked_rule"] + g["blocked_cache"] + g["blocked_model"]
            lines += [
                "",
                "【前置拦截 · 未消耗主模型额度】",
                f"检查：{g['checked']}",
                f"规则命中：{g['blocked_rule']}",
                f"缓存命中：{g['blocked_cache']}",
                f"决策模型：{g['blocked_model']}（调用 {g['model_calls']} 次）",
                f"合计省下主模型调用：{saved}",
                f"缓存条目：{c['entries']}/{c['max_entries']}"
                f"（命中 {c['hits']} / 未命中 {c['misses']}）",
            ]
            if g["fail_open"]:
                lines.append(f"决策模型不可用放行：{g['fail_open']}")
        else:
            lines.append("\n前置拦截：已关闭")

        lines += [
            "",
            "【输出审核】",
            f"累计检查：{self._stats['checked']}",
            f"拦截：{self._stats['blocked']}",
            f"灰区：{self._stats['reviewed']}",
        ]
        yield event.plain_result("\n".join(lines))

    @filter.command("内容审核重载")
    async def cmd_reload(self, event: AstrMessageEvent):
        """重新加载词库，并清空前置判定缓存。"""
        self._reload_rules(force=True)
        self._build_gate()
        if self._gate is not None:
            self._gate.cache.clear()
        rs = self._ruleset
        yield event.plain_result(
            f"已重载：{len(rs.rules) if rs else 0} 组规则，"
            f"{len(rs._kw_index) if rs else 0} 个词条索引"
            f"，前置缓存已清空"
        )
