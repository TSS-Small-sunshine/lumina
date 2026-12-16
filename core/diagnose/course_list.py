"""学生首页课程卡解析（纯函数，不碰浏览器）。

真机事实（2026-12-15 首页快照 ``_诊断/probe-20261215-205132``）：

* 学生端首页是 qiankun 微前端壳，分区容器用固定 id：``#sharingClassed``（共享课）、
  ``#flipLessoned``（翻转课）、``#agentCourseed``（AI智课）、
  ``#interestingClassed``（兴趣课）、``#aiCourseed``（智慧课程）；
* 课程卡结构：``ul.datalist > div.hoverList > dl``，封面在 ``dd .dd-in``，文字区在
  ``dt.item-left-course``：课名 ``.courseName``、进度 ``.processNum``（文本形如
  ``100.0%``）、右侧菜单 ``.right-item-course a[href]``；
* **注意**：``.course-name`` 是「重要提醒」轮播里的课程名，不是课程卡；
  ``wisdom.course_title`` 选择器在首页命中 6 次就是这 6 张提醒卡（别再被它误导）；
* 课程卡本身没有 ``href``（Vue 组件绑点击事件），真机「按名进入」只能点卡片；
  少数卡片的右侧「成绩分析」链接带 ``fromUrl`` 参数，里面嵌着真正的学习页 URL，
  可作无点击退化的入口。

本模块只做纯函数：

1. :func:`parse_course_list` 从 DOM 片段解析课程卡（离线可用，也能回放快照）；
2. :func:`normalize_course_rows` 把 ``page.evaluate`` 取回的结构化行规整成
   :class:`CourseCard`（真机主路径，避免 Python 侧再解析 1 MB HTML）；
3. :func:`select_course` 按课程名/序号选目标（唯一匹配才通过，避免点错课）；
4. :func:`extract_entry_url` 从卡片链接里挖出真正的学习页 URL（``fromUrl`` 参数）。
5. :func:`detect_courses` 是**真机主路径**的异步入口：``page.evaluate(COURSE_LIST_JS)``
   取结构化行 → :func:`normalize_course_rows`；脚本不可用（离线快照 / 页面被关）时
   退回 ``page.content()`` + :func:`parse_course_list`，两条路都走同一套纯函数。

``COURSE_LIST_JS`` 是同一套选择的浏览器版（真机主路径）：它会顺手给每张卡片打上
``data-lumina-card`` 属性，Python 侧可以直接点 ``[data-lumina-card="i"]``，
不依赖 nth-child 之类的脆弱定位。

``ENTRY_BUTTON_JS`` 是「hover 后找进课按钮」的浏览器脚本：真机首页 DOM 里没有
「继续学习/进入课程」（只在 hover 后由前端渲染），所以先 hover 卡片，再让脚本在
卡片/整页里按文案找可见按钮并打 ``data-lumina-entry`` 标记，Python 侧点该标记。
"""

from __future__ import annotations

import inspect
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from html import unescape
from html.parser import HTMLParser
from typing import Any, Final
from urllib.parse import unquote, urlsplit

from core.diagnose.catalog_spec import parse_progress

__all__ = [
    "CARD_CLASS",
    "COURSE_LIST_JS",
    "COURSE_NAME_CLASS",
    "ENTRY_BUTTON_JS",
    "ENTRY_BUTTON_TEXTS",
    "ENTRY_MARK_SELECTOR",
    "DEFAULT_PARTITION",
    "PARTITION_IDS",
    "PROGRESS_CLASS",
    "CourseCard",
    "CourseList",
    "CourseSelectionError",
    "PartitionSummary",
    "detect_courses",
    "extract_entry_url",
    "normalize_course_rows",
    "parse_course_cards",
    "parse_course_list",
    "select_course",
]

