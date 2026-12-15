"""DOM 候选导出单测（class 频次 top N + 关键字 class 的 CSS 路径，纯函数）。"""

from __future__ import annotations

import json
from datetime import UTC, datetime

from core.diagnose.dom_candidates import (
    DEFAULT_KEYWORDS,
    build_dom_candidates_document,
    collect_class_stats,
)

HTML = """
<html><body>
  <div class="study-content" data-v-abc123=""><ul class="list">
    <li class="chapter-item"><div class="item-name">第一章</div></li>
    <li class="chapter-item"><div class="item-name">第二章</div></li>
    <li class="chapter-item is-active"><div class="item-name">第三章</div></li>
  </ul></div>
  <div class="videoArea"><video class="video" src="x"></video></div>
  <section class="course-section"><p class="lesson-note">备注</p></section>
</body></html>
"""


def test_collect_class_stats_counts_and_keywords() -> None:
    """统计每个 class 的元素数；关键字 class 记录祖先链。"""
    stats = collect_class_stats(HTML)
    assert stats.element_count > 0
    assert stats.counts["chapter-item"] == 3
    assert stats.counts["item-name"] == 3
    assert "data-v-abc123" not in stats.counts
    assert "chapter-item" in stats.keyword_paths
    assert stats.keyword_counts["chapter-item"] == 3
    paths = stats.keyword_paths["chapter-item"]
    assert 1 <= len(paths) <= 3
    assert all("chapter-item" in path for path in paths)
    assert stats.keyword_paths["video"]


def test_build_document_structure_and_sorting() -> None:
    """文档结构稳定；频次榜按 count 降序、同频按名字升序。"""
    moment = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    document = build_dom_candidates_document(
        HTML,
        source={
            "kind": "course-frame",
            "url": "https://wisdom-mooc.zhihuishu.com/study/index?token=secret&courseId=1",
            "frame_index": 1,
        },
        captured_at=moment,
    )
    assert document["schema"] == "lumina.dom_candidates/1"
    assert document["captured_at"] == moment.isoformat()
    assert document["source"]["kind"] == "course-frame"
    assert "secret" not in document["source"]["url"]
    assert "token=REDACTED" in document["source"]["url"]
    assert document["top_limit"] == 80
    assert document["path_limit"] == 3
    assert document["keywords"] == list(DEFAULT_KEYWORDS)
    top = document["top_classes"]
    assert top[0] == {"class": "chapter-item", "count": 3}
    counts = [item["count"] for item in top]
    assert counts == sorted(counts, reverse=True)
    keyword_classes = {item["class"]: item for item in document["keyword_classes"]}
    assert keyword_classes["chapter-item"]["count"] == 3
    assert keyword_classes["chapter-item"]["paths"]
    assert len(keyword_classes["chapter-item"]["paths"]) <= 3
    json.dumps(document, ensure_ascii=False)


def test_build_document_limits_and_empty_html() -> None:
    """top_limit 生效；空 HTML 不抛错。"""
    document = build_dom_candidates_document(HTML, top_limit=2)
    assert len(document["top_classes"]) == 2
    empty = build_dom_candidates_document("")
    assert empty["element_count"] == 0
    assert empty["top_classes"] == []
    assert empty["keyword_classes"] == []


def test_keyword_paths_capped_at_three() -> None:
    """同一个 class 在 4 种祖先链下出现，也只保留 3 条路径。"""
    html = "".join(
        f'<div class="level-{index}"><div class="chapter-item">x</div></div>' for index in range(4)
    )
    document = build_dom_candidates_document(html, path_limit=3)
    entry = document["keyword_classes"][0]
    assert entry["class"] == "chapter-item"
    assert len(entry["paths"]) == 3
