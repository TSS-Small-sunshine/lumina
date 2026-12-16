"""资料库索引单测：FTS5 建库、切块入库、中文按字命中、snippet、删除与更新。

全部用 ``:memory:`` 连接（注入模式），不落盘、不联网；另有一条用 ``tmp_path`` 的
真文件用例，验证「关了再开还能查」。
"""

from __future__ import annotations

import sqlite3

import pytest

from core.library import LibraryIndex
from core.library.chunking import normalize_text
from core.library.index import (
    DEFAULT_SEARCH_LIMIT,
    MAX_SEARCH_LIMIT,
    LibraryError,
    cosine_similarity,
    make_snippet,
)
from core.library.models import DocKind
from core.library.parsers import ParseError

#: 一份「讲义」：足够长（>500 字）以便切出多块，且含易区分的菜系关键词。
LESSON = "导语：中国饮食文化源远流长。\n" + "\n".join(
    [
        "第一章 中国饮食文化概述。",
        "鲁菜讲究咸鲜，擅长爆炒与汤菜，代表菜有葱烧海参。",
        "川菜讲究麻辣，善用花椒与辣椒，代表菜有麻婆豆腐。",
        "粤菜注重原味，清蒸与煲汤见长；淮扬菜刀工精细，口味平和。",
    ]
    * 6
)


@pytest.fixture()
def index() -> LibraryIndex:
    """内存库：每个用例一份干净的索引。"""
    connection = sqlite3.connect(":memory:")
    library = LibraryIndex(conn=connection)
    try:
        yield library
    finally:
        library.close()
        connection.close()


def test_fresh_index_is_empty(index: LibraryIndex) -> None:
    """空库：没有资料、没有块、检索返回空列表（不抛错）。"""
    assert index.list_documents() == []
    assert index.count_chunks() == 0
    assert index.search("鲁菜") == []
    assert index.search("   ") == []


def test_add_document_from_txt_file(tmp_path, index: LibraryIndex) -> None:
    """从真实文件入库：类型/标题/字数/哈希/时间都对得上。"""
    target = tmp_path / "中国饮食文化.txt"
    target.write_text("鲁菜讲究咸鲜。川菜讲究麻辣。", encoding="utf-8")
    document = index.add_document(target)
    assert document.kind is DocKind.TEXT
    assert document.title == "中国饮食文化"
    assert document.char_count == len("鲁菜讲究咸鲜。川菜讲究麻辣。")
    assert len(document.sha256) == 64
    assert document.path.endswith("中国饮食文化.txt")
    assert index.count_chunks(document.id) >= 1
    assert index.get_document(document.id) == document


def test_long_document_is_chunked(index: LibraryIndex) -> None:
    """长讲义切多块（默认 500 字/块），块序与正文顺序一致。"""
    document = index.add_document("饮食文化.md", text=LESSON, kind="md")
    assert document.char_count == len(normalize_text(LESSON))
    assert index.count_chunks(document.id) > 1
    assert index.count_chunks() == index.count_chunks(document.id)


def test_search_chinese_substring_hits(index: LibraryIndex) -> None:
    """中文按字切分的兜底生效：搜「资料」能命中「资料库」，不是只能整串命中。"""
    index.add_document("索引说明.md", text="资料库内核负责切块与检索。", kind="md")
    hits = index.search("资料")
    assert hits
    assert "资料" in hits[0].snippet
    assert hits[0].score > 0
    assert hits[0].chunk.doc_id.startswith("doc-")


def test_search_returns_snippet_around_keyword(index: LibraryIndex) -> None:
    """snippet 是原文片段（围绕关键词），不是切分后的检索形态。"""
    index.add_document("讲义.md", text=LESSON, kind="md")
    hits = index.search("麻婆豆腐")
    assert hits
    assert "麻婆豆腐" in hits[0].snippet
    assert "麻 婆" not in hits[0].snippet


def test_search_matches_ascii_word(index: LibraryIndex) -> None:
    """中英混排：ASCII 单词照样能命中。"""
    index.add_document("技术.md", text="本模块用 FTS5 建全文索引。", kind="md")
    hits = index.search("fts5")
    assert hits
    assert "FTS5" in hits[0].chunk.text