#: 首页 5 个分区的容器 id → 分区名（真机 DOM 实测；顺序即页面展示顺序）。
#:
#: **拼写坑（T28 修正）**：真机首页用的是 ``agentCourseed`` / ``aiCourseed``（多一个 e），
#: 老代码写成 ``agentCoursed`` / ``aiCoursed``，导致「AI智课」「智慧课程」两个分区**永远**
#: 匹配不上（空分区看不出来，一有课就少课）。改 id 时同步改 :data:`COURSE_LIST_JS`。
PARTITION_IDS: Final = (
    ("sharingClassed", "共享课"),
    ("flipLessoned", "翻转课"),
    ("agentCourseed", "AI智课"),
    ("interestingClassed", "兴趣课"),
    ("aiCourseed", "智慧课程"),
)
_PARTITION_BY_ID: Final = dict(PARTITION_IDS)
_PARTITION_ORDER: Final = {name: index for index, (_id, name) in enumerate(PARTITION_IDS)}

#: 解析不到分区时的兜底名（少于 5 个分区的旧版首页 / 单测片段）。
DEFAULT_PARTITION: Final = "未分区"
#: 课程卡外层 class（``ul.datalist > div.hoverList > dl`` 里的 ``hoverList``）。
CARD_CLASS: Final = "hoverList"
#: 课名 class（驼峰，真机实测；``.course-name`` 是提醒卡，不要用）。
COURSE_NAME_CLASS: Final = "courseName"
#: 进度文本 class（真机实测，文本形如 ``100.0%``）。
PROGRESS_CLASS: Final = "processNum"

_NAME_CLASSES: Final = frozenset({COURSE_NAME_CLASS, "course-name", "course-title"})
_PROGRESS_CLASSES: Final = frozenset({PROGRESS_CLASS, "process-num", "progress-num"})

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

#: 学习/播放页的 host 关键字（用于从卡片链接里认入口）。
_STUDY_HOST_HINTS: Final = (
    "wisdom-mooc",
    "studywisdomh5",
    "studyvideoh5",
    "fusioncourseh5",
    "hike.",
    "study.",
)
#: 学习/播放页的 path 关键字。
_STUDY_PATH_HINTS: Final = ("/study/index", "/study/", "/video/", "/course/")
#: 卡片链接里的 ``fromUrl`` 参数（真机：成绩分析链接嵌套学习页）。
_FROM_URL_KEYS: Final = ("fromurl=", "from_url=")

LOGGER = logging.getLogger(__name__)

#: 浏览器版课程卡抽取：返回结构化行 + 给卡片打 ``data-lumina-card`` 便于点击。
COURSE_LIST_JS: Final = """
() => {
  const partitions = [
    ["sharingClassed", "共享课"],
    ["flipLessoned", "翻转课"],
    ["agentCourseed", "AI智课"],
    ["interestingClassed", "兴趣课"],
    ["aiCourseed", "智慧课程"],
  ];
  const nameSelectors = [".courseName", ".course-name", ".course-title"];
  const progressSelectors = [".processNum", ".process-num", ".progress-num"];
  const clean = (value) => (value || "").replace(/\\s+/g, " ").trim();
  const pick = (root, selectors) => {
    for (const selector of selectors) {
      const node = root.querySelector(selector);
      if (node) return node;
    }
    return null;
  };
  const rows = [];
  const seen = new Set();
  for (const [sectionId, partition] of partitions) {
    const section = document.getElementById(sectionId);
    if (!section) continue;
    let roots = Array.from(section.querySelectorAll(".hoverList"));
    if (roots.length === 0) roots = Array.from(section.querySelectorAll("dl"));
    for (const root of roots) {
      if (seen.has(root)) continue;
      seen.add(root);
      const nameNode = pick(root, nameSelectors);
      if (!nameNode) continue;
      const progressNode = pick(root, progressSelectors);
      const link = root.querySelector(".right-item-course a[href]") || root.querySelector("a[href]");
      const clickable = root.querySelector("dl") || root;
      clickable.setAttribute("data-lumina-card", String(rows.length));
      rows.push({
        index: rows.length,
        partition,
        name: clean(nameNode.textContent),
        progress: progressNode ? clean(progressNode.textContent) : "",
        href: link ? link.getAttribute("href") : null,
      });
    }
  }
  return rows;
}
"""


