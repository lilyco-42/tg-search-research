"""共享分词：索引侧、查询侧、df 统计侧必须用同一套，否则召回对不上。

中文：1-gram + 2-gram（实测既能覆盖「游戏」这类两字词，也能覆盖「游」单字）
ASCII：整串小写，同时保留 2-gram 以支持子串（apk → ap, pk）

这个模块不依赖 tantivy，方便在纯 sqlite 环境复用。
"""

from __future__ import annotations

import re

CJK = "\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff"
_RUN = re.compile(rf"[{CJK}]+|[A-Za-z0-9_.\-/]+")
# 停用词：对中文召回影响很小，但能显著缩小 df 统计和排序噪声
STOP_ZH = {
    "的", "了", "是", "在", "和", "有", "我", "你", "他", "这", "那",
    "个", "们", "就", "都", "也", "很", "到", "说", "要", "去", "会",
    "着", "看", "好", "自", "己", "上", "下", "不", "为", "以", "与",
}
STOP_EN = {
    "the", "a", "an", "and", "or", "of", "to", "in", "is", "for",
    "on", "at", "by", "with", "this", "that", "it", "as", "be",
}


def runs(text: str) -> list[str]:
    """切成 CJK 串 / ASCII 串，小写。"""
    return [m.group(0).lower() for m in _RUN.finditer(text or "")]


def grams(text: str, lo: int = 1, hi: int = 2) -> list[str]:
    """n-gram。索引与查询必须调同一个，参数也必须一致。"""
    out: list[str] = []
    for run in runs(text):
        n = len(run)
        for g in range(lo, min(hi, n) + 1):
            for i in range(n - g + 1):
                out.append(run[i:i + g])
    return out


def uniq(items) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for x in items:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


def terms(text: str, *, drop_stop: bool = True) -> list[str]:
    """用于 df 统计的「词」：尽力取有意义的单位。

    中文取 2-gram（比 1-gram 更有区分度），单字成词时保留单字；
    ASCII 取整串。这是 df/IDF 的统计口径，不用来建召回索引。
    """
    out: list[str] = []
    for run in runs(text):
        if re.fullmatch(rf"[{CJK}]+", run):
            if len(run) == 1:
                if not (drop_stop and run in STOP_ZH):
                    out.append(run)
            else:
                for i in range(len(run) - 1):
                    g = run[i:i + 2]
                    if drop_stop and (g[0] in STOP_ZH and g[1] in STOP_ZH):
                        continue
                    out.append(g)
        else:
            if len(run) >= 2 and not (drop_stop and run in STOP_EN):
                out.append(run)
            elif len(run) == 1 and not drop_stop:
                out.append(run)
    return uniq(out)
