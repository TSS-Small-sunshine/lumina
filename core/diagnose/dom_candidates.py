"""DOM 候选导出（纯函数）：class 频次 top N + 关键字 class 的 CSS 路径。

用途：真机探测拿不到目录时，人工定选择器需要「页面里到底有哪些 class」。
``tools/probe_catalog.py`` 会把结果写成 ``dom_candidates.json``：

* ``top_classes``：出现频次最高的 class（默认 top 80），一眼看出主干结构；
* ``keyword_classes``：class 名里带 chapter / lesson / item / study / video / section 的，
  附带最多 3 条祖先链 CSS 路径，方便直接照着写选择器；
* ``source``：这份候选来自哪个页面/哪一帧（课程页拿不到时明确标 homepage-fallback）。

实现只做一次流式扫描（``HTMLParser``），不建整棵树：1 MB 的首页 HTML 也能秒级完成。
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from html.parser import HTMLParser
from typing import Any, Final

from core.diagnose.snapshot import redact_url

__all__ = [
    "DEFAULT_KEYWORDS",
    "DEFAULT_PATH_LIMIT",
    "DEFAULT_TOP_LIMIT",
    "ClassStat",
    "ClassStats",
    "build_dom_candidates_document",
    "collect_class_stats",
]

#: 人工定选择器时最关心的 class 关键字（小写子串匹配）。
DEFAULT_KEYWORDS: Final = ("chapter", "lesson", "item", "study", "video", "section")
#: 频次榜默认长度（任务要求 top 80）。
DEFAULT_TOP_LIMIT: Final = 80
#: 每个关键字 class 最多保留几条 CSS 路径。
DEFAULT_PATH_LIMIT: Final = 3

_VOID_TAGS: Final = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)
#: Vue scoped CSS 的 data-v-xxxx 不是语义 class，统计时剔除。
_SCOPED_CLASS_RE: Final = re.compile(r"^data-v-[0-9a-f]+$", re.IGNORECASE)
#: 路径里最多保留几层祖先（再往上就是 body 之类的噪声）。
_ANCESTOR_DEPTH: Final = 4


@dataclass(frozen=True, slots=True)
class ClassStat:
    """一个 class 的统计结果。

    Attributes:
        name: class 名（单个 token）。
        count: 带该 class 的元素个数。
        paths: 该 class 出现处的 CSS 路径（最多 path_limit 条）。
    """

    name: str
    count: int
    paths: tuple[str, ...] = ()

    def to_json(self) -> dict[str, Any]:
        """JSON 视图。"""
        return {"class": self.name, "count": self.count, "paths": list(self.paths)}


@dataclass(frozen=True, slots=True)
class ClassStats:
    """一次扫描的全部统计。

    Attributes:
        element_count: 扫描到的元素数。
        counts: class 名 -> 元素个数。
        keyword_paths: 关键字 class -> CSS 路径元组（最多 path_limit 条）。
        keyword_counts: 关键字 class -> 元素个数（与 keyword_paths 的键一致）。
    """

    element_count: int = 0
    counts: Mapping[str, int] = field(default_factory=dict)
    keyword_paths: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    keyword_counts: Mapping[str, int] = field(default_factory=dict)


def _class_tokens(attr_class: str) -> list[str]:
    """把 class 属性拆成语义 class 列表（保序、去重、去 scoped）。"""
    tokens: list[str] = []
    for token in (attr_class or "").split():
        if not token or _SCOPED_CLASS_RE.match(token) or token in tokens:
            continue
        tokens.append(token)
    return tokens


def _segment(tag: str, classes: Sequence[str]) -> str:
    """元素路径片段：tag.class1.class2（最多两个 class，够定位了）。"""
    if not classes:
        return tag
    joined = ".".join(classes[:2])
    return f"{tag}.{joined}"


class _ClassStatsParser(HTMLParser):
    """流式扫描 HTML：统计 class 频次 + 记录关键字 class 的祖先链。"""

    def __init__(self, keywords: Sequence[str], path_limit: int) -> None:
        super().__init__(convert_charrefs=True)
        self._keywords = tuple(keyword.lower() for keyword in keywords)
        self._path_limit = max(path_limit, 1)
        self._stack: list[str] = []
        self.element_count = 0
        self.counts: dict[str, int] = {}
        self.paths: dict[str, list[str]] = {}

    def _is_keyword_class(self, name: str) -> bool:
        lowered = name.lower()
        return any(keyword in lowered for keyword in self._keywords)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        attr_class = attr_map.get("class") or ""
        classes = _class_tokens(attr_class)
        segment = _segment(tag, classes)
        self.element_count += 1
        for name in classes:
            self.counts[name] = self.counts.get(name, 0) + 1
        if classes:
            ancestors = self._stack[-_ANCESTOR_DEPTH:]
            path = " > ".join([*ancestors, segment])
            for name in classes:
                if not self._is_keyword_class(name):
                    continue
                bucket = self.paths.setdefault(name, [])
                if path not in bucket and len(bucket) < self._path_limit:
                    bucket.append(path)
        if tag not in _VOID_TAGS:
            self._stack.append(segment)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in _VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag in _VOID_TAGS:
            return
        # 容错：标签不闭合时也按 tag 名往上找，找不到就忽略这次结束标签。
        for position in range(len(self._stack) - 1, -1, -1):
            stacked_tag = self._stack[position].split(".", 1)[0]
            if stacked_tag == tag:
                del self._stack[position:]
                return


def collect_class_stats(
    html: str,
    *,
    keywords: Sequence[str] = DEFAULT_KEYWORDS,
    path_limit: int = DEFAULT_PATH_LIMIT,
) -> ClassStats:
    """扫描 HTML，返回 class 频次与关键字 class 的 CSS 路径。

    Args:
        html: 页面 HTML（page.content() 或快照文件内容）。
        keywords: 关键字列表（小写子串匹配 class 名）。
        path_limit: 每个关键字 class 最多保留几条路径。

    Returns:
        ClassStats；空 HTML 返回空统计，不抛错。
    """
    parser = _ClassStatsParser(keywords, path_limit)
    parser.feed(html or "")
    parser.close()
    keyword_counts = {name: parser.counts.get(name, 0) for name in parser.paths}
    return ClassStats(
        element_count=parser.element_count,
        counts=dict(parser.counts),
        keyword_paths={name: tuple(paths) for name, paths in parser.paths.items()},
        keyword_counts=keyword_counts,
    )


def build_dom_candidates_document(
    html: str,
    *,
    source: Mapping[str, Any] | None = None,
    top_limit: int = DEFAULT_TOP_LIMIT,
    path_limit: int = DEFAULT_PATH_LIMIT,
    keywords: Sequence[str] = DEFAULT_KEYWORDS,
    captured_at: datetime | None = None,
) -> dict[str, Any]:
    """组装 dom_candidates.json 文档（纯函数，URL 已脱敏）。

    Args:
        html: 页面 HTML。
        source: 来源描述（kind / url / frame_index / note；url 会被脱敏）。
        top_limit: 频次榜长度（默认 80）。
        path_limit: 每个关键字 class 的路径上限（默认 3）。
        keywords: 关键字列表。
        captured_at: 采集时刻（默认当前 UTC）。

    Returns:
        JSON 可序列化的 dict（结构见模块 docstring 与单测）。
    """
    stats = collect_class_stats(html, keywords=keywords, path_limit=path_limit)
    ranked = sorted(stats.counts.items(), key=lambda item: (-item[1], item[0]))
    top = ranked[: max(top_limit, 0)]
    keyword_names = sorted(
        stats.keyword_paths,
        key=lambda name: (-stats.counts.get(name, 0), name),
    )
    source_doc: dict[str, Any] = dict(source or {})
    if "url" in source_doc:
        source_doc["url"] = redact_url(str(source_doc.get("url") or ""))
    moment = captured_at or datetime.now(UTC)
    return {
        "schema": "lumina.dom_candidates/1",
        "captured_at": moment.isoformat(),
        "source": source_doc,
        "html_bytes": len((html or "").encode("utf-8")),
        "element_count": stats.element_count,
        "unique_class_count": len(stats.counts),
        "top_limit": top_limit,
        "path_limit": path_limit,
        "keywords": list(keywords),
        "top_classes": [{"class": name, "count": count} for name, count in top],
        "keyword_classes": [
            {
                "class": name,
                "count": stats.counts.get(name, 0),
                "paths": list(stats.keyword_paths.get(name, ())),
            }
            for name in keyword_names
        ],
    }
