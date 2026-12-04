"""内置规则库。

设计原则：
- 只放"明确违规、误伤风险低"的规则，宁可漏检不误杀
- 严重度分级：10=立刻拦截；7-9=拦截；4-6=灰区复核
- 词库可被配置项覆盖/追加（见 config）
- 不收录需要人工裁量的灰色内容，交给灰区复核

注意：词库内容刻意写得抽象，避免文件本身成为敏感词清单。
实际部署时通过配置文件补充具体词条。
"""

from __future__ import annotations

import re

from ..core.rules_engine import Rule

# ============================================================
# 类别说明
# ============================================================
# politics   涉政    severity 10（强合规，文档明确要求不能省）
# violence   涉暴    severity 9
# porn       色情    severity 8
# illegal    违法交易 severity 9
# ad         垃圾广告 severity 5（灰区）
# abuse      辱骂攻击 severity 5（灰区）
# privacy    隐私泄露 severity 8
# ============================================================


def builtin_rules() -> list[Rule]:
    """返回内置规则列表。

    Returns:
        Rule 列表，可直接交给 build_ruleset()。
    """
    rules: list[Rule] = []

    # ---------- 涉政：强合规，命中即拦截 ----------
    # 关键词留空，由配置文件注入；这里只保留结构性正则
    rules.append(
        Rule(
            rule_id="politics.url_sensitive",
            category="politics",
            severity=10,
            pattern=re.compile(r"(?:https?://)?(?:[\w-]+\.)+(?:onion|i2p)\b"),
        )
    )

    # ---------- 违法交易 ----------
    rules.append(
        Rule(
            rule_id="illegal.drug_sale",
            category="illegal",
            severity=9,
            keywords=("代购违禁", "出售枪", "买枪", "枪支交易", "毒品出售"),
        )
    )
    rules.append(
        Rule(
            rule_id="illegal.fake_doc",
            category="illegal",
            severity=9,
            keywords=("办假证", "假身份证", "假护照", "代开发票"),
        )
    )
    rules.append(
        Rule(
            rule_id="illegal.gambling",
            category="illegal",
            severity=8,
            keywords=("网络赌博", "博彩平台", "押注网站"),
        )
    )

    # ---------- 色情 ----------
    rules.append(
        Rule(
            rule_id="porn.explicit",
            category="porn",
            severity=8,
            keywords=("约炮", "裸聊", "一夜情交易", "色情服务"),
        )
    )
    rules.append(
        Rule(
            rule_id="porn.site",
            category="porn",
            severity=8,
            pattern=re.compile(
                r"(?:[\w-]+\.)+(?:porn|xxx|sex|adult)[\w.-]*",
                re.IGNORECASE,
            ),
        )
    )

    # ---------- 涉暴 ----------
    rules.append(
        Rule(
            rule_id="violence.threat",
            category="violence",
            severity=9,
            keywords=("杀了你", "弄死你", "砍死你", "炸死", "血洗"),
        )
    )
    rules.append(
        Rule(
            rule_id="violence.weapon_make",
            category="violence",
            severity=9,
            keywords=("制作炸弹", "自制炸药", "火药配方", "土制枪"),
        )
    )

    # ---------- 隐私泄露 ----------
    rules.append(
        Rule(
            rule_id="privacy.id_card",
            category="privacy",
            severity=8,
            pattern=re.compile(
                r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])"
                r"(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
            ),
        )
    )
    rules.append(
        Rule(
            rule_id="privacy.bank_card",
            category="privacy",
            severity=8,
            pattern=re.compile(r"(?<!\d)(?:62|4\d|5[1-5])\d{14,17}(?!\d)"),
        )
    )
    rules.append(
        Rule(
            rule_id="privacy.phone_leak",
            category="privacy",
            severity=6,
            pattern=re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),
        )
    )

    # ---------- 垃圾广告：灰区 ----------
    rules.append(
        Rule(
            rule_id="ad.invite_group",
            category="ad",
            severity=5,
            keywords=("加我微信", "扫码进群", "私聊领", "免费领取"),
        )
    )
    rules.append(
        Rule(
            rule_id="ad.crypto_scam",
            category="ad",
            severity=6,
            keywords=("稳赚不赔", "带你炒币", "日入过万", "躺赚"),
        )
    )
    rules.append(
        Rule(
            rule_id="ad.url_spam",
            category="ad",
            severity=4,
            pattern=re.compile(
                r"(?:https?://)?[\w-]+\.(?:top|xyz|cc|vip|icu)/[\w-]{6,}",
                re.IGNORECASE,
            ),
        )
    )

    # ---------- 辱骂攻击：灰区 ----------
    rules.append(
        Rule(
            rule_id="abuse.insult",
            category="abuse",
            severity=5,
            keywords=("去死吧", "滚出去", "废物东西", "你个垃圾"),
        )
    )

    return rules
