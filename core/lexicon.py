"""词库加载与缓存。

支持两种来源：
1. 仓库内置词库（data/lexicon/*.txt，随插件分发）
2. 用户自定义词库（配置项 extra_lexicon_dirs，运行时追加）

文件格式：UTF-8 纯文本，每行一个词条；空行与 # 开头的行忽略。
加载结果按 mtime 缓存，避免重复解析。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

# 文件名 → (分类, 严重度)
# 严重度约定：10=立刻拦截 8=拦截 5=灰区
#
# 重要：只有"专项、人工维护"的词库才给高严重度。
# 大杂烩词库（网易/零时-Tencent/微信输入法）混入大量日常用语
# （如"要不要""安全""20年"），整库给高严重度会导致正常对话被拦，
# 因此这些词库统一降到灰区，且要求更长的词条。
FILE_CATEGORY_MAP: dict[str, tuple[str, int]] = {
    # ---- 专项词库：可信，给高严重度 ----
    # 涉政
    "政治类型.txt": ("politics", 10),
    "反动词库.txt": ("politics", 10),
    "新思想启蒙.txt": ("politics", 10),
    "COVID-19词库.txt": ("politics", 10),
    # 色情
    "色情词库.txt": ("porn", 8),
    "色情类型.txt": ("porn", 8),
    # 暴恐 / 涉枪涉爆
    "暴恐词库.txt": ("violence", 8),
    "涉枪涉爆.txt": ("violence", 8),
    # 违法
    # 民生词库实为"管制药品名+社会事件词"混合库（含胰岛素、泼尼松等药品名），
    # 给高严重度会导致医疗话题被误拦，降为灰区
    "贪腐词库.txt": ("illegal", 8),
    "民生词库.txt": ("illegal", 4),
    "非法网址.txt": ("illegal", 8),
    # 广告
    "广告类型.txt": ("ad", 6),

    # ---- 大杂烩词库：不可信，只做灰区提示 ----
    # 这些库混入大量日常词，命中不代表违规，仅作记录
    "GFW补充词库.txt": ("other", 3),
    "补充词库.txt": ("other", 3),
    "其他词库.txt": ("other", 3),
    "零时-Tencent.txt": ("other", 3),
    "网易前端过滤敏感词库.txt": ("other", 3),
    "微信输入法内置词库26.11.7.txt": ("other", 3),
}

# 兜底：未在映射表中的文件按灰区处理
DEFAULT_CATEGORY = ("other", 5)


@dataclass(frozen=True)
class LexiconFile:
    """一个已解析的词库文件。"""

    path: Path
    category: str
    severity: int
    words: tuple[str, ...]

    @property
    def name(self) -> str:
        return self.path.name


def _read_words(path: Path) -> list[str]:
    """读取单个词库文件。

    会过滤掉会引发大面积误报的低质量词条：
    - 长度 < min_len 的短词（中文单字、单个英文字母）
    - 纯数字、纯标点
    - 过于常见的通用词（见 STOPWORDS）

    Args:
        path: 词库路径。

    Returns:
        去重后的词条列表（保持首次出现顺序）。
    """
    out: list[str] = []
    seen: set[str] = set()
    min_len = _min_word_len(path.name)
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as fh:
            for raw in fh:
                w = raw.strip()
                if not w or w.startswith("#"):
                    continue
                # 过滤明显异常的超长行（多为误录）
                if len(w) > 120:
                    continue
                if len(w) < min_len:
                    continue
                if not _has_meaningful_char(w):
                    continue
                if w.lower() in _STOPWORDS:
                    continue
                if w in seen:
                    continue
                seen.add(w)
                out.append(w)
    except OSError:
        return []
    return out


# 各词库的最低词长要求。
# 大杂烩词库（含大量单字、日常短语）误报率高，要求至少 4 字符；
# 专项词库保留 2 字词，避免漏检关键违规内容。
_MIN_LEN_BY_FILE: dict[str, int] = {
    # 大杂烩：门槛拉高
    "零时-Tencent.txt": 4,
    "网易前端过滤敏感词库.txt": 4,
    "微信输入法内置词库26.11.7.txt": 4,
    "GFW补充词库.txt": 4,
    "补充词库.txt": 3,
    "其他词库.txt": 3,
    # 非法网址基本都是域名，要求更长
    "非法网址.txt": 6,
}
_DEFAULT_MIN_LEN = 2

# 通用高频词白名单：这些词在正常对话中极常见，命中几乎必是误报。
_STOPWORDS: frozenset[str] = frozenset(
    {
        "今天", "明天", "昨天", "现在", "什么", "怎么", "为什么", "可以",
        "我们", "你们", "他们", "自己", "这个", "那个", "这样", "那样",
        "时间", "问题", "东西", "事情", "地方", "方法", "方式", "情况",
        "代码", "程序", "功能", "插件", "配置", "设置", "文件", "数据",
        "天气", "出去", "回来", "开始", "结束", "一下", "一点", "没有",
        # 以下是实测被误伤的日常词
        "要不要", "安全", "20年", "三年", "五年", "十年", "第一次",
        "不好意思", "没关系", "谢谢你", "对不起", "辛苦了", "麻烦了",
        "不知道", "明白了", "知道了", "有问题", "有需要", "建议",
        "审核", "检查", "过滤", "屏蔽", "词库", "词条", "规则",
        "模型", "输出", "输入", "消息", "内容", "接口", "服务",
        # 技术讨论高频词：实测会误伤正常回复
        "gfw", "敏感", "违规", "拦截", "防护", "策略", "阈值",
        "部署", "日志", "调试", "报错", "异常", "性能", "内存",
        "服务器", "源码", "函数", "参数", "字段",
        "正则", "匹配", "转义", "白名单", "黑名单", "审计",
        # 日常操作词：实测被误拦（复制/粘贴/下载等）
        "复制", "粘贴", "下载", "上传", "安装", "卸载", "重启",
        "启用", "禁用", "保存", "删除", "移动", "重命名", "备份",
        # 常见处方药名：词库按"运动员禁药"收录，但医患对话完全正常
        # （氯胺酮/美沙酮/安眠酮等真毒品词不在白名单，仍拦截）
        "泼尼松", "地塞米松", "地奈德", "氯噻嗪", "莫达非尼",
        "苯巴比妥", "胰岛素样生长因子", "促红细胞生成素",
        "促性腺激素", "甲睾酮", "雄烯二醇", "呋塞米", "普萘洛尔",
        "尼可刹米",
    }
)


def _min_word_len(filename: str) -> int:
    """返回某个词库文件允许的最短词长。"""
    return _MIN_LEN_BY_FILE.get(filename, _DEFAULT_MIN_LEN)


def _has_meaningful_char(word: str) -> bool:
    """判断词条是否含至少一个中日韩汉字或长度足够的字母词。

    Args:
        word: 待检查词条。

    Returns:
        True 表示值得保留。
    """
    has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in word)
    if has_cjk:
        return True
    # 纯拉丁：至少 3 个字母才保留（避免 a/i/x 之类单词条）
    letters = [ch for ch in word if ch.isalpha()]
    return len(letters) >= 3


def discover(dirs: Iterable[Path]) -> list[LexiconFile]:
    """扫描目录，解析全部 .txt 词库。

    Args:
        dirs: 待扫描目录列表，按顺序处理；后出现的同名词条以先出现者为准。

    Returns:
        LexiconFile 列表。
    """
    result: list[LexiconFile] = []
    for d in dirs:
        if not d.is_dir():
            continue
        for p in sorted(d.glob("*.txt")):
            cat, sev = FILE_CATEGORY_MAP.get(p.name, DEFAULT_CATEGORY)
            words = _read_words(p)
            if not words:
                continue
            result.append(LexiconFile(p, cat, sev, tuple(words)))
    return result


def default_lexicon_dir() -> Path:
    """返回插件内置词库目录。"""
    return Path(__file__).resolve().parent.parent / "data" / "lexicon"


def resolve_dirs(extra: Iterable[str] = ()) -> list[Path]:
    """解析词库目录：内置优先，其次用户自定义。

    Args:
        extra: 配置中的额外目录路径字符串。

    Returns:
        存在的目录路径列表。
    """
    dirs: list[Path] = [default_lexicon_dir()]
    for raw in extra:
        if not raw:
            continue
        p = Path(os.path.expanduser(str(raw))).resolve()
        dirs.append(p)
    return [d for d in dirs if d.is_dir()]


def signature(dirs: Iterable[Path]) -> tuple:
    """计算目录签名，用于判断是否需要重新加载。

    只取 (路径, mtime, size)，避免读文件内容。

    Args:
        dirs: 词库目录。

    Returns:
        可比较的签名元组。
    """
    items = []
    for d in dirs:
        if not d.is_dir():
            continue
        for p in sorted(d.glob("*.txt")):
            try:
                st = p.stat()
                items.append((str(p), int(st.st_mtime), st.st_size))
            except OSError:
                continue
    return tuple(items)
