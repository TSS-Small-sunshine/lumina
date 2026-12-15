"""首页课程卡解析单测（纯函数：DOM 片段 → 课程名/分区/进度/卡片索引）。

fixture 按 2026-12-15 真机首页结构写（共享课卡：
``ul.datalist > div.hoverList > dl``，课名 ``.courseName``、进度 ``.processNum``、
入口藏在 ``.right-item-course a[href]`` 的 ``fromUrl`` 参数里）。
"""

from __future__ import annotations

import pytest

from core.diagnose.course_list import (
    PARTITION_IDS,
    CourseCard,
    CourseList,
    CourseSelectionError,
    extract_entry_url,
    normalize_course_rows,
    parse_course_cards,
    parse_course_list,
    select_course,
)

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


def test_partition_table_covers_five_sections() -> None:
    """5 个分区 id 与真机 DOM 对齐（回归：改首页结构时先看这里）。"""
    assert [section_id for section_id, _name in PARTITION_IDS] == [
        "sharingClassed",
        "flipLessoned",
        "agentCoursed",
        "interestingClassed",
        "aiCoursed",
    ]
