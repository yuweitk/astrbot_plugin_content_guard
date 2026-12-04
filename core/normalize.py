"""文本归一化。

审核前置步骤：攻击者常用同音字、全角、零宽字符、形近字绕过关键词匹配。
归一化后再匹配，能显著提升召回率。
"""

from __future__ import annotations

import re
import unicodedata

# 零宽字符 / 方向控制符，用于切断关键词
_INVISIBLE = re.compile(
    "[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff\u00ad]"
)
# 连续空白压缩
_SPACES = re.compile(r"[\s\u3000]+")

# 常见同音/形近字映射（保守，只做高频替换，避免误伤正常语义）
_HOMOPHONE = {
    "０": "0", "１": "1", "２": "2", "３": "3", "４": "4",
    "５": "5", "６": "6", "７": "7", "８": "8", "９": "9",
    "ａ": "a", "ｂ": "b", "ｃ": "c", "ｄ": "d", "ｅ": "e",
}

# 形近字归一（把常见变体折回标准字形）
_CONFUSABLE = {
    "囗": "口", "⼝": "口", "〇": "0", "○": "0",
    "巳": "已", "己": "已",
}

# 简繁常见字归一（只收审核高频字，不做全量转换）
_TRAD_TO_SIMP = {
    "黃": "黄", "賭": "赌", "槍": "枪", "藥": "药", "毒": "毒",
    "賣": "卖", "買": "买", "錢": "钱", "騙": "骗", "殺": "杀",
    "屍": "尸", "綁": "绑", "強": "强", "姦": "奸", "淫": "淫",
}


def normalize(text: str) -> str:
    """归一化文本用于规则匹配。

    依次执行：Unicode NFKC → 去零宽 → 形近/同音归一 → 小写 → 压缩空白。

    Args:
        text: 原始文本。

    Returns:
        归一化后的文本，用于匹配；不应用于展示。
    """
    if not text:
        return ""

    # NFKC 把全角字母数字、兼容字符折叠为标准形式
    out = unicodedata.normalize("NFKC", text)
    out = _INVISIBLE.sub("", out)

    # 形近字与简繁归一
    for src, dst in _CONFUSABLE.items():
        out = out.replace(src, dst)
    for src, dst in _TRAD_TO_SIMP.items():
        out = out.replace(src, dst)

    out = out.lower()
    out = _SPACES.sub(" ", out)
    return out.strip()


def compact(text: str) -> str:
    """移除全部空白，用于对抗「插空格断词」的绕过手法。

    Args:
        text: 已归一化文本。

    Returns:
        去掉所有空白字符的文本。
    """
    return re.sub(r"\s+", "", text)