#: hover 卡片后可能出现的「进入课程」按钮文案（真机 2026-12-15 首页 DOM 里没有，
#: 只在 hover 后才由前端渲染；``ENTRY_BUTTON_JS`` 按这个清单找按钮）。
ENTRY_BUTTON_TEXTS: Final = ("继续学习", "进入课程", "去学习", "开始学习")

#: hover 课程卡后，在卡片/整页里找「继续学习」类按钮并打 ``data-lumina-entry`` 标记。
#: 返回 ``True`` 表示找到（Python 侧随后点 ``[data-lumina-entry]``）；按钮常由前端在
#: hover 后才渲染，所以必须先 hover 再调用（真机 2026-12-15 首页 DOM 里没有这段文案）。
ENTRY_BUTTON_JS: Final = """
(cardIndex) => {
  const texts = ["继续学习", "进入课程", "去学习", "开始学习"];
  const clean = (value) => (value || "").replace(/\\s+/g, "");
  const card = document.querySelector('[data-lumina-card="' + cardIndex + '"]');
  const roots = [];
  if (card) {
    roots.push(card);
    if (card.parentElement) roots.push(card.parentElement);
  }
  if (document.body) roots.push(document.body);
  const isVisible = (node) => {
    const rect = node.getBoundingClientRect();
    if (rect.width < 4 || rect.height < 4) return false;
    const style = window.getComputedStyle(node);
    return style.display !== "none" && style.visibility !== "hidden" && style.opacity !== "0";
  };
  document.querySelectorAll("[data-lumina-entry]").forEach((node) => {
    node.removeAttribute("data-lumina-entry");
  });
  const belongsToCard = (node) => {
    const owner = node.closest("[data-lumina-card]");
    return !owner || owner.getAttribute("data-lumina-card") === String(cardIndex);
  };
  for (const root of roots) {
    const nodes = Array.from(root.querySelectorAll("button, a, div, span, p, li"));
    for (const node of nodes) {
      const text = clean(node.textContent);
      if (!texts.includes(text)) continue;
      if (!isVisible(node)) continue;
      if (!belongsToCard(node)) continue;
      const nested = Array.from(node.querySelectorAll("*")).some((child) => clean(child.textContent) === text);
      if (nested) continue;
      node.setAttribute("data-lumina-entry", "1");
      return true;
    }
  }
  return false;
}
"""

#: ``ENTRY_BUTTON_JS`` 给「继续学习」按钮打的标记（Python 侧用这个选择器点它）。
ENTRY_MARK_SELECTOR: Final = "[data-lumina-entry]"


@dataclass(frozen=True, slots=True)
class CourseCard:
    """首页上的一门课。

    Attributes:
        index: 全局卡片序号（0 起，按页面分区顺序），``--course-index`` 用的就是它。
        section_index: 所属分区序号（0=共享课 … 4=智慧课程；-1=未分区）。
        partition: 分区名（共享课/翻转课/AI智课/兴趣课/智慧课程）。
        name: 课程名（已压空白、去书名号）。
        progress: 解析后的进度百分比（0~100）；读不到是 ``None``（不用 0 冒充）。
        progress_raw: 进度原文（如 ``100.0%``），留证据。
        href: 卡片里第一个 ``<a href>``（可能为空）。
        entry_url: 从链接里挖出的学习页 URL（``fromUrl`` 参数），可无点击退化进入。
    """

    index: int
    section_index: int
    partition: str
    name: str
    progress: float | None = None
    progress_raw: str | None = None
    href: str | None = None
    entry_url: str | None = None

    @property
    def has_entry(self) -> bool:
        """卡片里是否找到了可直接跳转的学习页链接。"""
        return bool(self.entry_url)

    def to_json(self) -> dict[str, Any]:
        """JSON 视图（写 ``courses.json`` / ``catalog.json`` 用）。"""
        return {
            "index": self.index,
            "section_index": self.section_index,
            "partition": self.partition,
            "name": self.name,
            "progress": self.progress,
            "progress_raw": self.progress_raw,
            "href": self.href,
            "entry_url": self.entry_url,
            "has_entry": self.has_entry,
        }