def test_search_falls_back_to_or_when_and_is_empty(index: LibraryIndex) -> None:
    """AND 全中才返回；有一个词资料里没有时退到 OR（否则长问题必然空手）。"""
    index.add_document("讲义.md", text=LESSON, kind="md")
    assert index.search("鲁菜 佛跳墙")
    assert index.search("佛跳墙 满汉全席") == []


def test_search_limit_is_clamped(index: LibraryIndex) -> None:
    """limit 非法或越界都夹到 1~MAX，不会把内存打满。"""
    index.add_document("讲义.md", text=LESSON, kind="md")
    assert len(index.search("菜", limit=1)) == 1
    assert len(index.search("菜", limit=0)) == 1
    assert len(index.search("菜", limit=MAX_SEARCH_LIMIT * 10)) <= MAX_SEARCH_LIMIT
    # 非数字 limit 回默认值（而不是崩掉或返回全部）
    assert len(index.search("菜", limit="不是数字")) == len(
        index.search("菜", limit=DEFAULT_SEARCH_LIMIT)
    )


def test_list_documents_returns_all(index: LibraryIndex) -> None:
    """列表包含所有资料（UI 直接绑定）。"""
    index.add_document("a.md", text="第一篇 绪论。", kind="md")
    index.add_document("b.md", text="第二篇 方法。", kind="md")
    titles = {document.title for document in index.list_documents()}
    assert titles == {"a", "b"}


def test_readd_same_path_updates_instead_of_duplicating(index: LibraryIndex) -> None:
    """同一路径重复入库 = 更新：资料不翻倍，切块按新正文重建。"""
    first = index.add_document("讲义.md", text="旧正文：地瓜粉做法详解。" * 200, kind="md")
    old_chunks = index.count_chunks(first.id)
    second = index.add_document("讲义.md", text="新正文：鲁菜咸鲜。", kind="md")
    assert second.id == first.id
    assert len(index.list_documents()) == 1
    assert index.count_chunks(second.id) < old_chunks
    # 用「新正文里完全不存在的词」验证旧切块已清：单字 OR 兜底要求命中相邻两字，
    # 所以「地瓜粉」的两个 bigram（地瓜/瓜粉）都不在新正文里 → 必然零命中。
    assert index.search("地瓜粉") == []
    assert index.search("新正文")


def test_remove_document_by_id_and_path(index: LibraryIndex) -> None:
    """删除要连带切块与索引一起清；不存在的返回 False（幂等）。"""
    by_id = index.add_document("甲.md", text="甲资料：鲁菜。", kind="md")
    by_path = index.add_document("乙.md", text="乙资料：川菜。", kind="md")
    assert index.remove_document(by_id.id) is True
    assert index.remove_document(by_path.path) is True
    assert index.remove_document(by_id.id) is False
    assert index.list_documents() == []
    assert index.count_chunks() == 0
    assert index.search("鲁菜") == []


def test_add_document_rejects_empty_text(index: LibraryIndex) -> None:
    """空正文入库要报错（否则「入库成功但搜不到」极难排查）。"""
    with pytest.raises(ParseError):
        index.add_document("空白.md", text="   \n\n ", kind="md")


def test_unknown_kind_is_accepted(index: LibraryIndex) -> None:
    """没有后缀的纯文本也能入库，类型记 UNKNOWN。"""
    document = index.add_document("随手记", text="随手记下一句：索引要能搜。")
    assert document.kind is DocKind.UNKNOWN
    assert index.search("索引")


def test_sqlite_file_persists_across_instances(tmp_path) -> None:
    """真文件库：关掉重开还能查到（UI 重启用）。"""
    db_path = tmp_path / "library.db"
    with LibraryIndex(db_path) as library:
        assert library.db_path == db_path
        document = library.add_document("讲义.md", text=LESSON, kind="md")
    with LibraryIndex(db_path) as reopened:
        assert [item.id for item in reopened.list_documents()] == [document.id]
        assert reopened.search("鲁菜")


