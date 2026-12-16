"""首页课程卡解析单测（纯函数：DOM 片段 → 课程名/分区/进度/卡片索引）。

fixture 按 2026-12-15 真机首页结构写（共享课卡：
``ul.datalist > div.hoverList > dl``，课名 ``.courseName``、进度 ``.processNum``、
入口藏在 ``.right-item-course a[href]`` 的 ``fromUrl`` 参数里）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from core.diagnose.course_list import (
    PARTITION_IDS,
    CourseCard,
    CourseList,
    CourseSelectionError,
    detect_courses,
    extract_entry_url,
    normalize_course_rows,
    parse_course_cards,
    parse_course_list,
    select_course,
)

#: 真机首页快照（2026-12-15，截自 _诊断/probe-20261215-205132/page.html）：
#: 顶部账号区 + 5 个课程分区，一字未改。该账号名下只有 2 门共享课。
HOMEPAGE_FIXTURE = Path(__file__).parent / "fixtures" / "homepage_20261215.html"

HOME_HTML = """
<html><body><div id="student-page">
  <div id="sharingClassed" class="sharing-new-style">
    <div class="title"><span class="name"> 共享课 </span></div>
    <div><ul class="datalist"><div class="hoverList interestingHoverList"><dl>
      <dd><div class="dd-in"><img src="cover-1.jpg" alt=""></div></dd>
      <dt><div class="item-left-course">
        <div class="courseName">舌尖上的云南</div>
        <div class="teacherName"><span>刘锦江</span></div>
        <div><div class="process"><span>进度:</span><span class="processNum">100.0%</span></div></div>
      </div>
      <div class="right-item-course"><ul>
        <li><a href="//stuonline.zhihuishu.com/stuonline/stuLearnReportNew/index?recruitId=470941&amp;courseId=1000007476">成绩分析</a></li>
      </ul></div></dt>
    </dl></div></ul></div>
    <div><ul class="datalist"><div class="hoverList interestingHoverList"><dl>
      <dd><div class="dd-in"><img src="cover-2.jpg" alt=""></div></dd>
      <dt><div class="item-left-course">
        <div class="courseName">人工智能通识基础（大模型篇）</div>
        <div class="teacherName"><span>孙凌云</span></div>
        <div><div class="process"><span>进度:</span><span class="processNum">45%</span></div></div>
      </div>
      <div class="right-item-course"><ul>
        <li><a href="//stuonline.zhihuishu.com/stuonline/stuLearnReportNew/index?recruitId=428148&amp;courseId=1000144057&amp;fromUrl=https://studywisdomh5.zhihuishu.com/study/index?recruitAndCourseId=4e5a51">成绩分析</a></li>
      </ul></div></dt>
    </dl></div></ul></div>
  </div>
  <div id="flipLessoned" class="flip"><div class="title"><span class="name"> 翻转课 </span></div></div>