@dataclass(frozen=True, slots=True)
class PartitionSummary:
    """一个分区的卡片数（空分区也要列出来，便于解释「为什么没找到课」）。"""

    section_index: int
    partition: str
    card_count: int

    def to_json(self) -> dict[str, Any]:
        """JSON 视图。"""
        return {
            "section_index": self.section_index,
            "partition": self.partition,
            "card_count": self.card_count,
        }


@dataclass(frozen=True, slots=True)
class CourseList:
    """一次首页解析的完整结果：卡片 + 分区统计。"""

    cards: tuple[CourseCard, ...] = ()
    partitions: tuple[PartitionSummary, ...] = ()

    def to_json(self) -> dict[str, Any]:
        """JSON 视图（不含任何凭证；URL 由调用方脱敏）。"""
        return {
            "cards": [card.to_json() for card in self.cards],
            "partitions": [item.to_json() for item in self.partitions],
        }


class CourseSelectionError(ValueError):
    """按名/序号选课程失败（找不到、重名、序号越界）。"""


def _clean_text(value: str) -> str:
    """压缩空白（DOM 文本里大量缩进/换行）。"""
    return re.sub(r"\s+", " ", value or "").strip()


def _clean_name(value: str) -> str:
    """课程名归一：压空白 + 去首尾书名号（列表里带《》，用户输入通常不带）。"""
    return _clean_text(value).strip("《》").strip()


def _is_study_url(url: str) -> bool:
    """是否像「课程学习/播放页」（host 或 path 命中学习域关键字）。"""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    if not host:
        return False
    if any(hint in host for hint in _STUDY_HOST_HINTS):
        return True
    path = parts.path.lower()
    return any(hint in path for hint in _STUDY_PATH_HINTS)


def _normalize_url_candidate(candidate: str) -> str | None:
    """把候选字符串规整成可用的 http(s) 学习页 URL；不像就返回 ``None``。"""
    text = unescape((candidate or "").strip())
    if not text:
        return None
    if text.startswith("//"):
        text = f"https:{text}"
    lowered = text.lower()
    if not lowered.startswith(("http://", "https://")):
        return None
    try:
        host = (urlsplit(text).hostname or "").lower()
    except ValueError:
        return None
    if not (host == "zhihuishu.com" or host.endswith(".zhihuishu.com")):
        return None
    return text if _is_study_url(text) else None


def extract_entry_url(href: str | None) -> str | None:
    """从卡片链接里找出真正的学习页 URL（优先 ``fromUrl`` 参数）。

    真机实测：共享课卡片的「成绩分析」链接是
    ``//stuonline.zhihuishu.com/...&fromUrl=https://studywisdomh5.zhihuishu.com/study/index?recruitAndCourseId=...``，
    其中 ``fromUrl`` 才是学习页；直接拿 ``href`` 会跳到成绩页。

    Args:
        href: 卡片里任意 ``<a href>`` 原文（可带 ``&amp;``，可省略协议）。

    Returns:
        学习页 URL；不是学习页/解析不了返回 ``None``。
    """
    raw = unescape((href or "").strip())
    if not raw:
        return None
    lowered = raw.lower()
    candidates: list[str] = []
    for key in _FROM_URL_KEYS:
        position = lowered.find(key)
        if position < 0:
            continue
        tail = raw[position + len(key) :]
        candidates.append(tail)
        candidates.append(tail.split("&")[0])
    candidates.append(raw)
    for candidate in candidates:
        url = _normalize_url_candidate(unquote(candidate))
        if url:
            return url
    return None