def test_make_snippet_centers_on_keyword() -> None:
    """片段以关键词为中心、超长加省略号；没命中时给开头一段。"""
    text = "铺垫" * 100 + "关键词" + "结尾" * 100
    snippet = make_snippet(text, ["关键词"])
    assert "关键词" in snippet
    assert snippet.startswith("…") and snippet.endswith("…")
    assert make_snippet("短文本", ["不存在"]) == "短文本"
    assert make_snippet("", ["关键词"]) == ""


def test_cosine_similarity_edges() -> None:
    """余弦相似度：同向 1、正交 0、长度不符/零向量 0（不抛错）。"""
    assert cosine_similarity([1.0, 0.0], [2.0, 0.0]) == 1.0
    assert cosine_similarity([1.0, 0.0], [0.0, 1.0]) == 0.0
    assert cosine_similarity([1.0, 0.0], [1.0]) == 0.0
    assert cosine_similarity([0.0, 0.0], [1.0, 0.0]) == 0.0


def test_vector_search_orders_by_cosine(index: LibraryIndex) -> None:
    """向量检索（可选路径）：按余弦倒序，零相似被丢弃，snippet 用原问题高亮。"""
    apple = index.add_document("苹果.md", text="苹果是一种水果，口感清脆。", kind="md")
    banana = index.add_document("香蕉.md", text="香蕉是一种水果，口感软糯。", kind="md")
    assert index.upsert_embeddings(apple.id, [[1.0, 0.0]]) == 1
    assert index.upsert_embeddings(banana.id, [[0.2, 1.0]]) == 1
    assert index.vector_count() == 2
    assert index.vector_count(apple.id) == 1
    hits = index.search_vector([1.0, 0.1], 5, query="水果")
    assert [hit.chunk.doc_id for hit in hits] == [apple.id, banana.id]
    assert hits[0].score > hits[1].score
    assert "水果" in hits[0].snippet
    # 与「苹果」正交 → 相似度 0，直接不返回
    only_banana = index.search_vector([0.0, 1.0], 5)
    assert [hit.chunk.doc_id for hit in only_banana] == [banana.id]


def test_vector_search_without_vectors_returns_empty(index: LibraryIndex) -> None:
    """没补向量时向量检索返回空列表（调用方据此退回关键词）。"""
    index.add_document("讲义.md", text="鲁菜讲究咸鲜。", kind="md")
    assert index.vector_count() == 0
    assert index.search_vector([1.0, 0.0], 5) == []
    assert index.search_vector([], 5) == []


def test_upsert_embeddings_validates_count_and_dim(index: LibraryIndex) -> None:
    """条数对不上 / 资料不存在 / 向量含 NaN 都要报 LibraryError（不能写坏索引）。"""
    document = index.add_document("讲义.md", text="鲁菜讲究咸鲜。" * 80, kind="md")
    with pytest.raises(LibraryError):
        index.upsert_embeddings(document.id, [[1.0, 0.0]])
    with pytest.raises(LibraryError):
        index.upsert_embeddings("doc-不存在", [[1.0, 0.0]])
    with pytest.raises(LibraryError):
        index.upsert_embeddings(document.id, [[] for _ in range(index.count_chunks())])
    with pytest.raises(LibraryError):
        index.upsert_embeddings(document.id, [[float("nan")]] * index.count_chunks())


def test_remove_document_drops_vectors(index: LibraryIndex) -> None:
    """删资料要连带删向量（否则向量表会留下孤儿块）。"""
    document = index.add_document("讲义.md", text="鲁菜讲究咸鲜。", kind="md")
    index.upsert_embeddings(document.id, [[1.0, 0.0]])
    assert index.remove_document(document.id) is True
    assert index.vector_count() == 0
    assert index.search_vector([1.0, 0.0], 5) == []


def test_search_long_chinese_question_uses_char_fallback() -> None:
    """中文长问句整句短语必然零命中，应退到单字 OR 兜底仍能召回。"""
    index = LibraryIndex(":memory:")
    index.add_document("lucai.txt", text="鲁菜讲究咸鲜，火候与刀工并重。", title="鲁菜")
    hits = index.search("鲁菜的特点是什么")
    assert hits, "长问句应通过单字 OR 兜底命中"
    assert "鲁菜" in hits[0].chunk.text
