"""资料解析与切块单测：编码兜底、HTML 去标签、可选依赖缺失报错、中文优先切块。

约定：全部离线、不写仓库目录（只用 ``tmp_path``）；缺 pypdf/python-docx/python-pptx
的报错路径用 monkeypatch 打桩，所以装不装依赖都跑得通。
"""

from __future__ import annotations

import importlib.util

import pytest

from core.library import parsers
from core.library.chunking import (
    DEFAULT_CHUNK_SIZE,
    DEFAULT_OVERLAP,
    chunk_text,
    normalize_text,
)
from core.library.models import DocKind
from core.library.parsers import (
    SUPPORTED_SUFFIXES,
    MissingParserError,
    ParseError,
    UnsupportedFormatError,
    decode_text,
    detect_kind,
    html_to_text,
    parse_file,
)

# ---------------------------------------------------------------- 类型与编码


def test_detect_kind_by_suffix() -> None:
    """后缀（含大写、带点写法）都能认出来，认不出的给 UNKNOWN。"""
    assert detect_kind("笔记.md") is DocKind.MARKDOWN
    assert detect_kind("讲义.PDF") is DocKind.PDF
    assert detect_kind("a.html") is DocKind.HTML
    assert detect_kind("a.docx") is DocKind.DOCX
    assert detect_kind("a.pptx") is DocKind.PPTX
    assert detect_kind("a.txt") is DocKind.TEXT
    assert detect_kind("a.png") is DocKind.UNKNOWN
    assert detect_kind("无后缀文件") is DocKind.UNKNOWN


def test_supported_suffixes_cover_promised_formats() -> None:
    """任务承诺的格式一个都不能少（UI 的格式提示也读这张表）。"""
    required = {".txt", ".md", ".html", ".pdf", ".docx", ".pptx"}
    assert required <= set(SUPPORTED_SUFFIXES)


def test_decode_text_utf8_and_gb18030() -> None:
    """UTF-8 与中文 Windows 的 GB18030 都要能解出来。"""
    assert decode_text("资料库".encode()) == "资料库"
    assert decode_text("资料库".encode("gb18030")) == "资料库"
    # 带 BOM 的 UTF-8（记事本另存）不能把 BOM 留在正文里。
    assert decode_text("资料库".encode("utf-8-sig")) == "资料库"


def test_decode_text_never_raises_on_garbage() -> None:
    """解不出来的字节走替换字符兜底，绝不抛异常。"""
    text = decode_text(b"\xff\xfe\x00\x00broken")
    assert isinstance(text, str)


# ---------------------------------------------------------------- 纯文本解析


def test_parse_file_txt_and_md(tmp_path) -> None:
    """txt / md 都是原文读入（md 不去标记，标记本身也是资料的一部分）。"""
    txt = tmp_path / "讲义.txt"
    txt.write_text("第一讲 绪论\r\n\r\n\r\n要点：三个概念。", encoding="utf-8")
    assert parse_file(txt) == "第一讲 绪论\n\n要点：三个概念。"

    md = tmp_path / "课程笔记.md"
    md.write_text("# 中国饮食文化\n\n- 鲁菜：咸鲜\n- 川菜：麻辣\n", encoding="utf-8")
    text = parse_file(md)
    assert "中国饮食文化" in text
    assert "鲁菜：咸鲜" in text


def test_parse_file_html_strips_tags_and_scripts(tmp_path) -> None:
    """HTML 去标签：正文留下，脚本/样式/实体都要处理干净。"""
    page = tmp_path / "chapter.html"
    page.write_text(
        "<html><head><style>.x{color:red}</style></head><body>"
        "<h1>第七章 索引</h1><script>var secret = 1;</script>"
        "<p>FTS5&nbsp;是全文索引 &amp; 检索模块。</p><p>第二段</p></body></html>",
        encoding="utf-8",
    )
    text = parse_file(page)
    assert "第七章 索引" in text
    assert "FTS5" in text and "全文索引" in text
    assert "&" in text and "&amp;" not in text
    assert "secret" not in text and "color:red" not in text


def test_html_to_text_keeps_block_boundaries() -> None:
    """块级标签要断行，否则整页会被挤成一行、切块也会切坏。"""
    text = html_to_text("<div>第一段</div><div>第二段</div><p>第三段</p>")
    assert [line for line in text.split("\n") if line] == ["第一段", "第二段", "第三段"]