def normalize_course_rows(rows: Sequence[Mapping[str, Any]]) -> tuple[CourseCard, ...]:
    """把 ``page.evaluate(COURSE_LIST_JS)`` 的行规整成 :class:`CourseCard`。

    Args:
        rows: 形如 ``{"index":0,"partition":"共享课","name":"课名","progress":"100.0%","href":null}``。

    Returns:
        按传入顺序重排索引后的卡片元组；课名为空的行会被丢弃。
    """
    cards: list[CourseCard] = []
    for row in rows:
        name = _clean_name(str(row.get("name") or ""))
        if not name:
            continue
        partition = _clean_text(str(row.get("partition") or "")) or DEFAULT_PARTITION
        raw_progress = row.get("progress")
        progress_raw = _clean_text(str(raw_progress)) if raw_progress else None
        href = row.get("href")
        href_text = str(href).strip() if href else None
        cards.append(
            CourseCard(
                index=len(cards),
                section_index=_PARTITION_ORDER.get(partition, -1),
                partition=partition,
                name=name,
                progress=parse_progress(progress_raw),
                progress_raw=progress_raw,
                href=href_text,
                entry_url=extract_entry_url(href_text),
            )
        )
    return tuple(cards)


class _CardAccumulator:
    """一张卡片的临时收集器（课名/进度文本 + 第一个链接）。"""

    __slots__ = ("entry_url", "href", "name_parts", "progress_parts")

    def __init__(self) -> None:
        self.name_parts: list[str] = []
        self.progress_parts: list[str] = []
        self.href: str | None = None
        self.entry_url: str | None = None


@dataclass(slots=True)
class _Capture:
    """一段正在收集的文本（课名 / 进度），按元素深度配对结束。"""

    kind: str
    depth: int
    parts: list[str]


