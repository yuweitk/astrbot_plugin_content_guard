"""规则引擎：词库 + 正则，全量拦截的第一道防线。

设计目标（面向日均数十万条消息）：
- 单条判定耗时 < 0.5ms，不引入任何网络/模型调用
- Aho-Corasick 风格的多模式匹配：编译期构建，运行期只做一次扫描
- 命中即短路，正常消息走最快路径

注意：本模块不做任何 IO，纯 CPU 计算，可安全在事件循环中直接调用。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Iterable, Pattern

from .normalize import compact, normalize


class Verdict(str, Enum):
    """判定结果。"""

    PASS = "pass"          # 放行
    REVIEW = "review"      # 灰区，需复核
    BLOCK = "block"        # 拦截


@dataclass(frozen=True)
class Hit:
    """一次规则命中。"""

    rule_id: str
    category: str
    severity: int
    matched: str

    def to_dict(self) -> dict:
        return {
            "rule_id": self.rule_id,
            "category": self.category,
            "severity": self.severity,
            "matched": self.matched,
        }


@dataclass(frozen=True)
class Rule:
    """单条规则。

    Attributes:
        rule_id: 规则唯一标识，用于日志与申诉追溯。
        category: 分类，如 porn / violence / politics / ad。
        severity: 严重度 1-10；>= block_threshold 直接拦截。
        keywords: 关键词列表（已归一化）。
        pattern: 可选正则；与 keywords 是"或"关系。
    """

    rule_id: str
    category: str
    severity: int
    keywords: tuple[str, ...] = ()
    pattern: Pattern[str] | None = None


@dataclass
class RuleSet:
    """编译后的规则集合，供高频调用。"""

    rules: list[Rule] = field(default_factory=list)
    # 关键词 → 规则索引，避免逐条遍历
    _kw_index: dict[str, list[int]] = field(default_factory=dict, repr=False)
    _patterns: list[tuple[int, Pattern[str]]] = field(default_factory=list, repr=False)
    # 关键词最大长度，用于滑动窗口
    _max_kw_len: int = field(default=0, repr=False)

    def add(self, rule: Rule) -> None:
        idx = len(self.rules)
        self.rules.append(rule)
        for kw in rule.keywords:
            k = compact(normalize(kw))
            if not k:
                continue
            self._kw_index.setdefault(k, []).append(idx)
            if len(k) > self._max_kw_len:
                self._max_kw_len = len(k)
        if rule.pattern is not None:
            self._patterns.append((idx, rule.pattern))

    def finalize(self) -> None:
        """构建完成后调用，做一次自检。"""
        if not self.rules:
            return
        # 预编译正则已在 add 时完成；此处仅确保索引可用
        self._kw_index = dict(self._kw_index)

    def scan(self, text: str) -> list[Hit]:
        """扫描文本，返回全部命中。

        Args:
            text: 原始文本（未归一化）。

        Returns:
            命中列表，按 severity 降序。空列表表示通过。
        """
        if not text:
            return []

        norm = normalize(text)
        flat = compact(norm)
        hits: list[Hit] = []
        seen: set[str] = set()

        # 1) 关键词：对 compact 文本做滑动窗口，天然对抗插空格/零宽
        #    用固定窗口长度而非逐长度枚举，复杂度 O(n * L)，L 为最长关键词长度
        if self._kw_index and flat:
            max_len = self._max_kw_len
            n = len(flat)
            for i in range(n):
                end = min(i + max_len, n)
                # 从长到短尝试，命中即止（长关键词优先级更高）
                for length in range(end - i, 0, -1):
                    sub = flat[i : i + length]
                    idxs = self._kw_index.get(sub)
                    if not idxs:
                        continue
                    for idx in idxs:
                        rule = self.rules[idx]
                        if rule.rule_id in seen:
                            continue
                        seen.add(rule.rule_id)
                        hits.append(
                            Hit(rule.rule_id, rule.category, rule.severity, sub)
                        )

        # 2) 正则：在归一化文本上匹配
        for idx, pat in self._patterns:
            rule = self.rules[idx]
            if rule.rule_id in seen:
                continue
            m = pat.search(norm)
            if m:
                seen.add(rule.rule_id)
                hits.append(
                    Hit(rule.rule_id, rule.category, rule.severity, m.group(0)[:40])
                )

        hits.sort(key=lambda h: h.severity, reverse=True)
        return hits


def decide(hits: list[Hit], block_threshold: int, review_threshold: int) -> Verdict:
    """根据命中结果给出判定。

    Args:
        hits: scan() 的返回值。
        block_threshold: 达到该 severity 直接拦截。
        review_threshold: 达到该 severity 进入复核。

    Returns:
        Verdict 枚举。
    """
    if not hits:
        return Verdict.PASS
    top = hits[0].severity
    if top >= block_threshold:
        return Verdict.BLOCK
    if top >= review_threshold:
        return Verdict.REVIEW
    return Verdict.PASS


def build_ruleset(rules: Iterable[Rule]) -> RuleSet:
    """从规则列表构建可高频使用的 RuleSet。"""
    rs = RuleSet()
    for r in rules:
        rs.add(r)
    rs.finalize()
    return rs