</div></body></html>
"""

STUDY_URL = "https://studywisdomh5.zhihuishu.com/study/index?recruitAndCourseId=4e5a51"


def test_parse_course_list_real_shape() -> None:
    """真机形状：两门共享课（100% / 45%）、分区、入口与卡片索引都解析正确。"""
    courses = parse_course_list(HOME_HTML)
    assert isinstance(courses, CourseList)
    assert [card.index for card in courses.cards] == [0, 1]
    assert [card.name for card in courses.cards] == [
        "舌尖上的云南",
        "人工智能通识基础（大模型篇）",
    ]
    first, second = courses.cards
    assert first.partition == "共享课"
    assert first.section_index == 0
    assert first.progress == 100.0
    assert first.progress_raw == "100.0%"
    assert first.entry_url is None
    assert first.has_entry is False
    assert first.href is not None and "fromUrl" not in first.href
    assert second.progress == 45.0
    assert second.entry_url == STUDY_URL
    assert second.has_entry is True


def test_parse_course_list_empty_partition() -> None:
    """空分区也要出现在分区统计里（解释「为什么只有这些课」）。"""
    courses = parse_course_list(HOME_HTML)
    summary = {item.partition: item for item in courses.partitions}
    assert summary["共享课"].card_count == 2
    assert summary["共享课"].section_index == 0
    assert summary["翻转课"].card_count == 0
    assert summary["翻转课"].section_index == 1
    # 没出现在 HTML 里的分区不臆造
    assert "AI智课" not in summary


def test_parse_course_cards_handles_empty_and_broken_html() -> None:
    """空 HTML / 只有壳没有卡片：返回空列表，不抛错。"""
    assert parse_course_cards("") == ()
    assert parse_course_cards("<html><body><div class=hoverList></div></body></html>") == ()
    cards = parse_course_cards("<div class=courseName>缺卡片的课</div>")
    assert isinstance(cards, tuple)


def test_normalize_course_rows_builds_fixed_section_index() -> None:
    """JS 行规整：分区序号按固定分区表（翻转课=1、兴趣课=3），不是出现顺序。"""
    rows = [
        {"index": 7, "partition": "共享课", "name": "甲", "progress": "0%", "href": None},
        {"index": 9, "partition": "翻转课", "name": " 乙 ", "progress": "", "href": None},
        {"index": 10, "partition": "兴趣课", "name": "丙", "progress": "100.0%", "href": None},
        {"index": 11, "partition": "共享课", "name": "   ", "progress": "1%", "href": None},
    ]
    cards = normalize_course_rows(rows)
    assert [card.index for card in cards] == [0, 1, 2]
    assert [card.name for card in cards] == ["甲", "乙", "丙"]
    assert [card.section_index for card in cards] == [0, 1, 3]
    assert cards[1].progress is None
    assert cards[2].progress == 100.0


def test_normalize_course_rows_unknown_partition() -> None:
    """未知分区保留原名但序号 -1（不丢卡片、也不冒充已知分区）。"""
    cards = normalize_course_rows(
        [{"partition": "神秘分区", "name": "某课", "progress": "12%", "href": None}]
    )
    assert cards[0].partition == "神秘分区"
    assert cards[0].section_index == -1
    assert cards[0].progress == 12.0


def _cards(*names: str, partition: str = "共享课") -> tuple[CourseCard, ...]:
    return tuple(
        CourseCard(index=index, section_index=0, partition=partition, name=name)
        for index, name in enumerate(names)
    )


def test_select_course_by_exact_and_substring() -> None:
    """选课：精确匹配优先；唯一子串也可；书名号不影响匹配。"""
    cards = _cards("舌尖上的云南", "人工智能通识基础（大模型篇）")
    assert select_course(cards, name="舌尖上的云南").index == 0
    assert select_course(cards, name="《舌尖上的云南》").index == 0
    assert select_course(cards, name="人工智能").index == 1


def test_select_course_by_index() -> None:
    """按卡片序号选；越界报错。"""
    cards = _cards("甲", "乙")
    assert select_course(cards, index=1).name == "乙"
    with pytest.raises(CourseSelectionError, match="第 9 号"):
        select_course(cards, index=9)


def test_select_course_errors() -> None:
    """找不到 / 重名 / 什么都没给，都要给人话错误。"""
    cards = _cards("舌尖上的云南", "人工智能通识基础（大模型篇）")
    with pytest.raises(CourseSelectionError, match="没有找到"):
        select_course(cards, name="不存在的课")
    ambiguous = _cards("人工智能导论", "人工智能通识")
    with pytest.raises(CourseSelectionError, match="多门课"):
        select_course(ambiguous, name="人工智能")
    with pytest.raises(CourseSelectionError, match="必须提供"):
        select_course(cards)


@pytest.mark.parametrize(
    ("href", "expected"),
    [
        (
            "//stuonline.zhihuishu.com/x?recruitId=1&fromUrl=https://studywisdomh5.zhihuishu.com/study/index?recruitAndCourseId=abc",
            "https://studywisdomh5.zhihuishu.com/study/index?recruitAndCourseId=abc",
        ),
        (
            "https://wisdom-mooc.zhihuishu.com/study/index?id=1",
            "https://wisdom-mooc.zhihuishu.com/study/index?id=1",
        ),
        ("//studyvideo.zhihuishu.com/video/1", "https://studyvideo.zhihuishu.com/video/1"),
        ("/relative/study/index", None),
        ("https://stuonline.zhihuishu.com/stuonline/stuLearnReportNew/index?recruitId=1", None),
        ("https://example.com/study/index", None),
        ("", None),
        (None, None),
    ],
)
def test_extract_entry_url(href: str | None, expected: str | None) -> None:
    """入口提取：优先 fromUrl；只认学习/播放页，不把成绩报告页当入口。"""
    assert extract_entry_url(href) == expected


# ---------- 真机首页快照（T28：课程页的真实数据源）----------


def test_fixture_homepage_parses_two_shared_courses() -> None:
    """真机快照：共享课分区里就是这 2 门课（其余 4 个分区为空）。"""
    html = HOMEPAGE_FIXTURE.read_text(encoding="utf-8")
    courses = parse_course_list(html)
    assert [card.name for card in courses.cards] == [
        "舌尖上的云南",
        "人工智能通识基础（大模型篇）",
    ]
    first, second = courses.cards
    assert (first.partition, first.section_index) == ("共享课", 0)
    assert first.progress == 100.0 and first.progress_raw == "100.0%"
    assert first.entry_url is None  # 这张卡的成绩分析链接里没有 fromUrl
    assert second.progress == 100.0
    assert second.entry_url == (
        "https://studywisdomh5.zhihuishu.com/study/index?recruitAndCourseId=4e5a515941514859454a58585c4159465f"
    )
    # 5 个分区都在（真机拼写），空分区如实记 0
    summary = {item.partition: item.card_count for item in courses.partitions}
    assert summary == {"共享课": 2, "翻转课": 0, "AI智课": 0, "兴趣课": 0, "智慧课程": 0}


class _StubPage:
    """假页面：``evaluate`` 抛错 / 返回固定值，``content`` 返回整页 HTML。"""

    def __init__(
        self,
        *,
        rows: Any = None,
        html: str = "",
        evaluate_raises: bool = False,
        evaluate_calls: list[str] | None = None,
        content_calls: list[bool] | None = None,
    ) -> None:
        self._rows = rows
        self._html = html
        self._raises = evaluate_raises
        self.evaluate_calls = evaluate_calls if evaluate_calls is not None else []
        self.content_calls = content_calls if content_calls is not None else []

    async def evaluate(self, script: str) -> Any:
        self.evaluate_calls.append(script)
        if self._raises:
            raise RuntimeError("页面被关了")
        return self._rows

    async def content(self) -> str:
        self.content_calls.append(True)
        return self._html


async def test_detect_courses_uses_page_rows() -> None:
    """主路径：``page.evaluate`` 拿到结构化行 → 直接规整，不读整页 HTML。"""
    page = _StubPage(
        rows=[
            {"partition": "共享课", "name": "舌尖上的云南", "progress": "100.0%", "href": None},
            {
                "partition": "智慧课程",
                "name": "人工智能通识基础（大模型篇）",
                "progress": "",
                "href": "//stuonline.zhihuishu.com/x?fromUrl=https://studywisdomh5.zhihuishu.com/study/index?id=1",
            },
        ]
    )
    cards = await detect_courses(page)
    assert [card.name for card in cards] == ["舌尖上的云南", "人工智能通识基础（大模型篇）"]
    assert [card.partition for card in cards] == ["共享课", "智慧课程"]
    assert cards[1].progress is None  # 读不到进度就是 None，不拿 0 冒充
    assert cards[1].entry_url == "https://studywisdomh5.zhihuishu.com/study/index?id=1"
    assert page.content_calls == []


async def test_detect_courses_falls_back_to_html_on_real_fixture() -> None:
    """脚本不可用（页面被关 / 离线回放）→ 退回整页 HTML 解析，真机快照照样 2 门课。"""
    page = _StubPage(
        html=HOMEPAGE_FIXTURE.read_text(encoding="utf-8"),
        evaluate_raises=True,
    )
    cards = await detect_courses(page)
    assert [card.name for card in cards] == ["舌尖上的云南", "人工智能通识基础（大模型篇）"]
    assert [card.partition for card in cards] == ["共享课", "共享课"]
    assert cards[0].index == 0 and cards[1].index == 1
    assert page.content_calls == [True]

    # 关掉兜底就只返回空（调用方明确只想走脚本这条路）
    assert await detect_courses(page, allow_html_fallback=False) == ()


async def test_detect_courses_empty_rows_is_authoritative() -> None:
    """``evaluate`` 返回空列表 = 「首页没有课」，是有效结论，不再退回去解析 HTML。"""
    page = _StubPage(rows=[], html="<html>不该被读</html>")
    assert await detect_courses(page) == ()
    assert page.content_calls == []


async def test_detect_courses_tolerates_broken_page() -> None:
    """页面既没有 evaluate 也没有 content（对象已销毁）：返回空，不抛。"""
    assert await detect_courses(object()) == ()
    # evaluate 返回怪值（字符串/None）也当「没拿到」处理
    assert await detect_courses(_StubPage(rows="not-a-list", evaluate_raises=False)) == ()


def test_partition_table_covers_five_sections() -> None:
    """5 个分区 id 与真机 DOM 对齐（回归：改首页结构时先看这里）。

    真机拼写是 ``agentCourseed`` / ``aiCourseed``（多一个 e）；T28 之前写成
    ``agentCoursed`` / ``aiCoursed``，导致「AI智课」「智慧课程」永远匹配不上。"""
    assert [section_id for section_id, _name in PARTITION_IDS] == [
        "sharingClassed",
        "flipLessoned",
        "agentCourseed",
        "interestingClassed",
        "aiCourseed",
    ]