class _CourseListParser(HTMLParser):
    """把首页 DOM 片段解析成课程卡（容错：标签不闭合也不崩）。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._stack: list[str] = []
        self._sections: list[tuple[str, int, str]] = []
        self._section_depth = 0
        self._section_order: list[str] = []
        self._section_index: dict[str, int] = {}
        self._section_cards: dict[str, int] = {}
        self._card: _CardAccumulator | None = None
        self._card_depth = 0
        self._card_partition = DEFAULT_PARTITION
        self._card_section_id: str | None = None
        self._captures: list[_Capture] = []
        self.cards: list[CourseCard] = []

    @property
    def section_cards(self) -> dict[str, int]:
        """各分区解析到的卡片数（按分区 id）。"""
        return self._section_cards

    @property
    def section_order(self) -> tuple[str, ...]:
        """HTML 里出现的分区 id（按出现顺序）。"""
        return tuple(self._section_order)

    def _open_section(self, element_id: str, depth: int) -> None:
        if element_id in self._section_index:
            return
        self._section_index[element_id] = _PARTITION_ORDER[_PARTITION_BY_ID[element_id]]
        self._section_order.append(element_id)
        self._section_cards.setdefault(element_id, 0)
        self._sections.append((element_id, depth, _PARTITION_BY_ID[element_id]))
        self._section_depth = depth

    def _open_card(self, depth: int) -> None:
        if self._sections:
            section_id, _depth, partition = self._sections[-1]
        else:
            section_id, partition = None, DEFAULT_PARTITION
        self._card = _CardAccumulator()
        self._card_depth = depth
        self._card_partition = partition
        self._card_section_id = section_id

    def _start_capture(self, kind: str, depth: int) -> None:
        self._captures.append(_Capture(kind=kind, depth=depth, parts=[]))

    def _finish_capture(self, capture: _Capture) -> None:
        if self._card is None:
            return
        text = "".join(capture.parts)
        if capture.kind == "name":
            self._card.name_parts.append(text)
        else:
            self._card.progress_parts.append(text)

    def _finish_card(self) -> None:
        card, self._card = self._card, None
        if card is None:
            return
        name = _clean_name("".join(card.name_parts))
        if not name:
            return
        section_index = (
            self._section_index.get(self._card_section_id, -1) if self._card_section_id else -1
        )
        if self._card_section_id is not None:
            self._section_cards[self._card_section_id] = (
                self._section_cards.get(self._card_section_id, 0) + 1
            )
        progress_raw = _clean_text("".join(card.progress_parts)) or None
        self.cards.append(
            CourseCard(
                index=len(self.cards),
                section_index=section_index,
                partition=self._card_partition,
                name=name,
                progress=parse_progress(progress_raw),
                progress_raw=progress_raw,
                href=card.href,
                entry_url=card.entry_url,
            )
        )

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {name: (value or "") for name, value in attrs}
        classes = attr_map.get("class", "").split()
        element_id = attr_map.get("id", "").strip()
        is_void = tag in _VOID_TAGS
        if not is_void:
            self._stack.append(tag)
        depth = len(self._stack)
        if element_id in _PARTITION_BY_ID:
            self._open_section(element_id, depth)
        if self._card is None and (CARD_CLASS in classes or tag == "dl"):
            self._open_card(depth)
        if self._card is None:
            return
        if any(token in _NAME_CLASSES for token in classes):
            self._start_capture("name", depth)
        elif any(token in _PROGRESS_CLASSES for token in classes):
            self._start_capture("progress", depth)
        if tag == "a":
            href = attr_map.get("href", "").strip()
            if href:
                if self._card.href is None:
                    self._card.href = href
                entry = extract_entry_url(href)
                if entry and self._card.entry_url is None:
                    self._card.entry_url = entry

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _VOID_TAGS:
            self.handle_starttag(tag, attrs)
        else:
            self.handle_starttag(tag, attrs)
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        while self._captures and self._captures[-1].depth >= len(self._stack):
            self._finish_capture(self._captures.pop())
        if tag in _VOID_TAGS or tag not in self._stack:
            return
        while self._stack:
            popped = self._stack.pop()
            if self._card is not None and len(self._stack) < self._card_depth:
                self._finish_card()
            if self._sections and len(self._stack) < self._section_depth:
                self._sections.pop()
                self._section_depth = self._sections[-1][1] if self._sections else 0
            if popped == tag:
                break

    def handle_data(self, data: str) -> None:
        if not self._captures or self._card is None:
            return
        for capture in self._captures:
            capture.parts.append(data)


def parse_course_list(html: str) -> CourseList:
    """解析首页 DOM 片段 → :class:`CourseList`（离线/回放快照用）。

    Args:
        html: 学生端首页 HTML（``page.content()`` 或快照 ``homepage.html``）。

    Returns:
        课程卡与分区统计；没有卡片不抛错（返回空列表，由调用方给退出码）。
    """
    parser = _CourseListParser()
    parser.feed(html or "")
    parser.close()
    cards = tuple(parser.cards)
    partitions = tuple(
        PartitionSummary(
            section_index=_PARTITION_ORDER[_PARTITION_BY_ID[element_id]],
            partition=_PARTITION_BY_ID[element_id],
            card_count=parser.section_cards.get(element_id, 0),
        )
        for element_id in parser.section_order
    )
    return CourseList(cards=cards, partitions=partitions)


def parse_course_cards(html: str) -> tuple[CourseCard, ...]:
    """只要课程卡的便捷入口。"""
    return parse_course_list(html).cards


async def _evaluate_rows(page: object) -> list[Mapping[str, Any]] | None:
    """在页面里跑 ``COURSE_LIST_JS`` 取结构化行；跑不了（无 evaluate / 抛错 / 返回怪值）
    返回 ``None``，由调用方决定要不要退回 HTML 解析。

    Note:
        **空列表不算失败**：它表示「首页这 5 个分区里确实没有课」，是有效结论。
    """
    evaluator = getattr(page, "evaluate", None)
    if not callable(evaluator):
        return None
    try:
        rows = evaluator(COURSE_LIST_JS)
        if inspect.isawaitable(rows):
            rows = await rows
    except Exception as err:
        LOGGER.debug("页面里抽取课程卡失败（改用 HTML 兜底）：%s", err)
        return None
    if not isinstance(rows, (list, tuple)):
        return None
    return [row for row in rows if isinstance(row, Mapping)]


async def _page_html(page: object) -> str:
    """读整页 HTML（读不到返回空串，不抛）。"""
    getter = getattr(page, "content", None)
    if not callable(getter):
        return ""
    try:
        html = getter()
        if inspect.isawaitable(html):
            html = await html
    except Exception as err:
        LOGGER.debug("读取页面 HTML 失败（忽略）：%s", err)
        return ""
    return html if isinstance(html, str) else ""


async def detect_courses(
    page: object, *, allow_html_fallback: bool = True
) -> tuple[CourseCard, ...]:
    """真机主路径：从学生端首页读出课程卡（T28 课程页的数据源）。

    两步：

    1. ``page.evaluate(COURSE_LIST_JS)`` 直接拿结构化行 → :func:`normalize_course_rows`
       （1 MB 的首页 HTML 不用整份回 Python）；
    2. 脚本不可用 / 抛错时，若 ``allow_html_fallback`` 为真，退回 ``page.content()`` +
       :func:`parse_course_cards`（离线快照、回放、单测都走这条路）。

    Args:
        page: Playwright ``Page``（单测可传只实现 ``evaluate`` / ``content`` 的假对象）。
        allow_html_fallback: 脚本不可用时是否退回 HTML 解析。

    Returns:
        课程卡元组（按分区顺序）；没有课 / 两条路都失败都返回 ``()``，不抛错。
    """
    rows = await _evaluate_rows(page)
    if rows is not None:
        return normalize_course_rows(rows)
    if not allow_html_fallback:
        return ()
    html = await _page_html(page)
    if not html:
        return ()
    return parse_course_cards(html)


def select_course(
    courses: CourseList | Sequence[CourseCard],
    *,
    name: str | None = None,
    index: int | None = None,
) -> CourseCard:
    """按课程名或卡片序号选目标课程（唯一匹配才通过）。

    Args:
        courses: :class:`CourseList` 或卡片序列。
        name: 课程名（精确匹配优先，其次唯一子串匹配）。
        index: 卡片序号（0 起；与 ``--course-index`` 一致）。

    Returns:
        选中的卡片。

    Raises:
        CourseSelectionError: 找不到 / 重名 / 序号越界 / 两个参数都没给。
    """
    cards = tuple(courses.cards if isinstance(courses, CourseList) else courses)
    if index is not None:
        for card in cards:
            if card.index == index:
                return card
        raise CourseSelectionError(
            f"首页没有第 {index} 号课程（当前共 {len(cards)} 门；序号从 0 开始）"
        )
    key = _clean_name(name or "")
    if not key:
        raise CourseSelectionError("必须提供课程名或课程序号")
    exact = [card for card in cards if card.name == key]
    if len(exact) == 1:
        return exact[0]
    partial = [card for card in cards if key in card.name]
    if len(partial) == 1:
        return partial[0]
    if len(partial) > 1:
        joined = "、".join(f"[{card.index}] {card.name}" for card in partial)
        raise CourseSelectionError(f"课程名「{key}」匹配到多门课，请改用 --course-index：{joined}")
    joined = (
        "、".join(f"[{card.index}] {card.name}" for card in cards) or "（首页没有解析到任何课程）"
    )
    raise CourseSelectionError(f"首页没有找到课程「{key}」；当前课程：{joined}")