def test_parse_file_missing_file_raises(tmp_path) -> None:
    """文件不存在给明确错误，不是静默返回空串。"""
    with pytest.raises(ParseError):
        parse_file(tmp_path / "没有这个文件.md")


def test_parse_file_unsupported_suffix_raises(tmp_path) -> None:
    """后缀不在支持清单 → UnsupportedFormatError（同时是 ValueError，便于上层分类）。"""
    target = tmp_path / "截图.png"
    target.write_bytes(b"not really a png")
    with pytest.raises(UnsupportedFormatError) as excinfo:
        parse_file(target)
    assert "PNG" in str(excinfo.value) or "png" in str(excinfo.value)


def test_parse_file_empty_text_raises(tmp_path) -> None:
    """空文件 = 解析结果为空，必须报错（否则「入库成功但搜不到」最难查）。"""
    target = tmp_path / "空白.txt"
    target.write_text("   \n\n  \n", encoding="utf-8")
    with pytest.raises(ParseError):
        parse_file(target)


# ---------------------------------------------------------------- 可选依赖缺失


@pytest.mark.parametrize(
    ("suffix", "package"),
    [(".pdf", "pypdf"), (".docx", "python-docx"), (".pptx", "python-pptx")],
)
def test_missing_optional_parser_reports_install_hint(monkeypatch, tmp_path, suffix, package) -> None:
    """缺解析器 → MissingParserError，消息里必须带安装提示（不是静默空文本）。"""
    target = tmp_path / f"资料{suffix}"
    target.write_bytes(b"%PDF-1.4 fake")
    monkeypatch.setattr(parsers, "_module_available", lambda _name: False)
    with pytest.raises(MissingParserError) as excinfo:
        parse_file(target)
    message = str(excinfo.value)
    assert package in message
    assert "uv add" in message


@pytest.mark.skipif(
    importlib.util.find_spec("pypdf") is not None, reason="环境里已经装了 pypdf",
)
def test_pdf_without_dependency_raises_for_real(tmp_path) -> None:
    """真环境没装 pypdf 时也走同一条报错路径（不打桩的回归检查）。"""
    target = tmp_path / "讲稿.pdf"
    target.write_bytes(b"%PDF-1.4 fake")
    with pytest.raises(MissingParserError):
        parse_file(target)


# ---------------------------------------------------------------- 切块


def test_chunk_defaults_are_500_and_80() -> None:
    """任务口径：默认 500 字、overlap 80，且可配。"""
    assert DEFAULT_CHUNK_SIZE == 500
    assert DEFAULT_OVERLAP == 80


def test_normalize_text_collapses_blank_lines_and_newlines() -> None:
    """换行归一 + 压连续空行 + 去行首尾空白。"""
    assert normalize_text("第一行\r\n\r\n\r\n\r\n第二行  ") == "第一行\n\n第二行"
    assert normalize_text("") == ""


def test_short_text_single_chunk() -> None:
    """短文本就是一块，不硬拆。"""
    assert chunk_text("鲁菜讲究咸鲜。川菜讲究麻辣。") == ["鲁菜讲究咸鲜。川菜讲究麻辣。"]
    assert chunk_text("") == []


def test_chunks_respect_size_and_keep_overlap() -> None:
    """按句子边界攒块：每块 ≤ size，相邻块有 overlap 字重叠。"""
    text = "第一句话很短。" * 30
    chunks = chunk_text(text, size=50, overlap=10)
    assert len(chunks) > 1
    assert all(len(chunk) <= 50 for chunk in chunks)
    assert chunks[1].startswith(chunks[0][-10:])


def test_chunks_without_overlap_lose_no_character() -> None:
    """``overlap=0`` 时块拼起来等于原文（切块不许丢字）。"""
    text = "一二三四五六七八九十。" * 12
    chunks = chunk_text(text, size=40, overlap=0)
    assert "".join(chunks) == text


def test_long_sentence_is_split_with_overlap() -> None:
    """没有标点的超长段落硬切，片间仍有重叠。"""
    text = "啊" * 1300
    chunks = chunk_text(text, size=500, overlap=80)
    assert all(len(chunk) <= 500 for chunk in chunks)
    assert chunks[0][-80:] == chunks[1][:80]


def test_invalid_chunk_params_raise() -> None:
    """size/overlap 不合法要早失败，不要切出零长度块。"""
    with pytest.raises(ValueError):
        chunk_text("内容", size=0)
    with pytest.raises(ValueError):
        chunk_text("内容", size=100, overlap=100)
    with pytest.raises(ValueError):
        chunk_text("内容", size=100, overlap=-1)

